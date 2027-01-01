"""`corpus-policy.yaml`: the rules a corpus puts on its own cards, as data."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from hive.corpus.manifest import Strict, read_file, read_mapping, validate

POLICY_NAME = "corpus-policy.yaml"

# {name in a policy: (what a refusal calls it, pattern)}
DETECTORS = {
    "email": ("email address",
              re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
    "url": ("URL", re.compile(r"https?://", re.IGNORECASE)),
    # Oracle error codes such as ORA-01722 and PLS-00201 are product facts, not tickets.
    "ticket-number": ("ticket number",
                      re.compile(r"\b(?!ORA-|PLS-)[A-Z][A-Z0-9]{1,9}-\d{3,}\b")),
    "long-number": ("long digit string", re.compile(r"\b\d{8,}\b")),
}
STATUSES = ["approved", "draft", "superseded", "retired"]


class CustomPattern(Strict):
    name: str
    regex: str
    ignore_case: bool = False

    @field_validator("regex")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as error:
            raise ValueError(f"is not a regular expression: {error}") from None
        return value


class ForbiddenText(Strict):
    patterns: list[str | CustomPattern] = Field(
        default_factory=lambda: list[str | CustomPattern](DETECTORS))
    in_product_types: list[str] = Field(default_factory=list)
    in_client_cards: bool = False

    @field_validator("patterns")
    @classmethod
    def _known(cls, value: list[str | CustomPattern]) -> list[str | CustomPattern]:
        unknown = [each for each in value if isinstance(each, str) and each not in DETECTORS]
        if unknown:
            raise ValueError(f"unknown detector {', '.join(unknown)}; use one of "
                             f"{', '.join(DETECTORS)} or a name and a regex")
        return value

    def compiled(self) -> list[tuple[str, re.Pattern[str]]]:
        return [DETECTORS[each] if isinstance(each, str)
                else (each.name, re.compile(each.regex, re.IGNORECASE if each.ignore_case else 0))
                for each in self.patterns]


class CardRules(Strict):
    require: Literal["none", "any", "product"] = "any"
    citations: bool = True
    # File names that are never cards. Under clients/ they count only without strict_layout.
    skip: list[str] = Field(default_factory=lambda: ["index.md", "log.md"])


class ProductRules(Strict):
    types: list[str] = Field(default_factory=lambda: ["concept", "correction", "dbobject"])
    statuses: list[str] = Field(default_factory=lambda: list(STATUSES))
    statusless_types: list[str] = Field(default_factory=lambda: ["dbobject"])
    extra_statuses: dict[str, list[str]] = Field(default_factory=dict)
    no_client_names: list[str] = Field(default_factory=list)


class Provenance(Strict):
    approved_note: str = ""
    hive_review: bool = False

    @model_validator(mode="after")
    def _a_route(self) -> Provenance:
        if not (self.approved_note or self.hive_review):
            raise ValueError("name approved_note, hive_review or both")
        if self.approved_note and "{client}" not in self.approved_note:
            raise ValueError("approved_note must hold {client}, or one client's note proves a "
                             "card of another")
        return self


class ClientRules(Strict):
    types: list[str] = Field(default_factory=lambda: ["memory", "issue"])
    statuses: list[str] = Field(default_factory=lambda: list(STATUSES))
    strict_layout: bool = False
    require_product: bool = False
    require_memory: bool = False
    provenance: Provenance | None = None


class EvalRules(Strict):
    client_queries: bool = False
    allow_empty: bool = False


class Policy(Strict):
    cards: CardRules = Field(default_factory=CardRules)
    products: ProductRules = Field(default_factory=ProductRules)
    clients: ClientRules = Field(default_factory=ClientRules)
    forbidden_text: ForbiddenText = Field(default_factory=ForbiddenText)
    eval: EvalRules = Field(default_factory=EvalRules)


def load_policy(root: Path) -> Policy:
    path = root / POLICY_NAME
    return validate(Policy, read_mapping(read_file(path), path), path)
