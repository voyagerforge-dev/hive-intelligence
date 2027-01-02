"""Read the Git history of a corpus repository into Hive's card and course versions."""

import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from psycopg import Connection
from psycopg.rows import DictRow

from hive.core.corpus import CLIENTS, CONCEPTS, client_card_type
from hive.corpus.check import HIVE_COMMIT
from hive.corpus.manifest import MANIFEST_NAME, load_manifest
from hive.gen.records import RECORD
from hive.gen.records import TEXT as RECORD_TEXT
from hive.learn.course import COURSES

from . import courses, history
from .db import Identity, Store
from .review_checks import corpus_path

# The publication job that Hive's commit names, and that its versions record as their origin.
JOB = re.compile(r"[0-9a-f]{32}-[0-9a-f]{32}")
# The subject of a merge commit that GitHub writes for a pull request Hive opened.
HIVE_MERGE = re.compile(r"Merge pull request #[1-9][0-9]* from \S+/hive-review/" + JOB.pattern)


@dataclass
class Commit:
    sha: str
    author: str
    at: datetime
    subject: str
    # (path, blob id), with None where the commit left no regular file at the path.
    files: list[tuple[str, str | None]] = field(default_factory=list)


@dataclass
class Imported:
    commits: int = 0
    versions: int = 0
    skipped: list[str] = field(default_factory=list)


def _environment() -> dict[str, str]:
    # Inherited GIT_DIR or GIT_WORK_TREE would make git read another repository.
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True,
                              env=_environment()).stdout
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Git could not read {root}: {error.stderr.decode(errors='replace').strip()}") from None


def _check(root: Path) -> None:
    top = _git(root, "rev-parse", "--show-toplevel").decode().rstrip("\n")
    if Path(top).resolve() != root.resolve():
        raise ValueError(f"{root} is inside a Git repository but is not its root folder.")
    if _git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("The checkout is shallow. Fetch the full history first.")


def _commits(root: Path) -> Iterator[Commit]:
    """The commits of the checked out branch, oldest first, with what each changed on it."""
    out = _git(root, "log", "--first-parent", "--reverse", "--no-renames", "--diff-merges=first-parent",
               "--raw", "--no-abbrev", "-z", "--format=%x01%H%x00%an%x00%ct%x00%s%x00")
    tokens = iter(out.decode("utf-8", "surrogateescape").split("\0"))
    commit = None
    for token in tokens:
        if token.startswith("\x01"):
            if commit:
                yield commit
            author, seconds, subject = next(tokens), next(tokens), next(tokens)
            commit = Commit(token[1:], author, datetime.fromtimestamp(int(seconds), UTC), subject)
        elif commit and token.lstrip("\n").startswith(":"):
            _, mode, _, blob, _ = token.lstrip("\n").split(" ")
            # A link or a submodule is no card, and replacing a card with one removes the card.
            commit.files.append((next(tokens), blob if mode.startswith("100") else None))
    if commit:
        yield commit


class _Blobs:
    def __init__(self, root: Path):
        self.process = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_environment())
        assert self.process.stdin and self.process.stdout
        self.asked, self.answers = self.process.stdin, self.process.stdout

    def read(self, blob: str) -> bytes:
        self.asked.write(f"{blob}\n".encode())
        self.asked.flush()
        size = int(self.answers.readline().split()[2])
        return self.answers.read(size + 1)[:-1]

    def close(self) -> None:
        self.asked.close()
        self.answers.close()
        self.process.wait()


def _folders(root: Path) -> tuple[str, str | None]:
    if not (root / MANIFEST_NAME).is_file():
        return CONCEPTS, CLIENTS
    try:
        folders = load_manifest(root).folders
    except SystemExit as error:
        raise ValueError(str(error)) from None
    return folders.concepts, folders.clients


def _card_id(path: str, concepts: str, clients: str | None, present: set[str]) -> str | None:
    """The card id of a file, by the rules the search server uses, or None when it is no card."""
    file = PurePosixPath(path)
    if file.suffix != ".md" or file.name in ("index.md", "log.md"):
        return None
    for folder, client in ((clients, True), (concepts, False)):
        if folder is None or not file.is_relative_to(folder):
            continue
        parts = file.relative_to(folder).with_suffix("").parts
        if client:
            return "/".join((CLIENTS, *parts)) if client_card_type(parts) else None
        record_text = file.name == RECORD_TEXT and str(file.parent / RECORD) in present
        return None if "db" in parts[:-1] or record_text else "/".join(parts)
    return None


def _course_file(path: str) -> tuple[str, str] | None:
    """The course id and the name within its folder, or None when the path is in no course."""
    parts = PurePosixPath(path).parts
    if len(parts) < 4 or parts[0] != COURSES or any(part.startswith(".") for part in parts):
        return None
    try:
        return courses.course_id_of(parts[1], parts[2]), "/".join(parts[3:])
    except ValueError:
        return None


