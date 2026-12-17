"""Skills over MCP: the `io.modelcontextprotocol/skills` extension (SEP-2640, Beta).

A skill is a folder holding a `SKILL.md` with YAML frontmatter, plus any supporting files. Each
file is served as an ordinary `skill://<name>/<path>` resource, and the extension adds two
methods: `skills/list` and `skills/get`, which return the skill's frontmatter and a complete
manifest of its files with their SHA-256 digests and sizes. The optional
`resources/directory/read` is not served: every entry already carries its whole manifest.

Skills are read once, when the server is built, and served from that snapshot, so an entry's
digests and the bytes `resources/read` returns always come from the same read. A changed skill
takes effect on the next start.

Every check below refuses the whole folder rather than skipping one skill. A skill that is
quietly left out looks exactly like a skill that was never written, and the person who
deployed it finds out from an assistant that does not know the procedure.

The released `mcp` 2.3.0 has no Skills class yet; its `Extension` interface is what such a class
builds on, and `SkillsExtension` follows the shape of the one on the SDK's main branch.
hive-serve and hive-app each carry a byte-identical copy of this module, because the two
distributions share no dependency that could hold it; a test in each package's
`tests/test_skills.py` keeps the copies equal.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import yaml
from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import BinaryResource, Resource, TextResource
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CacheableResult,
    PaginatedRequestParams,
    RequestParams,
    ResultType,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILL_FILE = "SKILL.md"

# The extension's per-skill limits: every conforming client accepts a skill up to these, and
# none is required to accept more.
MAX_FILES = 512
MAX_BYTES = 16 * 1024 * 1024

# The Agent Skills naming rule: 1 to 64 lowercase letters, digits and single inner hyphens.
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MAX_NAME = 64
_MAX_DESCRIPTION = 1024

# How long a client may treat a listing or entry as current. The snapshot only changes on a
# restart, so this bounds how long a client keeps an entry after a deploy.
TTL_MS = 300_000


class SkillError(ValueError):
    """A skills folder that cannot be served, with the reason in words a deployer can act on."""


@dataclass(frozen=True)
class SkillFile:
    uri: str
    path: str
    data: bytes
    mime_type: str

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class Skill:
    name: str
    frontmatter: dict[str, Any]
    files: tuple[SkillFile, ...]

    @property
    def uri(self) -> str:
        return f"skill://{self.name}/{SKILL_FILE}"

    def entry(self) -> dict[str, Any]:
        """The extension's `Skill` entry: verbatim frontmatter and the complete file manifest."""
        return {"uri": self.uri, "frontmatter": self.frontmatter,
                "resources": [{"uri": f.uri, "digest": f.digest, "size": len(f.data)}
                              for f in self.files]}


def load_skills(root: Path) -> tuple[Skill, ...]:
    """Every skill in `root`, one per subfolder, or a SkillError naming what is wrong.

    A subfolder is a skill and must hold a `SKILL.md`. Files directly in `root`, such as a
    README, are not skills and are not served. Names starting with a dot are skipped at every
    level, so editor and system files are never published. A symbolic link anywhere is refused:
    following one could publish a file from outside the folder that was configured. A file or
    folder that cannot be read is refused too, never left out.
    """
    try:
        return _load_skills(root)
    except OSError as error:
        raise SkillError(f"{error.filename or root} cannot be read: {error.strerror or error}.") from None


def _load_skills(root: Path) -> tuple[Skill, ...]:
    skills: list[Skill] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise SkillError(f"{entry} is a symbolic link; skills are served only from real folders.")
        if entry.is_dir():
            skills.append(_load_skill(entry))
    if not skills:
        raise SkillError(f"{root} holds no skill folder (a subfolder with a {SKILL_FILE}).")
    return tuple(skills)


def _load_skill(folder: Path) -> Skill:
    skill_md = folder / SKILL_FILE
    if not skill_md.is_file() or skill_md.is_symlink():
        raise SkillError(f"{folder} has no {SKILL_FILE}, so it is not a skill.")
    frontmatter = _frontmatter(skill_md)
    name = frontmatter["name"]
    if name != folder.name:
        raise SkillError(f"{skill_md} is named {name!r}, but its folder is {folder.name!r}; "
                         "a skill's name must equal its folder's name.")
    paths = _files(folder)
    if len(paths) > MAX_FILES:
        raise SkillError(f"{folder} has {len(paths)} files; a skill may have at most {MAX_FILES}.")
    # Sized before anything is read, so a folder that is far too large is refused without
    # being loaded into memory first.
    total = sum(path.stat().st_size for path in paths)
    if total > MAX_BYTES:
        raise SkillError(f"{folder} holds {total} bytes; a skill may hold at most {MAX_BYTES}.")
    files = []
    for path in paths:
        relative = path.relative_to(folder).as_posix()
        files.append(SkillFile(uri=_uri(name, relative), path=relative, data=path.read_bytes(),
                               mime_type=_mime_type(relative)))
    return Skill(name=name, frontmatter=frontmatter, files=tuple(files))


def _files(folder: Path) -> list[Path]:
    found: list[Path] = []
    for current, dirs, names in os.walk(folder, onerror=_raise):
        here = Path(current)
        for name in dirs + names:
            if not name.startswith(".") and (here / name).is_symlink():
                raise SkillError(f"{here / name} is a symbolic link; skills are served only from "
                                 "real files.")
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        found.extend(here / n for n in sorted(names) if not n.startswith("."))
    return found


