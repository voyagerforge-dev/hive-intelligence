"""The checks a SKILLS_DIR passes before the `mcp` library's Skills extension serves it.

`mcp.extensions.skills` (provisional in `mcp` 2.4) reads the skills, checks each `SKILL.md`'s
frontmatter, builds the `skills/list` entries with their digests, and serves every file as a
`skill://` resource. This module holds what a deployer's folder must satisfy on top of that:

- one subfolder per skill, each holding a real `SKILL.md`. The library would quietly skip a
  subfolder with no `SKILL.md`, and would serve the whole folder as one skill if a `SKILL.md`
  sat directly in it;
- no symbolic link anywhere, and no file or folder that cannot be read;
- at most 512 files and 16 MiB per skill, the extension's limits, which the library only warns
  about. Both are counted from the file system before any file is read, so a folder far too
  large is refused without being loaded into memory first;
- a description that is not blank, which the library accepts.

Each check refuses the whole folder rather than skipping one skill. A skill that is quietly left
out looks exactly like a skill that was never written, and the person who deployed it finds out
from an assistant that does not know the procedure.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote

from mcp.extensions.skills.catalog import SkillCatalog
from mcp.extensions.skills.types import MAX_RESOURCES_PER_SKILL, MAX_TOTAL_SIZE

SKILL_FILE = "SKILL.md"


class SkillError(ValueError):
    """A skills folder that cannot be served, with the reason in words a deployer can act on."""


def load_skills(root: Path) -> SkillCatalog:
    """The skills in `root`, one per subfolder, or a SkillError naming what is wrong.

    Files directly in `root`, such as a README, are not skills and are not served. Names starting
    with a dot are skipped at every level, so editor and system files are never published.
    """
    try:
        folders = _skill_folders(root)
        for folder in folders:
            _check_files(folder)
        catalog = SkillCatalog(*folders)
    except OSError as error:
        raise SkillError(f"{error.filename or root} cannot be read: {error.strerror or error}.") from None
    except SkillError:
        raise
    except ValueError as error:
        raise SkillError(str(error)) from None
    for skill in catalog.skills.values():
        # The library accepts a description of spaces, which tells an assistant nothing about
        # when to load the skill.
        if not skill.description.strip():
            path = root / unquote(skill.uri.removeprefix("skill://"))
            raise SkillError(f"{path} needs a description that is not blank.")
    return catalog


def _skill_folders(root: Path) -> list[Path]:
    folders: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise SkillError(f"{entry} is a symbolic link; skills are served only from real folders.")
        if entry.is_dir():
            skill_md = entry / SKILL_FILE
            if not skill_md.is_file() or skill_md.is_symlink():
                raise SkillError(f"{entry} has no {SKILL_FILE}, so it is not a skill.")
            folders.append(entry)
    if not folders:
        raise SkillError(f"{root} holds no skill folder (a subfolder with a {SKILL_FILE}).")
    return folders


def _check_files(folder: Path) -> None:
    paths: list[Path] = []
    for current, dirs, names in os.walk(folder, onerror=_raise):
        here = Path(current)
        for name in dirs + names:
            if not name.startswith(".") and (here / name).is_symlink():
                raise SkillError(f"{here / name} is a symbolic link; skills are served only from "
                                 "real files.")
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        paths.extend(here / n for n in names if not n.startswith("."))
    if len(paths) > MAX_RESOURCES_PER_SKILL:
        raise SkillError(f"{folder} has {len(paths)} files; a skill may have at most "
                         f"{MAX_RESOURCES_PER_SKILL}.")
    total = sum(path.stat().st_size for path in paths)
    if total > MAX_TOTAL_SIZE:
        raise SkillError(f"{folder} holds {total} bytes; a skill may hold at most {MAX_TOTAL_SIZE}.")


def _raise(error: OSError) -> None:
    # os.walk's default is to skip a folder it cannot list, which would size and check the skill
    # without that folder's files.
    raise error
