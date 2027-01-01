"""A snapshot is a dated folder of plain copies of the store's data, with a SHA256SUMS file.

    <store>/snapshots/<time>-<random>/
        SHA256SUMS          one line for each file, as GNU `sha256sum -c` reads it
        concepts/ ...       the files, at the paths they had below <store>/data

A snapshot is never changed after it appears. Its files are read-only, because an unchanged
file is one hard link shared with the snapshot before, and a write would change both.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from hive.core.corpus import within
from hive.core.store import DATA, SNAPSHOTS, StoreError

SUMS = "SHA256SUMS"
_LINE = re.compile(r"(\\?)([0-9a-f]{64})  (.+)", re.DOTALL)
# The escapes of GNU sha256sum for a name that would break its line.
_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r"}
_UNESCAPES = {escaped: plain for plain, escaped in _ESCAPES.items()}


def is_transient(name: str) -> bool:
    """A lock, or a file or folder that a writer has not finished."""
    return (name == ".lock" or name.startswith((".writing-", ".hive-api-"))
            or name.endswith(".writing"))


def _raise(error: OSError) -> None:
    raise error


def walk(root: Path, skip: Callable[[str], bool] = lambda _: False) -> Iterator[tuple[str, Path]]:
    """Every entry below `root` that is not a folder, by its path from `root`. A link to a
    folder is an entry: it is never followed."""
    for folder, folders, names in os.walk(root, onerror=_raise):
        folders[:] = sorted(n for n in folders if not skip(n))
        links = [n for n in folders if os.path.islink(os.path.join(folder, n))]
        for name in sorted(links + [n for n in names if not skip(n)]):
            path = Path(folder, name)
            yield path.relative_to(root).as_posix(), path


def plain(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def digest_of(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def copy_new(source: Path, target: Path, mode: int) -> str:
    """Copy into a new file and return the SHA-256 of the bytes that were written."""
    digest = hashlib.sha256()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with source.open("rb") as read, open(os.open(target, flags, mode), "wb") as write:
        while block := read.read(1 << 20):
            digest.update(block)
            write.write(block)
    return digest.hexdigest()


def _live(data: Path) -> Iterator[tuple[str, Path]]:
    if not data.is_dir():
        return
    for name, path in walk(data, is_transient):
        if not plain(path):
            raise StoreError(f"{path} is a link or not a regular file, and a snapshot holds "
                             "plain files only")
        yield name, path


def _line(name: str, digest: str) -> str:
    escaped = "".join(_ESCAPES.get(character, character) for character in name)
    return f"{chr(92) if escaped != name else ''}{digest}  {escaped}\n"


def _manifest(snapshot: Path) -> bytes:
    return (snapshot / SUMS).read_bytes()


def read_sums(snapshot: Path) -> dict[str, str]:
    """{path below the snapshot: SHA-256}. A path that would leave the folder is refused,
    because restore writes to these paths."""
    *lines, rest = _manifest(snapshot).decode("utf-8", "surrogateescape").split("\n")
    sums: dict[str, str] = {}
    for line in lines:
        match = _LINE.fullmatch(line)
        if match is None:
            raise StoreError(f"{snapshot / SUMS} holds a line that is no checksum: {line!r}")
        escaped, digest, name = match.groups()
        if escaped:
            name = re.sub(r"\\[\\nr]", lambda found: _UNESCAPES[found[0]], name)
        path = Path(name)
        if (path.anchor or ".." in path.parts or "/".join(path.parts) != name
                or name == SUMS or name in sums):
            raise StoreError(f"{snapshot / SUMS} holds a path that is not one file of the "
                             f"snapshot: {name!r}")
        sums[name] = digest
    if rest or not sums:
        raise StoreError(f"{snapshot / SUMS} is empty or cut off")
    return sums


def is_path(given: str) -> bool:
    """Whether `given` names a snapshot by its path and not by its name in the store."""
    return os.sep in given or (os.altsep is not None and os.altsep in given)


def find(store: Path | None, given: str) -> Path:
    """The snapshot that `given` names: one of the store by its name, or a folder by its path,
    such as a copy on another disk. Only a name needs the store."""
    snapshot = Path(given).expanduser() if store is None or is_path(given) \
        else store / SNAPSHOTS / given
    if not given.strip() or not (snapshot / SUMS).is_file():
        raise StoreError(f"{given!r} is no snapshot: {snapshot / SUMS} is not there")
    return snapshot


def _latest(snapshots: Path) -> tuple[Path, dict[str, str]] | None:
    for snapshot in sorted(snapshots.glob("[!.]*"), reverse=True):
        try:
            return snapshot, read_sums(snapshot)
        except (OSError, StoreError):
            continue
    return None


def _link(source: Path, old: Path, digest: str, target: Path) -> bool:
    """Share the file of the snapshot before when it still holds the same bytes as `source`."""
    if not plain(old) or digest_of(source) != digest or digest_of(old) != digest:
        return False
    try:
        os.link(old, target)
    except OSError:
        return False
    return True


def build(store: Path) -> dict[str, object]:
    """Copy the data of the store into a new dated snapshot."""
    data, snapshots = store / DATA, store / SNAPSHOTS
    snapshots.mkdir(mode=0o700, exist_ok=True)
    before = _latest(snapshots)
    staging = Path(tempfile.mkdtemp(prefix=".building-", dir=snapshots))
    try:
        sums: dict[str, str] = {}
        size = 0
        for name, source in _live(data):
            if name == SUMS:
                raise StoreError(f"{source} has the name of the checksum file of a snapshot")
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            known = before[1].get(name) if before else None
            if before and known and _link(source, before[0] / name, known, target):
                sums[name] = known
            else:
                sums[name] = copy_new(source, target, 0o400)
            size += target.stat().st_size
        if not sums:
            raise StoreError(f"{data} holds no file, so there is nothing to snapshot")
        manifest = "".join(_line(n, d) for n, d in sorted(sums.items()))
        (staging / SUMS).write_bytes(manifest.encode("utf-8", "surrogateescape"))
        snapshot = snapshots / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
        staging.rename(snapshot)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"snapshot": snapshot.name, "path": str(snapshot), "files": len(sums), "bytes": size,
            "digest": hashlib.sha256(_manifest(snapshot)).hexdigest()}


def verify(snapshot: Path) -> dict[str, object]:
    """Read every file of a snapshot again. `digest` is that of SHA256SUMS: two copies of one
    snapshot have the same."""
    sums = read_sums(snapshot)
    found = dict(walk(snapshot))
    found.pop(SUMS, None)
    changed = sorted(n for n in sums.keys() & found.keys()
                     if not plain(found[n]) or digest_of(found[n]) != sums[n])
    missing = sorted(sums.keys() - found.keys())
    unlisted = sorted(found.keys() - sums.keys())
    return {"snapshot": snapshot.name, "files": len(sums),
            "digest": hashlib.sha256(_manifest(snapshot)).hexdigest(),
            "ok": not (changed or missing or unlisted),
            "changed": changed, "missing": missing, "unlisted": unlisted}


def compare(before: Path, after: Path | None, store: Path) -> dict[str, object]:
    """What differs from `before` to `after`, or to the data of the store when `after` is None.
    Two snapshots are compared by their checksum files alone."""
    old = read_sums(before)
    if after is None:
        new = {name: digest_of(path) for name, path in _live(store / DATA)}
    else:
        new = read_sums(after)
    added = sorted(new.keys() - old.keys())
    removed = sorted(old.keys() - new.keys())
    changed = sorted(n for n in old.keys() & new.keys() if old[n] != new[n])
    return {"before": before.name, "after": str(store / DATA) if after is None else after.name,
            "same": not (added or removed or changed),
            "added": added, "removed": removed, "changed": changed}


def restore(snapshot: Path, folder: Path) -> dict[str, object]:
    """Copy the files of a verified snapshot into `folder`. It never replaces a file, and it
    writes nothing when the folder holds other content at one of the paths."""
    report = verify(snapshot)
    if not report["ok"]:
        raise StoreError(f"snapshot {snapshot.name} does not match its checksums, so nothing is "
                         f"restored. Run `hive store verify` to see which files differ.")
    sums = read_sums(snapshot)
    # lexists, because a link that leads nowhere would otherwise pass as a free path.
    if os.path.lexists(folder) and not folder.is_dir():
        raise StoreError(f"{folder} is not a folder")
    root = folder.resolve()
    if root.is_relative_to(snapshot.resolve()):
        raise StoreError(f"{folder} is inside the snapshot")
    wanted: list[str] = []
    taken: list[str] = []
    for name, digest in sums.items():
        target = root / name
        between = (p for p in target.parents if p != root and p.is_relative_to(root))
        if not within(target.parent, root) or any(
                os.path.lexists(p) and not p.is_dir() for p in between):
            taken.append(name)
        elif target.is_symlink() or target.exists():
            if not plain(target) or digest_of(target) != digest:
                taken.append(name)
        else:
            wanted.append(name)
    if taken:
        raise StoreError(f"{folder} already holds other content at {len(taken)} path(s), the "
                         f"first {taken[0]!r}, so nothing is restored. Name an empty folder.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in wanted:
        parent = root
        for part in Path(name).parts[:-1]:
            parent /= part
            parent.mkdir(mode=0o700, exist_ok=True)
        if copy_new(snapshot / name, root / name, 0o600) != sums[name]:
            (root / name).unlink()
            raise StoreError(f"{name!r} changed while it was restored")
    return {"snapshot": snapshot.name, "folder": str(root), "restored": len(wanted),
            "already_there": len(sums) - len(wanted)}
