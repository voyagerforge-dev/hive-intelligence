"""Deterministic checks for review; no contributor content leaves Hive."""

import re
from datetime import date
from hashlib import sha256

import yaml
from psycopg.rows import DictRow

from hive.core.corpus import CLIENT_FOLDERS

from .cards import PROJECT_SLUG, _header, parse_draft

READY, EYE, COPY, BLOCKED, BLIND = (
    "Ready to approve", "Needs your eye", "Probably not needed", "Blocked", "Blind check",
)
GROUPS = (READY, EYE, COPY, BLOCKED, BLIND)
SHARED = {"concept", "correction"}
# Review items that publish several files at once, and are not card files themselves.
WHOLE = {"change", "course"}
PRIVATE = re.compile(
    r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|"
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|"
    r"\b(?:password|api[_ -]?key|secret|access[_ -]?token)\s*[:=]\s*\S+|"
    r"(?<!\d)(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?!\d)"
)
CONTRIBUTED = ("title", "description", "tags", "sources", "resource", "platform", "timestamp", "distilled_at")
FINDINGS = {
    "private_data": "The card may contain a private address, phone number or credential.",
    "card_format": "The card does not meet Hive's card format.",
    "exact_copy": "Another card in this project contains exactly the same statement.",
    "product": "Set a product: a shared card needs a lowercase product slug.",
}


def shared_product(header: dict, product: str | None = None) -> str | None:
    """The product folder a shared card publishes under, or None when it has no usable one."""
    product = product or header.get("product")
    # `clients` is the corpus id prefix for client-tier cards, not a product folder.
    if isinstance(product, str) and len(product) <= 64 and PROJECT_SLUG.fullmatch(product) and product != "clients":
        return product
    return None


def render_card(row: DictRow, *, status: str = "draft", hide_type: bool = False,
                replaces: str | None = None, product: str | None = None) -> str:
    """Keep the contribution's Markdown, but write authoritative defaults into its header."""
    try:
        header, markdown = _header(row["body"])
    except ValueError:
        if not hide_type:
            raise
        return "Card format unavailable."
    # Only forward the known metadata contract. Contributor-supplied lifecycle fields
    # and deployment paths cannot travel from a draft to the corpus.
    meta: dict = {key: header[key] for key in
                  ("product", "sources", "resource", "timestamp", "distilled_at", "platform", "corrects")
                  if key in header and not (hide_type and key == "corrects")}
    if not hide_type and row["proposed_type"] == "correction" and "corrects" not in meta and row["related"]:
        meta["corrects"] = row["related"][0]
    related = [] if hide_type and row["proposed_type"] == "correction" else row["related"]
    if product:
        meta["product"] = product
    meta.update(title=row["title"], description=row["summary"],
                tags=row["topics"], related=related, status=status)
    # Drafts still need a review project, even when destined for the shared corpus.
    if status == "draft" or row["proposed_type"] not in SHARED:
        meta["client"] = row["project_slug"]
    if not hide_type:
        meta["type"] = row["proposed_type"]
    if row["since"]:
        meta["since"] = row["since"].isoformat()
    if (target := replaces or row["replaces"]) and not hide_type:
        meta["supersedes"] = [target]
    if row["until"]:
        meta["until"] = row["until"].isoformat()
    if not hide_type and row["submitted_by"]:
        meta["submitted_by"] = row["submitted_by"]
    return f"---\n{yaml.safe_dump(meta, sort_keys=False)}---\n{markdown.rstrip()}\n"


def corpus_id(row: DictRow) -> str:
    if row["published_id"]:
        return row["published_id"]
    note = f"note-{row['id']}"
    if row["proposed_type"] not in SHARED:
        folder = CLIENT_FOLDERS.get(row["proposed_type"])
        if folder is None:
            raise ValueError(f"Unsupported client card type: {row['proposed_type']!r}.")
        return f"clients/{row['project_slug']}/{folder}/{note}"
    product = shared_product(_header(row["body"])[0])
    if product is None:
        raise ValueError("A shared card needs a product.")
    slug = re.sub(r"[^a-z0-9]+", "-", row["title"].lower()).strip("-")[:60].rstrip("-")
    # The note id keeps every published card on its own path.
    name = f"{slug}-{row['id']}" if slug else note
    return f"{product}/corrections/{name}" if row["proposed_type"] == "correction" else f"{product}/{name}"


def corpus_path(card_id: str) -> str:
    """The file of a card below the corpus root. An imported id may be any plain file name."""
    parts = card_id.split("/")
    if (not card_id.isprintable() or "\\" in card_id
            or any(not part or part.startswith(".") for part in parts)):
        raise ValueError("Invalid corpus card id.")
    return f"{card_id}.md" if parts[0] == "clients" else f"concepts/{card_id}.md"


def note_versions(row: DictRow, target: DictRow | None, effective: date) -> dict[str, str]:
    """The card files that publishing a note writes: the note, and the card it replaces."""
    linked_id = (target["published_id"] or target["id"]) if target else None
    new_id = corpus_id(row)
    versions = {new_id: render_card(row, status="approved", replaces=linked_id)}
    if target and linked_id:
        if linked_id == new_id:
            raise ValueError("The card would overwrite the card it replaces.")
        versions[linked_id] = render_card(dict(target, until=row["since"] or effective), status="superseded")
    return versions


def statement_key(row: DictRow) -> bytes:
    if row.get("proposed_type") in WHOLE:
        # Two changes or courses are never copies of each other, whatever their reasons say.
        return sha256(row["id"].encode()).digest()
    try:
        _, markdown = _header(row["body"])
    except ValueError:
        markdown = row["body"]
    return sha256(markdown.strip().encode()).digest()


def private_marker(row: DictRow) -> str:
    """Names the contributed card text a reviewer cleared. Reviewer-set defaults are not part of that text."""
    if row["proposed_type"] in WHOLE:
        return "private_data:" + sha256(row["added"].encode()).hexdigest()
    header, markdown = _header(render_card(row))
    kept = yaml.safe_dump({key: header[key] for key in CONTRIBUTED if key in header})
    return "private_data:" + sha256((kept + markdown.strip()).encode()).hexdigest()


def check_card(row: DictRow, *, exact_copy: bool = False, product: str | None = None) -> list[str]:
    """Check extension point. Findings carry kinds, not matched private data."""
    if row["proposed_type"] in WHOLE:
        # Each file was checked for format when it was filed.
        private = PRIVATE.search(row["added"]) and private_marker(row) not in row["cleared_findings"]
        return ["private_data"] if private else []
    findings = []
    try:
        header, markdown = _header(row["body"])
        # The sign-in subject may be an email address. It is identity metadata, not
        # contributor-provided card content to route to the privacy check.
        header.pop("submitted_by", None)
        if PRIVATE.search(yaml.safe_dump(header) + markdown) and private_marker(row) not in row["cleared_findings"]:
            findings.append("private_data")
        parse_draft(render_card(row, product=product), subject=row["submitted_by"] or "")
        if row["proposed_type"] in SHARED and shared_product(header, product) is None:
            findings.append("product")
    except ValueError:
        findings.append("card_format")
    if exact_copy:
        findings.append("exact_copy")
    return findings


def review_group(row: DictRow, findings: list[str]) -> str:
    if row["blind_kind"]:
        return BLIND
    if {"private_data", "card_format", "product"}.intersection(findings):
        return BLOCKED
    if "exact_copy" in findings:
        return COPY
    return EYE if row["proposed_type"] in WHOLE or row["replaces"] or row["publication_error"] else READY
