"""`corpus-manifest.yaml`: the schema number of a corpus and where its folders are.

The schema number is how a corpus and an engine agree. It replaces a comparison of exact package
versions: any engine that supports the number serves the corpus.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import NoReturn

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hive.core.corpus import require_dir, within

MANIFEST_NAME = "corpus-manifest.yaml"
SUPPORTED_SCHEMAS = (1,)
ROOT_SETTING = "CORPUS_DIR"


def refuse(source: object, problem: str) -> NoReturn:
    raise SystemExit(f"{source}: {problem}")


class Strict(BaseModel):
    # A mistyped key must not silently switch a rule off.
    model_config = ConfigDict(extra="forbid", strict=True)


def read_mapping(text: str, source: object) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        refuse(source, f"is not valid YAML: {error}")
    if not isinstance(data, dict):
        refuse(source, "must be a mapping of keys to values")
    return data


def validate[Model: BaseModel](model: type[Model], data: dict, source: object) -> Model:
    try:
        return model.model_validate(data)
    except ValidationError as error:
        refuse(source, "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'file'}: {item['msg']}"
            for item in error.errors()))


def read_file(path: Path, flag: str = "") -> str:
    """`flag` names the setting that gave the path, for a refusal to repeat."""
    source = f"{flag} {path}" if flag else path
    if not path.is_file():
        refuse(source, "there is no such file")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        refuse(source, f"cannot be read: {error}")


class Folders(Strict):
    concepts: str
    clients: str | None = None
    records: str | None = None
    eval: str | None = None

    @field_validator("concepts", "clients", "records", "eval")
    @classmethod
    def _inside(cls, value: str | None) -> str | None:
        if value is None:
            return value
        relative = PurePosixPath(value)
        if (not relative.parts or relative.is_absolute() or ".." in relative.parts or "\\" in value
                or PureWindowsPath(value).drive):
            raise ValueError(f"{value!r} must name a folder inside the corpus")
        return value


class Manifest(Strict):
    number: int = Field(alias="schema")
    folders: Folders


def parse_manifest(text: str, source: object) -> Manifest:
    data = read_mapping(text, source)
    number = data.get("schema")
    # Judged before the other keys: a later schema may have keys that this one does not know.
    if type(number) is not int:
        refuse(source, "schema must be a whole number")
    if number not in SUPPORTED_SCHEMAS:
        supported = ", ".join(str(each) for each in SUPPORTED_SCHEMAS)
        refuse(source, f"corpus schema {number} is not supported; this Hive supports schema "
                       f"{supported}")
    return validate(Manifest, data, source)


def load_manifest(root: Path) -> Manifest:
    path = root / MANIFEST_NAME
    return parse_manifest(read_file(path), path)


@dataclass(frozen=True)
class Corpus:
    root: Path
    manifest: Manifest
    concepts: Path
    clients: Path | None
    records: Path | None
    eval: Path | None


def _folder(root: Path, key: str, value: str) -> Path:
    source = root / MANIFEST_NAME
    path = root / value
    if not path.is_dir():
        refuse(source, f"folders.{key}: {value} is not a directory in the corpus")
    if not within(path, root.resolve()):
        refuse(source, f"folders.{key}: {value} leads outside the corpus")
    return path


def open_corpus(root: Path) -> Corpus:
    manifest = load_manifest(root)
    folders = manifest.folders
    optional = {key: None if value is None else _folder(root, key, value)
                for key, value in (("clients", folders.clients), ("records", folders.records),
                                   ("eval", folders.eval))}
    return Corpus(root, manifest, _folder(root, "concepts", folders.concepts), **optional)


def require_supported_schema(corpus_dir: str, concepts: Path, *,
                             setting: str = ROOT_SETTING) -> None:
    """Refuse to serve a corpus that states a schema this Hive does not support.

    With CORPUS_DIR the manifest must be there. Without it, a manifest beside the concepts folder
    is still read, and a corpus that states nothing is served as before.
    """
    if corpus_dir.strip():
        load_manifest(require_dir(corpus_dir, setting=setting, what="the corpus"))
        return
    beside = concepts.resolve().parent / MANIFEST_NAME
    if beside.is_file():
        parse_manifest(read_file(beside), beside)


def corpus_root(flag: str | None) -> Path:
    """The corpus a command works on: `--root`, else CORPUS_DIR. Never the working directory."""
    if flag is not None:
        return require_dir(flag, setting="--root", what="the corpus")
    return require_dir(os.environ.get(ROOT_SETTING, ""), setting=f"{ROOT_SETTING} (or --root)",
                       what="the corpus")


ROOT_HELP = f"the corpus folder (default: the {ROOT_SETTING} setting)"
