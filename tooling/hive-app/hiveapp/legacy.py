"""The old Notes tool vocabulary, translated to local Hive drafts, not to Memos."""

import re
from datetime import UTC
from typing import Any

import psycopg
import yaml

from .cards import CardType, Draft
from .config import Settings
from .db import Identity, ProjectUnavailable, Store

LIST_LIMIT = 50
CONTENT_LIMIT = 6000
LEGACY_TARGET = re.compile(r"[a-z0-9][a-z0-9-]{0,63}/[^\s#\\`]+")
# Preserve the old rendered content, including literals in Markdown code spans and fences.
CODE = re.compile(
    r"^ {0,3}(`{3,}|~{3,})[^\n]*\n(?:.*?\n)? {0,3}\1[`~]*[ \t]*$"
    r"|(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\2(?!`)", re.MULTILINE | re.DOTALL,
)
# Kept only as part of the legacy wire reply; the new skill reports the actual state.
NEXT_STEPS = (
    "Filed in the {client} space of Notes, tagged #pending. The next shift sees it now, in "
    "Notes or by asking Claude for pending contributions. The owner reviews it in Notes. An "
    "approved note is copied to the private notes repository and then removed from Notes; it "
    "is checked there, and becomes a Hive card only when the owner says so. A rejected note "
    "is archived in Notes. Nothing is merged automatically and there is no fixed time for it "
    "to go live."
)


def _memo_text(kind: CardType, subject: str, title: str, fields: dict[str, str], tags: list[str]) -> str:
    def escape(value: str) -> str:
        parts = []
        position = 0
        for match in CODE.finditer(value):
            parts.append(value[position:match.start()].replace("\\", "\\\\").replace("#", "\\#"))
            parts.append(match[0])
            position = match.end()
        parts.append(value[position:].replace("\\", "\\\\").replace("#", "\\#"))
        return "".join(parts)

    sections = "\n".join(f"### {key}\n\n{escape(value) if value else '_No response_'}\n"
                         for key, value in fields.items())
    heading = escape(title) if kind == CardType.MEMORY else title
    return (f"## [{kind}] {heading}\n\n_Submitted via hive-author by {subject}._\n\n"
            f"{sections.rstrip()}\n\n" + " ".join(f"#{tag}" for tag in tags) + "\n")


def _memo_tags(kind: str, project: str) -> list[str]:
    return ([project, "memory", "pending"] if kind == "memory" else
            ["correction", "pending"] if kind == "correction" else [project, "pending"])


