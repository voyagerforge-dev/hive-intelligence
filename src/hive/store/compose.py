"""One corpus folder put together from reviewed cards and a store snapshot.

`hive serve` reads one folder each for cards, client folders and records, and reads cards and
records from those files. Cards kept in Git and generated files in a snapshot therefore have to
stand in one tree before the server, or the search index that it reads, can hold both.
"""
from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hive.core.corpus import CLIENTS, CONCEPTS
from hive.core.store import StoreError
from hive.corpus.manifest import MANIFEST_NAME, load_manifest
from hive.store import snapshot

# The parts of a corpus that a server reads. A snapshot holds them under these names.
RECORDS = "records"
PARTS = (CONCEPTS, CLIENTS, RECORDS)


@dataclass(frozen=True)
class Composed:
    """Where each part stands, None for a part that neither side has, and what it came from."""
    concepts: Path
    clients: Path | None
    records: Path | None
    snapshot: str
    digest: str


def _own(cards: Path, name: str) -> Path:
    """`cards / name`, refused when a link on the way there could bring in what is not a card."""
    path = cards / name
    if path.resolve() != cards.resolve() / name:
        raise StoreError(f"{path} is a link or leads through one, and a corpus is put together "
                         "from plain files only")
    return path


def _layout(cards: Path) -> dict[str, str]:
    """The folder of each part in the cards folder: as its manifest says, else the part's name."""
    if not _own(cards, MANIFEST_NAME).is_file():
        return {part: part for part in PARTS}
    folders = load_manifest(cards).folders
    return {part: getattr(folders, part) or part for part in PARTS}


def _files(cards: Path, layout: dict[str, str]) -> Iterator[tuple[str, Path]]:
    """Each file of the reviewed cards, by the path it has in the corpus."""
    for folder in layout.values():
        root = _own(cards, folder)
        if not root.is_dir():
            continue
        for name, path in snapshot.walk(root, snapshot.is_transient):
            if not snapshot.plain(path):
                raise StoreError(f"{path} is a link or not a regular file, and a corpus is put "
                                 "together from plain files only")
            yield f"{folder}/{name}", path


def _put(source: Path, root: Path, name: str, origin: str) -> str:
    target = root / name
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not target.exists():
            return snapshot.copy_new(source, target, 0o600)
        digest = snapshot.digest_of(source)
        if snapshot.digest_of(target) == digest:
            return digest
    except (FileExistsError, NotADirectoryError, IsADirectoryError):
        pass
    raise StoreError(f"--cards and the snapshot hold different content at {name!r} (from "
                     f"{origin}), so nothing is written")


def _new_folder(folder: Path, sources: tuple[Path, ...]) -> Path:
    if folder.is_symlink():
        raise StoreError(f"--corpus {folder} is a link. Name a new folder.")
    if folder.exists() and not (folder.is_dir() and not any(folder.iterdir())):
        raise StoreError(f"--corpus {folder} is not an empty folder. Name a new one, so that a "
                         "card removed since an earlier build cannot stay.")
    resolved = folder.resolve()
    if any(resolved.is_relative_to(source.resolve()) for source in sources):
        raise StoreError(f"--corpus {folder} is inside a folder that it is put together from")
    if not resolved.parent.is_dir():
        raise StoreError(f"--corpus {folder}: its parent folder does not exist")
    return resolved


@contextmanager
def composed(cards: Path, taken: Path, folder: Path) -> Iterator[Composed]:
    """The cards and the snapshot `taken`, in a folder that appears as `folder` only when the
    block ends without an error. The paths that it yields are valid inside the block."""
    target = _new_folder(folder, (cards, taken))
    report = snapshot.verify(taken)
    if not report["ok"]:
        raise StoreError(f"snapshot {taken.name} does not match its checksums, so nothing is "
                         "written. Run `hive store verify` to see which files differ.")
    layout = _layout(cards)
    # Without this, a wrong --cards folder would leave every reviewed card out without a word.
    if not (cards / layout[CONCEPTS]).is_dir():
        raise StoreError(f"--cards {cards} holds no {layout[CONCEPTS]}/ folder: name the top "
                         "folder of a corpus")
    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.", dir=target.parent))
    try:
        (stage / layout[CONCEPTS]).mkdir(mode=0o700, parents=True)
        for name, path in _files(cards, layout):
            _put(path, stage, name, str(path))
        for name, digest in snapshot.read_sums(taken).items():
            part, _, rest = name.partition("/")
            # Ingest job folders and anything else a snapshot holds are not served.
            if part not in layout or not rest:
                continue
            if _put(taken / name, stage, f"{layout[part]}/{rest}", f"snapshot {name}") != digest:
                raise StoreError(f"{name!r} of the snapshot changed while it was read")
        if (cards / MANIFEST_NAME).is_file():
            shutil.copyfile(cards / MANIFEST_NAME, stage / MANIFEST_NAME)
        clients, records = (stage / layout[part] if (stage / layout[part]).is_dir() else None
                            for part in (CLIENTS, RECORDS))
        yield Composed(stage / layout[CONCEPTS], clients, records, taken.name,
                       str(report["digest"]))
        if target.exists():
            target.rmdir()
        stage.rename(target)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