class _Courses:
    """The course versions of one import. Every commit that touches a course adds its whole folder."""

    def __init__(self, conn: Connection[DictRow]):
        self.conn = conn
        self.held: dict[str, dict[str, str]] = {}  # Each course folder as Git holds it.
        self.unread: dict[str, set[str]] = {}  # The files of each that Git holds and Hive cannot read.
        self.reviewed = {(row["course_id"], row["origin"]): row for row in conn.execute(
            "SELECT course_id, origin, files, published_at FROM hive_app.course_versions "
            "WHERE source='review'")}
        self.published: dict[str, datetime] = {row["course_id"]: row["at"] for row in conn.execute(
            "SELECT course_id, max(published_at) AS at FROM hive_app.course_versions "
            "WHERE source='import' GROUP BY course_id")}
        self.standing = {row["course_id"] for row in conn.execute(
            "SELECT DISTINCT ON (course_id) course_id, files FROM hive_app.course_versions "
            "ORDER BY course_id, published_at DESC, version_id DESC") if row["files"] is not None}

    def commit(self, commit: Commit, job: str | None, blobs: "_Blobs", skipped: set[str]) -> int:
        touched = set()
        for path, blob in commit.files:
            found = _course_file(path)
            if found is None:
                continue
            course_id, name = found
            touched.add(course_id)
            files = self.held.setdefault(course_id, {})
            unread = self.unread.setdefault(course_id, set())
            unread.discard(name)
            if blob is None:
                files.pop(name, None)
                continue
            try:
                text = blobs.read(blob).decode("utf-8")
                if "\x00" in text:
                    raise ValueError
            except ValueError:  # Also UnicodeDecodeError.
                skipped.add(path)
                files.pop(name, None)
                unread.add(name)
                continue
            files[name] = text
        added = 0
        for course_id in sorted(touched):
            held = dict(self.held[course_id]) or None
            own = self.reviewed.get((course_id, job)) if job else None
            if own:
                reviewed_at: datetime = own["published_at"]
                self.published[course_id] = max(self.published.get(course_id, reviewed_at), reviewed_at)
            if self.unread[course_id]:
                continue  # Like a card, the course keeps its last version until it reads again.
            stood = course_id in self.standing
            # Also for Hive's own commit, which may have brought back a course deleted before it.
            self.standing.add(course_id) if held else self.standing.discard(course_id)
            if (own and own["files"] == held) or (held is None and not stood):
                continue
            at = max(commit.at, self.published.get(course_id, commit.at))
            self.published[course_id] = at
            added += courses.record(self.conn, course_id, held, changed_by=commit.author,
                                    source="import", origin=f"git:{commit.sha}",
                                    summary=commit.subject, published_at=at)
        return added


def import_git(store: Store, root: Path) -> Imported:
    """Add one version for each commit that changed a card or course. A second run adds only new commits.

    All or nothing: a failure leaves the history as it was.
    """
    root = Path(root).resolve()
    _check(root)
    concepts, clients = _folders(root)
    result = Imported()
    present: set[str] = set()
    skipped: set[str] = set()
    blobs = _Blobs(root)
    try:
        with store.scope(Identity("", ())) as conn:
            history.writing(conn)
            # A publication Hive made itself already has its version, with its approvals.
            reviewed = {(row["card_id"], row["origin"]): row for row in conn.execute(
                "SELECT card_id, origin, content, published_at FROM hive_app.card_versions "
                "WHERE source='review'")}
            published = {row["card_id"]: row["at"] for row in conn.execute(
                "SELECT card_id, max(published_at) AS at FROM hive_app.card_versions "
                "WHERE source='import' GROUP BY card_id")}
            standing = {card_id for card_id, row in history.latest(conn).items() if row["content"] is not None}
            course_history = _Courses(conn)
            for commit in _commits(root):
                result.commits += 1
                for path, blob in commit.files:
                    present.add(path) if blob else present.discard(path)
                hive = HIVE_COMMIT.fullmatch(commit.subject) or HIVE_MERGE.fullmatch(commit.subject)
                job = JOB.search(hive[0]) if hive else None
                result.versions += course_history.commit(commit, job[0] if job else None, blobs, skipped)
                for path, blob in commit.files:
                    card_id = _card_id(path, concepts, clients, present)
                    if card_id is None:
                        continue
                    content = None
                    try:
                        corpus_path(card_id)
                        if blob:
                            content = blobs.read(blob).decode("utf-8")
                            if "\x00" in content:
                                raise ValueError
                    except ValueError:  # Also UnicodeDecodeError.
                        skipped.add(path)
                        continue
                    own = reviewed.get((card_id, job[0])) if job else None
                    if own:
                        # What Git holds from this commit on follows what Hive recorded for it,
                        # even where the commit dates run the other way.
                        published[card_id] = max(published.get(card_id, own["published_at"]),
                                                 own["published_at"])
                    stood = card_id in standing
                    # Also for Hive's own commit, which may have brought back a deleted card.
                    standing.add(card_id) if content is not None else standing.discard(card_id)
                    if own and own["content"] == content:
                        continue
                    if content is None and not stood:
                        continue  # Nothing of this card was read, so there is nothing to delete.
                    # Commit dates can run backwards, and the newest commit must stay current.
                    at = max(commit.at, published.get(card_id, commit.at))
                    published[card_id] = at
                    result.versions += history.record(
                        conn, card_id, content, changed_by=commit.author, source="import",
                        origin=f"git:{commit.sha}", summary=commit.subject, published_at=at)
    finally:
        blobs.close()
    result.skipped = sorted(skipped)
    return result
