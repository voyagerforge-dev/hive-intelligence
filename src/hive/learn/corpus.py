"""The courses of a corpus folder and the shared cards they quote."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from hive.core.corpus import CONCEPTS, require_dir, within
from hive.corpus.manifest import MANIFEST_NAME, open_corpus, refuse
from hive.serve.resolver import card_files

from .course import COURSE_FILE, COURSES, Cards, is_slug


@dataclass
class Folder:
    root: Path
    cards: Cards
    # {"<product>/<slug>": {path below the course folder: text}}
    courses: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def open_folder(corpus_dir: str) -> Folder:
    """Refuse a folder that is no corpus, then read its shared cards and its courses."""
    root = require_dir(corpus_dir, setting="corpus_dir", what="the corpus")
    if (root / MANIFEST_NAME).is_file():
        concepts = open_corpus(root).concepts
    else:
        concepts = root / CONCEPTS
        if not concepts.is_dir():
            refuse(f"corpus_dir={corpus_dir}", f"holds no {CONCEPTS}/ folder, so it is no corpus")
    texts: dict[str, str] = {}
    unreadable: list[str] = []
    for found in card_files(concepts):
        try:
            texts[found.id] = found.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable.append(found.id)
    folder = Folder(root, Cards(texts))
    folder.cards.unreadable.update(unreadable)
    _read_courses(folder)
    return folder


def _read_courses(folder: Folder) -> None:
    courses = folder.root / COURSES
    # A linked folder would be followed, and a broken link would read as no courses at all.
    if courses.is_symlink() or courses.exists() and not courses.is_dir():
        folder.errors.append(f"{COURSES}: must be a folder, not a link or a file")
        return
    if not courses.exists():
        return
    real = courses.resolve()
    for dirpath, dirnames, filenames in os.walk(courses):
        # A linked folder is listed but not walked, so name it rather than pass over it.
        dirnames.sort()
        linked = [name for name in dirnames if Path(dirpath, name).is_symlink()]
        for name in sorted([*filenames, *linked]):
            path = Path(dirpath, name)
            relative = path.relative_to(courses)
            if any(part.startswith(".") for part in relative.parts):
                continue
            shown = f"{COURSES}/{relative.as_posix()}"
            parts = relative.parts
            if path.is_symlink() or not within(path, real):
                folder.errors.append(f"{shown}: a course holds files, not links")
            elif len(parts) < 3 or not is_slug(parts[0]) or not is_slug(parts[1]) \
                    or parts[0] == "clients":
                folder.errors.append(f"{shown}: courses live at "
                                     f"{COURSES}/<product>/<course-slug>/{COURSE_FILE}")
            else:
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as error:
                    folder.errors.append(f"{shown}: cannot be read: {error}")
                    continue
                course = f"{parts[0]}/{parts[1]}"
                folder.courses.setdefault(course, {})["/".join(parts[2:])] = text
