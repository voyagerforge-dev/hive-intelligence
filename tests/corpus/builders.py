"""A synthetic corpus of widgets, written to a temporary folder."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

MANIFEST = {"schema": 1, "folders": {"concepts": "concepts", "clients": "clients", "eval": "eval"}}

# The two rule sets that corpora rely on: client folders that hold only reviewed cards, and client
# folders that also hold a client's tools and documents.
REVIEWED = {
    "cards": {"require": "product", "citations": False},
    "products": {"no_client_names": ["correction"]},
    "clients": {"types": ["memory"], "strict_layout": True, "require_product": True,
                "require_memory": True,
                "provenance": {"approved_note": "notes-repo/notes/{client}/",
                               "hive_review": True}},
    "forbidden_text": {"in_product_types": ["correction"], "in_client_cards": True},
}
OPEN = {
    "cards": {"skip": ["index.md", "log.md", "README.md"]},
    "products": {"extra_statuses": {"gadgets": ["generated"]}},
    "eval": {"client_queries": True},
}

PROFILE = {"facets": {"product": ["widgets", "gadgets"]}, "clients": ["acme"]}
NOTE = {"kind": "approved-note", "ref": "notes-repo/notes/acme/2026-01-02-AbCd.md"}
HIVE_ID = "a" * 32
DECISION = "b" * 32


def write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def card(root: Path, relative: str, body: str = "Keep the widget dry.\n", **fields: object) -> Path:
    """A card at `relative`; a field given as None is left out."""
    folder = relative.split("/")
    defaults: dict = ({"type": "memory", "client": folder[1], "product": "widgets",
                       "sources": [NOTE]} if folder[0] == "clients"
                      else {"type": "concept", "product": folder[1]})
    merged = {**defaults, "title": "A lesson", "status": "approved", **fields}
    front = yaml.safe_dump({key: value for key, value in merged.items() if value is not None})
    return write(root, relative, f"---\n{front}---\n{body}")


def corpus(root: Path, policy: dict, manifest: dict = MANIFEST) -> Path:
    write(root, "corpus-manifest.yaml", yaml.safe_dump(manifest))
    write(root, "corpus-policy.yaml", yaml.safe_dump(policy))
    write(root, "corpus-profile.yaml", yaml.safe_dump(PROFILE))
    for folder in manifest["folders"].values():
        (root / folder).mkdir(parents=True, exist_ok=True)
    card(root, "concepts/widgets/intake.md")
    card(root, "clients/acme/memory/bin-colour.md")
    if "eval" in manifest["folders"]:
        write(root, f"{manifest['folders']['eval']}/basics.jsonl",
              '{"query": "intake", "expected_card_ids": ["widgets/intake"]}\n')
    return root


def git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="fictional-publisher", GIT_AUTHOR_EMAIL="publisher@example.invalid",
               GIT_COMMITTER_NAME="fictional-publisher",
               GIT_COMMITTER_EMAIL="publisher@example.invalid")
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True, env=env).stdout.strip()


def commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", message)
