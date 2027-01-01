"""The corpus Hive App searches and shows, its skills, and who may read which of it."""

from pathlib import Path

from mcp.extensions.skills.catalog import SkillCatalog

from hive.core.corpus import require_dir
from hive.serve import dbobjects, skills
from hive.serve.retrieval import Corpus, open_corpus, warm_indexes

from .config import Settings
from .db import Identity, Store

PREFIX = "HIVE_APP_"
BUILT_IN_SKILLS = SkillCatalog(Path(__file__).with_name("assistant_skills"))
# Settings that do nothing without CONCEPTS_DIR. Setting one alone is a mistake to name, not to ignore.
NEEDS_CONCEPTS = ("clients_dir", "records_dir", "assets_dir", "skills_dir", "index_path", "corpus_dir")


def open_app_corpus(settings: Settings) -> Corpus | None:
    """The corpus the app serves, or None when it has none and only reviews cards."""
    if not settings.concepts_dir:
        for name in NEEDS_CONCEPTS:
            if getattr(settings, name):
                raise SystemExit(f"{PREFIX}{name.upper()} is set but {PREFIX}CONCEPTS_DIR is not. "
                                 f"Set {PREFIX}CONCEPTS_DIR to serve a corpus, or leave both empty.")
        return None
    corpus = open_corpus(settings, prefix=PREFIX)
    if corpus.clients_dir:
        _require_apart(corpus)
    if corpus.prebuilt is None:
        dbobjects.warm(corpus.concepts_dir)
    warm_indexes(corpus.concepts_dir, corpus.clients_dir, corpus.records_dir, corpus.prebuilt)
    return corpus


def _require_apart(corpus: Corpus) -> None:
    """Refuse client folders that sit inside or around a shared folder.

    A project's members alone may read its client folder, which holds only if no shared card or
    record can be found in it.
    """
    clients = Path(corpus.clients_dir).expanduser().resolve()
    for name, value in (("CONCEPTS_DIR", corpus.concepts_dir), ("RECORDS_DIR", corpus.records_dir)):
        if not str(value):
            continue
        shared = Path(value).expanduser().resolve()
        if clients.is_relative_to(shared) or shared.is_relative_to(clients):
            raise SystemExit(f"{PREFIX}CLIENTS_DIR overlaps {PREFIX}{name}. Client folders must sit "
                             "apart from the shared corpus, so that only a project's members read them.")


def app_skills(settings: Settings) -> SkillCatalog:
    """The app's own contribute and review skills, and the corpus's skills from SKILLS_DIR."""
    if not settings.skills_dir:
        return BUILT_IN_SKILLS
    folder = require_dir(settings.skills_dir, setting=f"{PREFIX}SKILLS_DIR",
                         what="the skills the app serves")
    try:
        return SkillCatalog(BUILT_IN_SKILLS, skills.load_skills(folder))
    except ValueError as error:
        raise SystemExit(f"{PREFIX}SKILLS_DIR={settings.skills_dir}: {error}") from None


def client_folders(projects: list[dict]) -> frozenset[str]:
    """The client folders that the members of `projects` may read: one named for each."""
    return frozenset(project["slug"] for project in projects)


def member_projects(store: Store, user: Identity) -> frozenset[str]:
    """The client folders `user` may read now."""
    return client_folders(store.projects(user))