def _raise(error: OSError) -> None:
    # os.walk's default is to skip a folder it cannot list, which would serve the skill
    # without that folder's files.
    raise error


def _frontmatter(skill_md: Path) -> dict[str, Any]:
    try:
        text = skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise SkillError(f"{skill_md} is not UTF-8 text.") from None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---" or "---" not in (line.strip() for line in lines[1:]):
        raise SkillError(f"{skill_md} must start with YAML frontmatter between two '---' lines.")
    end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as error:
        raise SkillError(f"{skill_md} has frontmatter that is not valid YAML: {error}") from None
    if not isinstance(data, dict):
        raise SkillError(f"{skill_md} frontmatter must be a mapping with name and description.")
    # The entry carries the frontmatter as JSON, and a client compares it field by field with
    # its own parse of the file. A YAML value with no JSON form, such as an unquoted date, would
    # differ between the two, and the client would refuse the skill.
    try:
        if json.loads(json.dumps(data)) != data:
            raise TypeError
    except (TypeError, ValueError):
        raise SkillError(f"{skill_md} frontmatter holds a value with no JSON form, such as an "
                         "unquoted date or a non-text key; quote it.") from None
    name, description = data.get("name"), data.get("description")
    if not isinstance(name, str) or len(name) > _MAX_NAME or not _NAME.fullmatch(name):
        raise SkillError(f"{skill_md} needs a name of 1 to {_MAX_NAME} lowercase letters, digits "
                         "and single hyphens, not starting or ending with a hyphen.")
    if not isinstance(description, str) or not description.strip() or len(description) > _MAX_DESCRIPTION:
        raise SkillError(f"{skill_md} needs a description of 1 to {_MAX_DESCRIPTION} characters.")
    return data


def _uri(name: str, relative: str) -> str:
    return f"skill://{name}/" + "/".join(quote(part, safe="") for part in PurePosixPath(relative).parts)


def _mime_type(relative: str) -> str:
    if relative.lower().endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(relative)[0] or "application/octet-stream"


def _resource(skill: Skill, file: SkillFile) -> Resource:
    if file.path == SKILL_FILE:
        name, description = skill.name, skill.frontmatter["description"]
    else:
        name, description = PurePosixPath(file.path).name, None
    # Text goes out as text so a client shows it; anything that is not exact UTF-8 goes out as
    # base64. Either way the bytes a client gets back are the bytes the digest covers.
    try:
        text = file.data.decode("utf-8")
    except UnicodeDecodeError:
        return BinaryResource(uri=file.uri, name=name, description=description,
                              mime_type=file.mime_type, data=file.data)
    return TextResource(uri=file.uri, name=name, description=description,
                        mime_type=file.mime_type, text=text)


class _Wire(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class SkillResource(_Wire):
    uri: str
    digest: str
    size: int


class SkillEntry(_Wire):
    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResource]


class ListSkillsParams(PaginatedRequestParams):
    pass


class GetSkillParams(RequestParams):
    uri: str


class ListSkillsResult(CacheableResult):
    result_type: ResultType = "complete"
    skills: list[SkillEntry]
    next_cursor: str | None = None


class GetSkillResult(CacheableResult):
    result_type: ResultType = "complete"
    skill: SkillEntry


class SkillsExtension(Extension):
    """Serve `skills` over `skills/list`, `skills/get` and their files as resources."""

    identifier = EXTENSION_ID

    def __init__(self, skills: Sequence[Skill]) -> None:
        self._skills = {skill.uri: skill for skill in skills}

    def resources(self) -> Sequence[ResourceBinding]:
        return [ResourceBinding(_resource(skill, file))
                for skill in self._skills.values() for file in skill.files]

    def methods(self) -> Sequence[MethodBinding]:
        return [MethodBinding("skills/list", ListSkillsParams, self._list),
                MethodBinding("skills/get", GetSkillParams, self._get)]

    async def _list(self, ctx: ServerRequestContext[Any, Any], params: ListSkillsParams) -> HandlerResult:
        # The whole catalog is one page, so no cursor was ever issued that a caller could send.
        if params.cursor is not None:
            raise MCPError(code=INVALID_PARAMS, message="Invalid cursor: skills/list has one page.")
        entries = [SkillEntry.model_validate(s.entry()) for s in self._skills.values()]
        return _cacheable(ListSkillsResult(skills=entries, ttl_ms=TTL_MS), ctx.protocol_version)

    async def _get(self, ctx: ServerRequestContext[Any, Any], params: GetSkillParams) -> HandlerResult:
        skill = self._skills.get(params.uri)
        if skill is None:
            raise MCPError(code=INVALID_PARAMS, message=f"No skill is served at {params.uri}")
        entry = SkillEntry.model_validate(skill.entry())
        return _cacheable(GetSkillResult(skill=entry, ttl_ms=TTL_MS), ctx.protocol_version)


def _cacheable(result: CacheableResult, protocol_version: str) -> HandlerResult:
    """Drop `ttlMs`, `cacheScope` and `resultType` below 2026-07-28, whose schema has none of them.

    Core list results lose them in the SDK's per-version filter; extension methods bypass that
    filter, so nothing else removes them for an older client.
    """
    if protocol_version in MODERN_PROTOCOL_VERSIONS:
        return result
    dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    dumped.pop("ttlMs", None)
    dumped.pop("cacheScope", None)
    dumped.pop("resultType", None)
    return dumped