class LegacyNotes:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings

    def _url(self, card_id: str) -> str:
        return f"{self.settings.public_origin}/memos/{card_id}"

    def _projects(self, user: Identity) -> tuple[list[str], set[str]]:
        allowed = sorted(p["slug"] for p in self.store.projects(user))
        known = set(allowed) | self.settings.legacy_project_slugs | set(
            self.settings.legacy_correction_projects.values())
        return allowed, known

    @staticmethod
    def _not_permitted(allowed: list[str]) -> dict:
        return {"error": "not_permitted: your account may use the spaces of "
                + (", ".join(allowed) or "none")}

    def _file(self, user: Identity, author: str, project: str, kind: CardType, title: str,
              summary: str, product: str, words: str, body: str, fields: dict[str, str], *,
              related: list[str], supersedes: list[str], citations: list[str],
              platform: str = "") -> dict:
        if any(len(value) > 64_000 or "\x00" in value for value in fields.values()):
            return {"error": "inbox_unavailable: contribution is too large or contains NULs"}
        meta = {"type": str(kind), "client": project, "product": product, "title": title,
                "description": summary, "related": related, "supersedes": supersedes,
                "sources": [{"kind": "source-doc", "ref": c} for c in citations], "status": "draft"}
        if platform:
            meta["platform"] = platform
        card = f"---\n{yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)}---\n\n{body}\n"
        tags = _memo_tags(kind, project)
        content = _memo_text(kind, author, title, fields, tags)
        draft = Draft(project, kind, title, summary, (), None, tuple(related),
                      next(iter(supersedes), None), card)
        try:
            card_id = self.store.file_draft(user, draft, words, display_author=author,
                                            legacy_content=content)
        except ProjectUnavailable:
            return self._not_permitted(self._projects(user)[0])
        except psycopg.Error:
            return {"error": "inbox_unavailable: Notes database is unavailable"}
        return {"memo": f"memos/{card_id}", "space": project, "url": self._url(card_id),
                "status": "pending", "tags": sorted(tags),
                "next_steps": NEXT_STEPS.format(client=project.upper())}

    def memory(self, user: Identity, author: str, client: str, product: str, title: str,
               lesson: str, context: str, platform: str, related: list[str] | None,
               citations: list[str] | None) -> dict:
        project = client.strip().lower()
        if not project:
            return {"error": "client_required"}
        allowed, known = self._projects(user)
        if project not in known:
            return {"error": "unknown_client: use one of " + ", ".join(sorted(known))}
        if project not in allowed:
            return self._not_permitted(allowed)
        title = " ".join(title.split())
        if not title:
            return {"error": "title_required"}
        fields = {"Product": product, "Client": project, "Title": title,
                  "The lesson (de-personalised)": lesson, "When it applies": context,
                  "Platform (optional)": platform,
                  "Related concept ids (optional)": "\n".join(related or []),
                  "Citation source files (optional)": "\n".join(citations or [])}
        return self._file(user, author, project, CardType.MEMORY, title, " ".join(lesson.split()),
                          product, lesson, f"## Memory\n\n{lesson}\n\n## Context\n\n{context}", fields,
                          related=related or [], supersedes=[], citations=citations or [],
                          platform=platform)

    def correction(self, user: Identity, author: str, target_concept_id: str, corrected_fact: str,
                   rationale: str, citations: list[str] | None, supersedes: list[str] | None) -> dict:
        card = target_concept_id.strip()
        if not card:
            return {"error": "target_concept_id_required"}
        if not LEGACY_TARGET.fullmatch(card):
            return {"error": "target_concept_id_invalid: use <product>/<slug>, for example active-wm/example-card"}
        product = card.split("/", 1)[0]
        project = self.settings.legacy_correction_projects.get(product)
        if project is None:
            return {"error": "unknown_product: use a card of one of "
                    + ", ".join(sorted(self.settings.legacy_correction_projects))}
        allowed, _ = self._projects(user)
        if project not in allowed:
            return self._not_permitted(allowed)
        fields = {"Target concept id": card, "Corrected fact": corrected_fact,
                  "Rationale": rationale, "Citation source files": "\n".join(citations or []),
                  "Supersedes (optional)": "\n".join(supersedes or [])}
        return self._file(user, author, project, CardType.CORRECTION, card,
                          " ".join(corrected_fact.split()), product, corrected_fact,
                          f"## Correction\n\n{corrected_fact}\n\n## Rationale\n\n{rationale}", fields,
                          related=[card], supersedes=supersedes or [], citations=citations or [])

    def pending(self, user: Identity, client: str, kind: str, limit: int) -> dict:
        project, kind = client.strip().lower(), kind.strip().lower()
        allowed, known = self._projects(user)
        if project and project not in known:
            return {"error": "unknown_client: use one of " + ", ".join(sorted(known))}
        if kind not in {"", "memory", "correction"}:
            return {"error": "unknown_kind: use memory or correction"}
        if project and project not in allowed:
            return self._not_permitted(allowed)
        try:
            rows = self.store.pending(user, project or None, kind=kind,
                                      exclude_corrections=bool(project),
                                      limit=max(1, min(limit, LIST_LIMIT)))
        except psycopg.Error:
            return {"pending": [], "count": 0, "unavailable": [project] if project else allowed}
        notes: list[dict[str, Any]] = []
        for row in rows:
            space = row["project_slug"]
            note_kind = row["proposed_type"] if row["proposed_type"] in {"memory", "correction"} else "note"
            text = row["legacy_content"] if row["legacy_content"] is not None else row["body"]
            notes.append({"memo": f"memos/{row['id']}", "space": space, "url": self._url(row["id"]),
                          "created": row["created_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "author": row["display_author"], "kind": note_kind,
                          "clients": [] if note_kind == "correction" else [space],
                          "tags": sorted(_memo_tags(note_kind, space)),
                          "content": text if len(text) <= CONTENT_LIMIT else text[:CONTENT_LIMIT] + "\n[truncated]"})
        return {"pending": notes, "count": len(notes)}
