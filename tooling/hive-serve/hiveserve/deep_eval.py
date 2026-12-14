"""Generic, corpus-agnostic multi-turn raw-source evaluation harness (`hiveserve eval-deep`).

Runs multi-turn assistant conversations over live in-process `hive-serve` retrieval tools
(`list_concepts`, `find_concepts`, `get_card`, `resolve`, `find_db_objects`, `get_db_object`,
`find_records`, `get_record`, and `get_asset` when `ASSETS_DIR` is configured), then grades the complete
transcript directly against raw source records loaded via `hivegen.records.Library` and/or
validated relative corpus files.

Never runs on the serving path. Enforces strict `CLIENTS_DIR` isolation when `--client` is
omitted, a hard `--max-spend` USD circuit breaker, a per-turn tool-call cap,
and an `empty_model_roles` refusal so silent model failures never masquerade as low scores.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeGuard

import httpx
import yaml
from hivegen.llm import extract_json
from hivegen.records import (
    DIAGRAM,
    DOC,
    Library,
    Unresolved,
    Version,
    parse_id,
    record_roots,
    require_shared_records,
)

from hiveserve import assets, dbobjects, records, tools
from hiveserve.config import Settings, get_settings
from hiveserve.resolver import client_of_id
from hiveserve.run_eval import corpus_cards, qa_set_path

DEFAULT_ANSWER_MODEL = "claude-sonnet-5-5"
DEFAULT_JUDGE_MODEL = "claude-opus-5-5"
DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com"
ANTHROPIC_API_VERSION = "2023-06-01"

DEFAULT_SCORED_DIMENSIONS: tuple[str, ...] = (
    "domain_boundary_accuracy",
    "implementation_depth",
    "raw_source_fidelity",
)
DEFAULT_DIMENSIONS: tuple[str, ...] = (
    *DEFAULT_SCORED_DIMENSIONS,
    "hallucinations",
    "card_vs_raw_source_gaps",
)
_STRUCTURAL_DIMENSIONS = frozenset({"hallucinations", "card_vs_raw_source_gaps"})
_DEFAULT_DIMENSION_DESCRIPTIONS: dict[str, str] = {
    "domain_boundary_accuracy": (
        "Accurately distinguishes standard documented product behavior from custom "
        "extensions, workarounds, or out-of-scope features without over-claiming."
    ),
    "implementation_depth": (
        "Delivers concrete, exact, actionable technical detail (parameters, endpoints, "
        "tables, error codes, step sequences, and visual details when requested)."
    ),
    "raw_source_fidelity": (
        "Stays factually faithful to the verbatim raw sources without inventing or "
        "contradicting documented behavior."
    ),
}

DEFAULT_MAX_TOOL_CALLS_PER_TURN = 8
DEFAULT_MAX_SPEND_USD = 10.0
DEFAULT_MAX_TOKENS_ANSWER = 8192
DEFAULT_MAX_TOKENS_JUDGE = 8192
DEFAULT_MAX_CHARS_PER_SOURCE = 18_000
DEFAULT_MAX_TOTAL_SOURCE_CHARS = 85_000
TOOL_TRACE_EXCERPT_CHARS = 3_500
CARD_TOOLS = frozenset({"get_card", "resolve", "get_db_object"})

# USD per 1M (input, output) tokens. Unknown models fall back via prefix or conservative default.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-opus-4-5": (15.0, 75.0),
    "claude-haiku-4-5": (0.8, 4.0),
}
DEFAULT_FALLBACK_PRICE: tuple[float, float] = (5.0, 25.0)
CACHE_WRITE_FACTOR = 1.25
CACHE_READ_FACTOR = 0.10

_DIMENSION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CLIENT_NAME_RE = re.compile(r"^[^/\\.\x00][^/\\\x00]*$")
_VALID_SEVERITIES = ("low", "medium", "high")
PASS_SCORE_MIN = 4
_EMPTY_MODEL_ROLES = ("answer", "judge")


class BudgetExceeded(RuntimeError):
    """Raised before a model call when cumulative spend reaches `--max-spend`."""


class DeepEvalConfigError(ValueError):
    """Raised when corpus paths, scenarios, isolation rules, or CLI options are invalid."""


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass(frozen=True)
class ToolUseCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ModelResponse:
    text: str
    tool_calls: tuple[ToolUseCall, ...] = ()
    stop_reason: str = "end_turn"
    usage: TokenUsage = field(default_factory=TokenUsage)
    raw_content: tuple[dict[str, Any], ...] = ()
    error: str | None = None


class DeepEvalLLM(Protocol):
    """Injectable model adapter used by both the multi-turn assistant and the raw-source judge."""

    model: str

    def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS_ANSWER,
        json_schema: dict[str, Any] | None = None,
    ) -> ModelResponse: ...


@dataclass(frozen=True)
class SuiteConfig:
    corpus_name: str = "knowledge corpus"
    system_prompt: str | None = None
    scored_dimensions: tuple[str, ...] = DEFAULT_SCORED_DIMENSIONS
    dimension_descriptions: dict[str, str] = field(
        default_factory=lambda: dict(_DEFAULT_DIMENSION_DESCRIPTIONS)
    )
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)

    @property
    def all_dimensions(self) -> tuple[str, ...]:
        return (*self.scored_dimensions, "hallucinations", "card_vs_raw_source_gaps")


@dataclass(frozen=True)
class RawSource:
    ref: str
    source_kind: str  # "record" or "file"
    chars: int
    included_chars: int
    truncated: bool
    text: str


# -- Pricing & USD circuit breaker ------------------------------------------------------------


def resolve_model_price(
    model: str,
    custom_prices: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[float, float]:
    """Return `(input_usd_per_1m, output_usd_per_1m)` for `model`."""
    if custom_prices and model in custom_prices:
        return custom_prices[model]
    if model in MODEL_PRICES:
        return MODEL_PRICES[model]
    for prefix, price in MODEL_PRICES.items():
        if model.startswith(f"{prefix}-"):
            return price
    low = model.lower()
    if "opus" in low:
        return (15.0, 75.0)
    if "sonnet" in low:
        return (3.0, 15.0)
    if "haiku" in low:
        return (0.8, 4.0)
    return DEFAULT_FALLBACK_PRICE


def usage_cost(
    model: str,
    usage: TokenUsage | None,
    *,
    custom_prices: Mapping[str, tuple[float, float]] | None = None,
) -> float:
    if usage is None:
        return 0.0
    pin, pout = resolve_model_price(model, custom_prices)
    return (
        max(0, usage.input_tokens) * pin
        + max(0, usage.cache_creation_input_tokens) * pin * CACHE_WRITE_FACTOR
        + max(0, usage.cache_read_input_tokens) * pin * CACHE_READ_FACTOR
        + max(0, usage.output_tokens) * pout
    ) / 1_000_000.0


@dataclass
class SpendTracker:
    """Cumulative USD circuit breaker across all assistant and judge calls."""

    cap: float
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)
    total: float = 0.0
    calls: int = 0
    by_model: dict[str, float] = field(default_factory=dict)
    tokens: dict[str, dict[str, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.cap) or self.cap <= 0:
            raise DeepEvalConfigError(f"--max-spend must be a positive finite USD amount, got {self.cap!r}")

    def check(self) -> None:
        """Raise `BudgetExceeded` once cumulative spend has reached the cap."""
        if self.total >= self.cap:
            raise BudgetExceeded(
                f"cumulative spend ${self.total:.4f} reached --max-spend cap ${self.cap:.2f}"
            )

    def charge(self, model: str, usage: TokenUsage | None) -> float:
        cost = usage_cost(model, usage, custom_prices=self.prices)
        self.total += cost
        self.calls += 1
        self.by_model[model] = self.by_model.get(model, 0.0) + cost
        bucket = self.tokens.setdefault(
            model,
            {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "calls": 0},
        )
        if usage is not None:
            bucket["input"] += max(0, usage.input_tokens)
            bucket["cache_write"] += max(0, usage.cache_creation_input_tokens)
            bucket["cache_read"] += max(0, usage.cache_read_input_tokens)
            bucket["output"] += max(0, usage.output_tokens)
        bucket["calls"] += 1
        return cost


# -- Suite config & scenario loading ----------------------------------------------------------


def _parse_dimensions(raw: object) -> tuple[tuple[str, ...], dict[str, str]]:
    if raw is None:
        return DEFAULT_SCORED_DIMENSIONS, dict(_DEFAULT_DIMENSION_DESCRIPTIONS)
    if not isinstance(raw, list) or not raw:
        raise DeepEvalConfigError("suite_config.yaml `dimensions` must be a non-empty list")
    scored: list[str] = []
    descriptions = dict(_DEFAULT_DIMENSION_DESCRIPTIONS)
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            desc = None
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            name = item["name"].strip()
            desc = item.get("description")
            if desc is not None and not isinstance(desc, str):
                raise DeepEvalConfigError(f"dimension {name!r} description must be a string")
        else:
            raise DeepEvalConfigError(
                "each entry in suite_config.yaml `dimensions` must be a string or {name, description}"
            )
        if not _DIMENSION_NAME_RE.fullmatch(name):
            raise DeepEvalConfigError(
                f"invalid rubric dimension name {name!r}: use lowercase letters, digits and underscores"
            )
        if desc:
            descriptions[name] = desc.strip()
        if name not in _STRUCTURAL_DIMENSIONS and name not in scored:
            scored.append(name)
    if not scored:
        scored = list(DEFAULT_SCORED_DIMENSIONS)
    return tuple(scored), descriptions


def load_suite_config(
    path: Path | None = None,
    *,
    scenarios_path: Path | None = None,
) -> SuiteConfig:
    """Load optional `suite_config.yaml`, auto-discovering beside `scenarios_path` when omitted."""
    target = path
    if target is None and scenarios_path is not None:
        candidate = scenarios_path.parent / "suite_config.yaml"
        if candidate.is_file():
            target = candidate
    if target is None:
        return SuiteConfig()
    if not target.is_file():
        raise DeepEvalConfigError(f"suite config not found: {target}")
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise DeepEvalConfigError(f"could not read suite config {target}: {exc}") from exc
    if data is None:
        return SuiteConfig()
    if not isinstance(data, dict):
        raise DeepEvalConfigError(f"suite config {target} must be a YAML mapping")

    corpus_name = str(data.get("corpus_name") or "knowledge corpus").strip() or "knowledge corpus"
    raw_prompt = data.get("system_prompt")
    if raw_prompt is not None and (not isinstance(raw_prompt, str) or not raw_prompt.strip()):
        raise DeepEvalConfigError("suite_config.yaml `system_prompt` must be a non-empty string")
    scored_dims, descriptions = _parse_dimensions(data.get("dimensions"))

    prices: dict[str, tuple[float, float]] = {}
    raw_prices = data.get("prices")
    if raw_prices is not None:
        if not isinstance(raw_prices, dict):
            raise DeepEvalConfigError("suite_config.yaml `prices` must be a mapping")
        for model_name, pair in raw_prices.items():
            if (
                not isinstance(model_name, str)
                or not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 for v in pair)
            ):
                raise DeepEvalConfigError(
                    f"suite_config.yaml `prices[{model_name!r}]` must be [input_usd, output_usd]"
                )
            prices[model_name] = (float(pair[0]), float(pair[1]))

    return SuiteConfig(
        corpus_name=corpus_name,
        system_prompt=raw_prompt.strip() if isinstance(raw_prompt, str) else None,
        scored_dimensions=scored_dims,
        dimension_descriptions=descriptions,
        prices=prices,
    )


def validate_client_name(client: str | None) -> str | None:
    if client is None:
        return None
    cleaned = client.strip()
    if not cleaned:
        return None
    if not _CLIENT_NAME_RE.fullmatch(cleaned) or cleaned in (".", ".."):
        raise DeepEvalConfigError(f"invalid --client value {client!r}")
    return cleaned


def load_scenarios(path: Path, *, client: str | None = None) -> list[dict[str, Any]]:
    """Load and validate a JSONL deep-eval scenario pack."""
    if not path.is_file():
        raise DeepEvalConfigError(f"scenario file not found: {path}")
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DeepEvalConfigError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise DeepEvalConfigError(f"{path}:{lineno}: scenario line must be a JSON object")
        rows.append(obj)
    if not rows:
        raise DeepEvalConfigError(f"scenario file {path} contains no scenarios")

    seen: set[str] = set()
    for idx, row in enumerate(rows, start=1):
        sid = row.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise DeepEvalConfigError(f"{path}: scenario #{idx} is missing a non-empty string `id`")
        sid = sid.strip()
        if sid in seen:
            raise DeepEvalConfigError(f"{path}: duplicate scenario id {sid!r}")
        seen.add(sid)

        title = row.get("title")
        if not isinstance(title, str) or not title.strip():
            raise DeepEvalConfigError(f"{sid}: `title` must be a non-empty string")

        turns = row.get("turns")
        if (
            not isinstance(turns, list)
            or not turns
            or not all(isinstance(t, str) and t.strip() for t in turns)
        ):
            raise DeepEvalConfigError(f"{sid}: `turns` must be a non-empty list of non-empty strings")

        refs = row.get("raw_source_refs")
        if (
            not isinstance(refs, list)
            or not refs
            or not all(isinstance(r, str) and r.strip() for r in refs)
        ):
            raise DeepEvalConfigError(
                f"{sid}: `raw_source_refs` must be a non-empty list of record IDs or relative file paths"
            )

        row_client = row.get("client")
        if row_client is not None:
            if not isinstance(row_client, str) or not row_client.strip():
                raise DeepEvalConfigError(f"{sid}: `client` must be a non-empty string or null")
            if client is None:
                raise DeepEvalConfigError(
                    f"{sid}: scenario specifies client={row_client!r}, but this run is shared-only "
                    "(--client omitted, CLIENTS_DIR isolated). Pass --client explicitly to evaluate "
                    "a client-scoped scenario."
                )
            if row_client.strip() != client:
                raise DeepEvalConfigError(
                    f"{sid}: scenario specifies client={row_client!r}, which does not match "
                    f"--client={client!r}."
                )

    return rows


# -- Raw-source resolution (hivegen.records.Library + safe relative corpus files) -------------


def _render_record_text(version: Version, anchor: str | None) -> str:
    """Serialize a resolved `hivegen.records.Version` (or element) into verbatim ground truth."""
    element = version.element(anchor)
    if version.kind == DOC:
        if element.anchor is None:
            return version.body_text
        if element.type == "section":
            return version.section_text(str(element.anchor))
        if element.type == "table":
            rows = version.rows_of_table(str(element.data["id"]))
            return json.dumps(
                {"table": element.data, "rows": rows},
                ensure_ascii=False,
                indent=2,
            )
        return json.dumps(element.data, ensure_ascii=False, indent=2)
    if version.kind == DIAGRAM:
        if element.anchor is None:
            return json.dumps(version.header, ensure_ascii=False, indent=2)
        return json.dumps(element.data, ensure_ascii=False, indent=2)
    # mapping or table
    if element.anchor is None:
        return json.dumps(
            {"header": version.header, "rows": version.rows},
            ensure_ascii=False,
            indent=2,
        )
    if element.type == "sheet":
        return json.dumps(
            {"sheet": element.data, "rows": version.rows_of_sheet(str(element.anchor))},
            ensure_ascii=False,
            indent=2,
        )
    return json.dumps(element.data, ensure_ascii=False, indent=2)


def _validate_relative_source_path(
    rel: str,
    corpus_root: Path,
    *,
    client: str | None,
    clients_root: Path | None = None,
) -> Path:
    """Resolve `rel` strictly inside `corpus_root`, refusing traversal and out-of-scope clients.

    Client memory lives under `<corpus_root>/clients` and under the configured `CLIENTS_DIR`,
    whatever it is named. Without `client`, no target inside either may be read; with `client`,
    only that client's own subdirectory of either may be read.
    """
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise DeepEvalConfigError(f"forbidden raw_source_ref path {rel!r}: must be a safe relative path")
    for seg in rel.split("/"):
        if not seg or seg in (".", "..") or ":" in seg:
            raise DeepEvalConfigError(
                f"path traversal or forbidden segment in raw_source_ref {rel!r}"
            )

    root_res = corpus_root.resolve()
    target = (root_res / rel).resolve()
    if not target.is_relative_to(root_res):
        raise DeepEvalConfigError(
            f"path traversal refused for raw_source_ref {rel!r}: escapes corpus root {root_res}"
        )
    protected = [(root_res / "clients").resolve()]
    if clients_root is not None:
        protected.append(clients_root.resolve())
    for base in protected:
        if not target.is_relative_to(base):
            continue
        if client is None:
            raise DeepEvalConfigError(
                f"raw_source_ref {rel!r} references client content while --client is unset "
                "(CLIENTS_DIR isolation enforced)"
            )
        if not target.is_relative_to(base / client):
            raise DeepEvalConfigError(
                f"raw_source_ref {rel!r} is outside --client={client!r} scope"
            )
    if not target.is_file():
        raise DeepEvalConfigError(f"raw_source_ref file not found: {rel!r} under {root_res}")
    return target


def load_raw_sources(
    refs: Sequence[str],
    *,
    records_dir: Path | str = "",
    clients_dir: Path | str | None = None,
    clients_root: Path | None = None,
    client: str | None = None,
    corpus_root: Path | None = None,
    max_per_source: int = DEFAULT_MAX_CHARS_PER_SOURCE,
    max_total: int = DEFAULT_MAX_TOTAL_SOURCE_CHARS,
) -> list[RawSource]:
    """Resolve scenario `raw_source_refs` via `hivegen.records.Library` and/or safe relative files.

    Enforces strict `CLIENTS_DIR` isolation: when `client is None`, `clients_dir` is ignored and
    only shared records and files outside `clients_root` (the configured `CLIENTS_DIR`) and
    `<corpus_root>/clients` can resolve.
    """
    effective_clients_dir: Path | str = "" if client is None else (clients_dir or "")
    library: Library | None = None
    out: list[RawSource] = []
    remaining = max(0, max_total)

    for raw_ref in refs:
        ref = raw_ref.strip()
        rid = parse_id(ref)
        if rid is not None:
            if library is None:
                roots = record_roots(records_dir, effective_clients_dir, client)
                if not roots:
                    raise DeepEvalConfigError(
                        f"cannot resolve record raw_source_ref {ref!r}: RECORDS_DIR is unset or "
                        "holds no records for this evaluation scope."
                    )
                library = Library(roots)
            try:
                version, _element = library.resolve(rid)
            except Unresolved as exc:
                raise DeepEvalConfigError(
                    f"could not resolve record raw_source_ref {ref!r}: {exc}"
                ) from exc
            text = _render_record_text(version, rid.anchor)
            source_kind = "record"
        else:
            if corpus_root is None or not corpus_root.is_dir():
                raise DeepEvalConfigError(
                    f"raw_source_ref {ref!r} is a relative file path (not a record id), "
                    "so --corpus-root must name an existing directory."
                )
            target = _validate_relative_source_path(
                ref, corpus_root, client=client, clients_root=clients_root
            )
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise DeepEvalConfigError(
                    f"could not read raw_source_ref {ref!r}: {exc}"
                ) from exc
            source_kind = "file"

        cap = min(max_per_source, remaining)
        truncated = len(text) > cap
        excerpt = text[:cap]
        remaining -= len(excerpt)
        out.append(
            RawSource(
                ref=ref,
                source_kind=source_kind,
                chars=len(text),
                included_chars=len(excerpt),
                truncated=truncated,
                text=excerpt,
            )
        )
    return out


# -- In-process live retrieval tool executor --------------------------------------------------


class RetrievalToolExecutor:
    """Execute live `hive-serve` retrieval tools in-process with bound client isolation."""

    def __init__(
        self,
        *,
        concepts_dir: Path,
        clients_dir: Path | None = None,
        records_dir: Path | str = "",
        assets_dir: Path | None = None,
        client: str | None = None,
        max_cards: int = 8,
        max_chars: int = 40_000,
    ) -> None:
        self.concepts_dir = Path(concepts_dir)
        self.client = validate_client_name(client)
        # Hard isolation invariant: shared-only evals NEVER receive a clients_dir.
        self.clients_dir: Path | None = None if self.client is None else (
            Path(clients_dir) if clients_dir is not None else None
        )
        self.records_dir = str(records_dir or "")
        self.assets_dir = Path(assets_dir) if assets_dir is not None else None
        self.max_cards = max_cards
        self.max_chars = max_chars

    @property
    def has_assets(self) -> bool:
        return self.assets_dir is not None

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Anthropic-compatible tool schemas for the active retrieval surface."""
        defs: list[dict[str, Any]] = [
            {
                "name": "list_concepts",
                "description": (
                    "List selectable concept cards, lean (id, title, product, type; no "
                    "description). Optionally scope by `product`. For a topic or subject "
                    "question, prefer `find_concepts` — listing the whole catalogue is large."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "product": {"type": "string", "description": "Optional product filter."},
                    },
                },
            },
            {
                "name": "find_concepts",
                "description": (
                    "Search concept cards by name, topic, meaning, or exact technical "
                    "identifiers (including exact identifiers propagated from cited source "
                    "records), and return a small ranked set with descriptions. Use this for "
                    "any topic or subject question instead of listing the whole catalogue; "
                    "then load the ids you want with `resolve` or `get_card`. Optionally "
                    "scope by `product`, or pass `as_of` as YYYY-MM-DD to filter dated notes "
                    "current on that date. Each hit includes `status`, `since`, and `until`."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query (topic, keywords, or exact technical identifiers).",
                        },
                        "product": {"type": "string", "description": "Optional product filter."},
                        "limit": {"type": "integer", "description": "Max hits (default 20)."},
                        "as_of": {
                            "type": "string",
                            "description": "Optional YYYY-MM-DD effective date.",
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_card",
                "description": (
                    "Return the full markdown of one card (concept or client memory) by id. "
                    "Strictly text-only; when visual assets are available and the card links "
                    "to them, appends a plain-text notice listing those asset ids for "
                    "inspection with `get_asset`. When source records are available and the "
                    "card cites resolvable records, appends a bounded plain-text "
                    "`Available source records` notice listing size, table count, top "
                    "sections, and technical anchors for inspection with `get_record` or "
                    "`find_records`."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "card_id": {"type": "string", "description": "Card id."},
                    },
                    "required": ["card_id"],
                },
            },
            {
                "name": "resolve",
                "description": (
                    "Load cards by id plus cross-linked neighbours within bundle limits. "
                    "Optionally pass `query` to rank each card's outgoing links under "
                    "bundle limits."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Seed card ids.",
                        },
                        "depth": {"type": "integer", "description": "Link hops (default 1)."},
                        "query": {
                            "type": "string",
                            "description": "Optional query to prioritize outgoing links.",
                        },
                    },
                    "required": ["ids"],
                },
            },
            {
                "name": "find_db_objects",
                "description": (
                    "Search database objects (tables, packages, procedures, ...) by name or "
                    "by what they mean. Use for schema-level questions (specific "
                    "tables/columns/keys/logic); then load the returned ids with "
                    "`get_db_object`, `resolve`, or `get_card`."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query."},
                        "kind": {"type": "string", "description": "Optional object kind."},
                        "module": {"type": "string", "description": "Optional module filter."},
                        "limit": {"type": "integer", "description": "Max hits (default 20)."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_db_object",
                "description": "Read one database-object card by its `<product>/db/...` id.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "object_id": {"type": "string", "description": "Database object card id."},
                    },
                    "required": ["object_id"],
                },
            },
            {
                "name": "find_records",
                "description": (
                    "Search records: source documents, field mappings, tables, and diagrams, "
                    "kept whole beside the cards. Use this for an exact value, a table row, "
                    "a mapped field, or a diagram edge. Hits are ranked in the newest "
                    "version of each record with a boost for exact technical identifiers of "
                    "the query. `kind` keeps one of doc, mapping, table, or diagram; "
                    "`record` keeps one record by its id without `@<version>`; and `card_id` "
                    "scopes the search to only the source records cited in that card's "
                    "`sources:` frontmatter (enforcing strict client isolation). Load a hit "
                    "with `get_record`."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query."},
                        "kind": {
                            "type": "string",
                            "enum": ["doc", "mapping", "table", "diagram"],
                            "description": "Optional record kind.",
                        },
                        "record": {
                            "type": "string",
                            "description": "Optional record id without @<version>.",
                        },
                        "card_id": {
                            "type": "string",
                            "description": (
                                "Optional card id to scope search to only the source records "
                                "cited in that card's `sources:` frontmatter."
                            ),
                        },
                        "limit": {"type": "integer", "description": "Max hits (default 20)."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_record",
                "description": (
                    "Return one element, multiple elements, or one version of a record by "
                    "its id: `<namespace>/<doc|mapping|table|diagram>/<name>@<version>"
                    "[#<element>]`, as `find_records` returns it and as a card cites it in "
                    "`sources`.\n\n"
                    "For whole document records (no `#<element>`):\n"
                    '- `mode="auto"` (default): returns the full clean body (`text`) plus '
                    "the `sections`/`tables`/`figures` outline (`inline_full: true`) in one "
                    "call when the body fits within 16 KB (16,384 bytes); otherwise returns "
                    "the outline with `text_bytes`, `inline_full: false` and a hint to pass "
                    '`mode="full"` or `sections=[...]`.\n'
                    '- `mode="full"`: returns paged full document text (`offset`, up to '
                    "`MAX_CHARS`).\n"
                    '- `mode="outline"`: returns the outline only.\n\n'
                    'Pass `sections=["sec-a", "sec-b", "t1"]` on a whole document record to '
                    "fetch multiple sections and/or tables in requested order within "
                    "`MAX_CHARS` (reporting any overflow in `truncated_sections`).\n\n"
                    'For tables (`#t1` or tables in `sections`): `table_format="markdown"` '
                    "(default) renders compact Markdown pipe tables (a leading `row` column "
                    "holds the row id) or `- [row id] key: value` bullet lines (2 columns); "
                    '`table_format="json"` preserves the raw JSON row array.\n\n'
                    "`newest_versions` says whether a newer version exists. If the answer "
                    "holds `next_offset`, pass it back as `offset` for the rest. "
                    "`{--text--}` is a deletion and `{++text++}` an insertion that the "
                    "source file still tracks."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "record_id": {
                            "type": "string",
                            "description": (
                                "Record id in `<namespace>/<doc|mapping|table|diagram>/"
                                "<name>@<version>[#<element>]` format."
                            ),
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Pagination offset from a prior `next_offset` (default 0).",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["auto", "outline", "full"],
                            "description": (
                                "Whole-document read mode: `auto` (default, auto-inlines "
                                "docs <= 16 KB alongside outline), `outline`, or `full`."
                            ),
                        },
                        "sections": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional list of section and/or table anchors (e.g. "
                                '`["sec-a", "t1"]`) to fetch in one call.'
                            ),
                        },
                        "table_format": {
                            "type": "string",
                            "enum": ["markdown", "json"],
                            "description": (
                                "Table rendering format: `markdown` (default, compact pipe "
                                "tables or 2-column bullet lines) or `json` (raw row array)."
                            ),
                        },
                    },
                    "required": ["record_id"],
                },
            },
        ]
        if self.assets_dir is not None:
            defs.append(
                {
                    "name": "get_asset",
                    "description": (
                        "Inspect one visual asset (PNG, JPEG, WebP, or GIF) by asset id "
                        "(e.g. `shared/<path>`) as metadata text plus an image block."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "asset_id": {"type": "string", "description": "Asset id."},
                        },
                        "required": ["asset_id"],
                    },
                }
            )
        return defs

    def _serialize_text(self, payload: Any) -> tuple[list[dict[str, Any]], str, bool]:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return [{"type": "text", "text": text}], text, False

    def execute(self, name: str, arguments: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], str, bool]:
        """Run one retrieval tool and return `(content_blocks, text_summary, had_image)`."""
        args = dict(arguments or {})
        if name == "list_concepts":
            return self._serialize_text(
                tools.list_concepts(
                    self.concepts_dir,
                    self.clients_dir,
                    client=self.client,
                    product=args.get("product"),
                )
            )

        if name == "find_concepts":
            query = str(args.get("query") or "")
            limit = int(args.get("limit", 20))
            return self._serialize_text(
                tools.find_concepts(
                    self.concepts_dir,
                    query,
                    clients_dir=self.clients_dir,
                    product=args.get("product"),
                    limit=limit,
                    client=self.client,
                    as_of=args.get("as_of"),
                    records_dir=self.records_dir or None,
                )
            )

        if name == "get_card":
            card_id = str(args.get("card_id") or "")
            card_client = client_of_id(card_id)
            if card_client is not None and (self.client is None or card_client != self.client):
                return self._serialize_text(
                    f"No card found with id '{card_id}' (out of scope for this evaluation)."
                )
            text = tools.get_card_text(
                self.concepts_dir,
                card_id,
                self.clients_dir,
                assets_dir=self.assets_dir,
                records_dir=self.records_dir or None,
            )
            return self._serialize_text(text)

        if name == "resolve":
            raw_ids = args.get("ids")
            if not isinstance(raw_ids, list):
                return self._serialize_text("Tool error: `ids` must be a list of card ids.")
            ids = [str(item) for item in raw_ids]
            depth = int(args.get("depth", 1))
            return self._serialize_text(
                tools.resolve_cards(
                    self.concepts_dir,
                    ids,
                    depth=depth,
                    max_cards=self.max_cards,
                    max_chars=self.max_chars,
                    clients_dir=self.clients_dir,
                    client=self.client,
                    query=args.get("query"),
                )
            )

        if name == "find_db_objects":
            query = str(args.get("query") or "")
            limit = int(args.get("limit", 20))
            return self._serialize_text(
                dbobjects.search(
                    self.concepts_dir,
                    query,
                    kind=args.get("kind"),
                    module=args.get("module"),
                    limit=limit,
                )
            )

        if name == "get_db_object":
            object_id = str(args.get("object_id") or "")
            parts = object_id.split("/")
            if (
                client_of_id(object_id) is not None
                or len(parts) < 3
                or parts[1] != "db"
                or any(seg in ("", ".", "..") for seg in parts)
            ):
                return self._serialize_text(
                    f"No database object found with id '{object_id}'."
                )
            text = tools.get_card_text(
                self.concepts_dir,
                object_id,
                None,
                assets_dir=self.assets_dir,
                records_dir=self.records_dir or None,
            )
            return self._serialize_text(text)

        if name == "find_records":
            query = str(args.get("query") or "")
            limit = int(args.get("limit", 20))
            raw_card_id = args.get("card_id")
            scoped_card_id = str(raw_card_id) if raw_card_id is not None else None
            return self._serialize_text(
                records.find(
                    self.records_dir,
                    self.clients_dir,
                    query,
                    client=self.client,
                    kind=args.get("kind"),
                    record=args.get("record"),
                    limit=limit,
                    card_id=scoped_card_id,
                    concepts_dir=self.concepts_dir,
                )
            )

        if name == "get_record":
            record_id = str(args.get("record_id") or "")
            offset = int(args.get("offset", 0))
            mode = args.get("mode", "auto")
            sections = args.get("sections")
            table_format = args.get("table_format", "markdown")
            return self._serialize_text(
                records.get(
                    self.records_dir,
                    self.clients_dir,
                    record_id,
                    client=self.client,
                    offset=offset,
                    max_chars=self.max_chars,
                    mode=mode,
                    sections=sections,
                    table_format=table_format,
                )
            )

        if name == "get_asset":
            if self.assets_dir is None:
                return self._serialize_text(
                    "Visual asset serving is disabled because ASSETS_DIR is not configured."
                )
            asset_id = str(args.get("asset_id") or "")
            loaded = assets.load_asset(self.assets_dir, asset_id, client=self.client)
            meta = loaded.metadata_json()
            blocks: list[dict[str, Any]] = [
                {"type": "text", "text": meta},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": loaded.mime_type,
                        "data": loaded.base64_data,
                    },
                },
            ]
            summary = f"{meta}\n[ImageContent mime={loaded.mime_type} bytes={loaded.size_bytes}]"
            return blocks, summary, True

        return self._serialize_text(f"Unknown tool: {name}")


# -- Live Anthropic Messages HTTP adapter (never prints or logs API keys) ---------------------


_EPHEMERAL_CACHE_CONTROL: dict[str, str] = {"type": "ephemeral"}


def _with_prompt_cache_breakpoints(
    *,
    system: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Attach Anthropic ephemeral prompt-caching breakpoints without mutating caller inputs."""
    system_blocks: list[dict[str, Any]] = (
        [
            {
                "type": "text",
                "text": system,
                "cache_control": dict(_EPHEMERAL_CACHE_CONTROL),
            }
        ]
        if system
        else []
    )

    cached_tools: list[dict[str, Any]] | None = None
    if tools:
        cached_tools = [dict(tool) for tool in tools]
        cached_tools[-1] = {
            **cached_tools[-1],
            "cache_control": dict(_EPHEMERAL_CACHE_CONTROL),
        }

    cached_messages: list[dict[str, Any]] = [dict(msg) for msg in messages]
    for idx in range(len(cached_messages) - 1, -1, -1):
        msg = cached_messages[idx]
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if content:
                cached_messages[idx] = {
                    **msg,
                    "content": [
                        {
                            "type": "text",
                            "text": content,
                            "cache_control": dict(_EPHEMERAL_CACHE_CONTROL),
                        }
                    ],
                }
        elif isinstance(content, list) and content:
            blocks = list(content)
            last_block = blocks[-1]
            if isinstance(last_block, Mapping):
                blocks[-1] = {
                    **last_block,
                    "cache_control": dict(_EPHEMERAL_CACHE_CONTROL),
                }
                cached_messages[idx] = {**msg, "content": blocks}
        break

    return system_blocks, cached_messages, cached_tools


class AnthropicHTTPClient:
    """Minimal Anthropic Messages API adapter over `httpx`. Never prints or logs the API key."""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str = DEFAULT_ANTHROPIC_BASE,
        timeout_s: float = 180.0,
        retries: int = 3,
        backoff_s: float = 2.0,
    ) -> None:
        self._api_key = api_key.strip()
        self.model = model
        self._url = base_url.rstrip("/") + "/v1/messages"
        self._timeout = timeout_s
        self._retries = max(1, retries)
        self._backoff = backoff_s

    def __repr__(self) -> str:
        return f"AnthropicHTTPClient(model={self.model!r}, url={self._url!r})"

    def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS_ANSWER,
        json_schema: dict[str, Any] | None = None,
    ) -> ModelResponse:
        del json_schema  # Schema is embedded in the judge prompt for universal endpoint support.
        if not self._api_key:
            raise DeepEvalConfigError(
                "ANTHROPIC_API_KEY is empty. Export ANTHROPIC_API_KEY before running live eval-deep."
            )
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }
        system_blocks, cached_messages, cached_tools = _with_prompt_cache_breakpoints(
            system=system,
            messages=messages,
            tools=tools,
        )
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": cached_messages,
        }
        if system_blocks:
            body["system"] = system_blocks
        if cached_tools:
            body["tools"] = cached_tools

        error = "no attempt was made"
        for attempt in range(self._retries):
            retryable = True
            try:
                resp = httpx.post(self._url, headers=headers, json=body, timeout=self._timeout)
                resp.raise_for_status()
                return _parse_anthropic_response(resp.json())
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                error = f"HTTP {status}: {_api_error_message(exc.response)}"
                retryable = status == 429 or status >= 500
            except httpx.HTTPError as exc:
                error = f"{type(exc).__name__}: {exc}"
            except (ValueError, KeyError, TypeError) as exc:
                error = f"unreadable response ({type(exc).__name__}: {exc})"
                retryable = False
            if not retryable or attempt + 1 >= self._retries:
                break
            time.sleep(self._backoff * (attempt + 1))
        return ModelResponse(text="", tool_calls=(), stop_reason="error", error=error[:500])


def _api_error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        message = body["error"]["message"]
        if isinstance(message, str) and message.strip():
            return message.strip()
    except (ValueError, KeyError, TypeError):
        pass
    return (resp.text or "").strip()[:300] or "no error body"


def _parse_anthropic_response(payload: Mapping[str, Any]) -> ModelResponse:
    content = payload.get("content") or []
    text_parts: list[str] = []
    tool_calls: list[ToolUseCall] = []
    raw_blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = str(block.get("text") or "")
            text_parts.append(txt)
            raw_blocks.append({"type": "text", "text": txt})
        elif btype == "tool_use":
            tc = ToolUseCall(
                id=str(block.get("id") or ""),
                name=str(block.get("name") or ""),
                input=dict(block.get("input") or {}),
            )
            tool_calls.append(tc)
            raw_blocks.append(
                {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
            )
    raw_usage = payload.get("usage") or {}
    usage = TokenUsage(
        input_tokens=int(raw_usage.get("input_tokens") or 0),
        output_tokens=int(raw_usage.get("output_tokens") or 0),
        cache_creation_input_tokens=int(raw_usage.get("cache_creation_input_tokens") or 0),
        cache_read_input_tokens=int(raw_usage.get("cache_read_input_tokens") or 0),
    )
    return ModelResponse(
        text="\n".join(text_parts).strip(),
        tool_calls=tuple(tool_calls),
        stop_reason=str(payload.get("stop_reason") or "end_turn"),
        usage=usage,
        raw_content=tuple(raw_blocks),
    )


# -- Prompts & judge schema/validation --------------------------------------------------------


def build_system_prompt(
    suite: SuiteConfig,
    *,
    max_tool_calls_per_turn: int,
    has_assets: bool,
) -> str:
    if suite.system_prompt:
        return suite.system_prompt
    asset_line = (
        "- `get_asset`: inspect visual diagrams or screenshots listed on cards when needed.\n"
        if has_assets
        else ""
    )
    return (
        f"You are a technical specialist answering multi-turn questions using the "
        f"{suite.corpus_name}.\n"
        "You have read-only access to the knowledge base through these retrieval tools:\n"
        "- `find_concepts`, `get_card`, `resolve`, `list_concepts`: search and read concept cards "
        "and linked cards.\n"
        "- `find_db_objects`, `get_db_object`: search and read database-object cards.\n"
        "- `find_records`, `get_record`: search and read ingested source records.\n"
        f"{asset_line}\n"
        "Strict grounding rules:\n"
        "- Retrieve evidence with tools before answering. Do not guess parameter names, endpoints, "
        "table columns, error codes, or limits from memory.\n"
        "- State clearly what is documented as standard behavior versus what requires custom work "
        "or is not documented in the knowledge base.\n"
        "- Cite the card IDs, record IDs, or asset IDs you used at the end of each turn.\n"
        f"- Keep each turn concise and structured (at most {max_tool_calls_per_turn} tool calls per turn)."
    )


def build_judge_schema(dimensions: Sequence[str]) -> dict[str, Any]:
    dim_props = {
        dim: {
            "type": "object",
            "properties": {
                "score": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
                "pass": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["score", "pass", "reason"],
            "additionalProperties": False,
        }
        for dim in dimensions
    }
    return {
        "type": "object",
        "properties": {
            "dimensions": {
                "type": "object",
                "properties": dim_props,
                "required": list(dimensions),
                "additionalProperties": False,
            },
            "hallucination_count": {"type": "integer", "minimum": 0},
            "hallucinations": {"type": "array", "items": {"type": "string"}},
            "card_vs_raw_source_gaps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "raw_source_ref": {"type": "string"},
                        "missing_detail": {"type": "string"},
                        "severity": {"type": "string", "enum": list(_VALID_SEVERITIES)},
                    },
                    "required": ["raw_source_ref", "missing_detail", "severity"],
                    "additionalProperties": False,
                },
            },
            "overall_pass": {"type": "boolean"},
            "overall_summary": {"type": "string"},
        },
        "required": [
            "dimensions",
            "hallucination_count",
            "hallucinations",
            "card_vs_raw_source_gaps",
            "overall_pass",
            "overall_summary",
        ],
        "additionalProperties": False,
    }


def build_judge_system_prompt(suite: SuiteConfig) -> str:
    dim_lines = []
    for idx, dim in enumerate(suite.scored_dimensions, start=1):
        desc = suite.dimension_descriptions.get(
            dim, f"Score 1-5 and pass/fail (>={PASS_SCORE_MIN} passes)."
        )
        dim_lines.append(f"{idx}. {dim}: {desc} Score 1-5 and pass/fail (>={PASS_SCORE_MIN} passes).")
    schema_text = json.dumps(build_judge_schema(suite.scored_dimensions), indent=2)
    return (
        f"You are a strict ground-truth auditor grading a multi-turn conversation over the "
        f"{suite.corpus_name}.\n"
        "Grade the conversation directly against the VERBATIM RAW SOURCES provided (not only "
        "against retrieved concept cards).\n\n"
        "Scored rubric dimensions:\n"
        + "\n".join(dim_lines)
        + "\n\n"
        "Structural checks:\n"
        "- hallucinations: list every factual claim that contradicts the raw sources or invents "
        "undocumented identifiers, endpoints, parameters, or behavior. Set `hallucination_count` "
        "to the exact number of items.\n"
        "- card_vs_raw_source_gaps: list every important technical detail present in the RAW "
        "SOURCES that was missing from the assistant's retrieved cards or answers. Cite "
        "`raw_source_ref`, `missing_detail`, and `severity` (`low`, `medium`, or `high`). A tool "
        "result marked `[truncated: shown N of M chars]` is incomplete: never blame a card for "
        "missing a detail that could sit in the cut part.\n"
        "- overall_pass: true only when every scored dimension passes and `hallucination_count` is 0.\n\n"
        "Reply with ONLY valid JSON matching this schema:\n"
        f"{schema_text}"
    )


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_judge_verdict(
    raw_text: str | None,
    dimensions: Sequence[str],
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """Parse and strictly validate a judge JSON reply.

    Returns `(verdict, judge_empty, judge_error)`. Malformed or empty replies never pass.
    """
    if not (raw_text or "").strip():
        return None, True, "judge returned an empty response"

    data = extract_json(raw_text or "")
    if not isinstance(data, dict):
        return None, False, "judge reply did not contain a valid JSON object"

    raw_dims = data.get("dimensions")
    if not isinstance(raw_dims, dict):
        return None, False, "judge JSON is missing `dimensions` object"

    parsed_dims: dict[str, dict[str, Any]] = {}
    for dim in dimensions:
        entry = raw_dims.get(dim)
        if not isinstance(entry, dict):
            return None, False, f"judge JSON is missing dimension {dim!r}"
        score = entry.get("score")
        passed = entry.get("pass")
        reason = entry.get("reason")
        if not _is_strict_int(score) or not 1 <= score <= 5:
            return None, False, f"dimension {dim!r} score must be an integer 1..5"
        if not isinstance(passed, bool):
            return None, False, f"dimension {dim!r} pass must be a boolean"
        if not isinstance(reason, str):
            return None, False, f"dimension {dim!r} reason must be a string"
        parsed_dims[dim] = {"score": score, "pass": score >= PASS_SCORE_MIN, "reason": reason}

    raw_halluc = data.get("hallucinations")
    if not isinstance(raw_halluc, list) or not all(isinstance(h, str) for h in raw_halluc):
        return None, False, "judge JSON `hallucinations` must be a list of strings"
    halluc_count = data.get("hallucination_count")
    if halluc_count is not None and (not _is_strict_int(halluc_count) or halluc_count < 0):
        return None, False, "judge JSON `hallucination_count` must be a non-negative integer"

    raw_gaps = data.get("card_vs_raw_source_gaps")
    if not isinstance(raw_gaps, list):
        return None, False, "judge JSON `card_vs_raw_source_gaps` must be a list"
    parsed_gaps: list[dict[str, str]] = []
    for idx, gap in enumerate(raw_gaps):
        if not isinstance(gap, dict):
            return None, False, f"gap #{idx} must be an object"
        ref = gap.get("raw_source_ref")
        detail = gap.get("missing_detail")
        severity = str(gap.get("severity") or "").strip().lower()
        if not isinstance(ref, str) or not ref.strip():
            return None, False, f"gap #{idx} is missing `raw_source_ref`"
        if not isinstance(detail, str) or not detail.strip():
            return None, False, f"gap #{idx} is missing `missing_detail`"
        if severity not in _VALID_SEVERITIES:
            return None, False, f"gap #{idx} has invalid severity {severity!r}"
        parsed_gaps.append(
            {"raw_source_ref": ref.strip(), "missing_detail": detail.strip(), "severity": severity}
        )

    overall_pass = data.get("overall_pass")
    overall_summary = data.get("overall_summary")
    if not isinstance(overall_pass, bool):
        return None, False, "judge JSON `overall_pass` must be a boolean"
    if not isinstance(overall_summary, str):
        return None, False, "judge JSON `overall_summary` must be a string"

    verdict = {
        "dimensions": parsed_dims,
        "hallucination_count": len(raw_halluc),
        "hallucinations": list(raw_halluc),
        "card_vs_raw_source_gaps": parsed_gaps,
        "overall_pass": not raw_halluc and all(d["pass"] for d in parsed_dims.values()),
        "overall_summary": overall_summary,
    }
    return verdict, False, None


def empty_model_roles(summary: Mapping[str, Any]) -> list[tuple[str, int]]:
    """Return `(role, count)` for every model role that returned nothing on at least one scenario."""
    return [
        (role, int(summary[f"{role}_empty"]))
        for role in _EMPTY_MODEL_ROLES
        if int(summary.get(f"{role}_empty") or 0) > 0
    ]


# -- Multi-turn scenario runner ---------------------------------------------------------------


def _assistant_blocks_from_response(resp: ModelResponse) -> list[dict[str, Any]]:
    if resp.raw_content:
        return [dict(b) for b in resp.raw_content]
    blocks: list[dict[str, Any]] = []
    if resp.text:
        blocks.append({"type": "text", "text": resp.text})
    for tc in resp.tool_calls:
        blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input})
    return blocks


def _build_judge_user_prompt(
    scenario: Mapping[str, Any],
    turn_logs: Sequence[Mapping[str, Any]],
    tool_trace: Sequence[Mapping[str, Any]],
    raw_sources: Sequence[RawSource],
) -> str:
    parts: list[str] = [
        f"SCENARIO ID: {scenario['id']}",
        f"TITLE: {scenario['title']}",
    ]
    if scenario.get("expected_facts"):
        parts.append(f"EXPECTED FACTS: {json.dumps(scenario['expected_facts'], ensure_ascii=False)}")
    if scenario.get("expected_card_ids"):
        parts.append(
            f"EXPECTED CARD IDS: {json.dumps(scenario['expected_card_ids'], ensure_ascii=False)}"
        )
    if scenario.get("expected_asset_ids"):
        parts.append(
            f"EXPECTED ASSET IDS: {json.dumps(scenario['expected_asset_ids'], ensure_ascii=False)}"
        )
    if scenario.get("notes"):
        parts.append(f"NOTES: {scenario['notes']}")
    if scenario.get("rubric"):
        parts.append(f"RUBRIC: {json.dumps(scenario['rubric'], ensure_ascii=False)}")

    parts.append("\n=== MULTI-TURN CONVERSATION TRANSCRIPT ===")
    for tl in turn_logs:
        parts.append(f"\n--- TURN {tl['turn']} USER ---\n{tl['user']}")
        parts.append(
            f"\n--- TURN {tl['turn']} ASSISTANT "
            f"(tool_calls={tl['tool_calls']}, tools={tl['tools']}) ---\n{tl['assistant']}"
        )

    parts.append("\n=== TOOL CALL TRACE ===")
    for tc in tool_trace:
        excerpt = tc["result_excerpt"]
        marker = (
            f"\n[truncated: shown {len(excerpt)} of {tc['result_chars']} chars]"
            if tc["result_chars"] > len(excerpt)
            else ""
        )
        parts.append(
            f"[Turn {tc['turn']} | {tc['tool']}({json.dumps(tc['input'], ensure_ascii=False)}) | "
            f"capped={tc['capped']} | had_image={tc['had_image']} | chars={tc['result_chars']}]\n"
            f"{excerpt}{marker}"
        )

    parts.append("\n=== VERBATIM RAW SOURCES (GROUND TRUTH) ===")
    for rs in raw_sources:
        parts.append(
            f"\n--- RAW SOURCE ({rs.source_kind}): {rs.ref} "
            f"(chars={rs.chars}, truncated={rs.truncated}) ---\n{rs.text}"
        )
    return "\n".join(parts)


def run_scenario(
    scenario: Mapping[str, Any],
    *,
    executor: RetrievalToolExecutor,
    raw_sources: Sequence[RawSource],
    answer_llm: DeepEvalLLM,
    judge_llm: DeepEvalLLM,
    suite: SuiteConfig,
    spend: SpendTracker,
    max_tool_calls_per_turn: int = DEFAULT_MAX_TOOL_CALLS_PER_TURN,
    max_tokens_answer: int = DEFAULT_MAX_TOKENS_ANSWER,
    max_tokens_judge: int = DEFAULT_MAX_TOKENS_JUDGE,
) -> dict[str, Any]:
    """Run one multi-turn conversation against live retrieval tools and grade against raw sources."""
    t0 = time.monotonic()
    tool_defs = executor.tool_definitions()
    system_prompt = build_system_prompt(
        suite,
        max_tool_calls_per_turn=max_tool_calls_per_turn,
        has_assets=executor.has_assets,
    )
    messages: list[dict[str, Any]] = []
    turn_logs: list[dict[str, Any]] = []
    tool_trace: list[dict[str, Any]] = []
    tools_used: set[str] = set()
    cards_opened: list[str] = []
    records_opened: list[str] = []
    assets_inspected: list[str] = []
    calls_this_scenario = 0
    capped_tool_calls = 0
    answer_empty = False
    answer_error: str | None = None
    rounds_exhausted = False
    cost_start = spend.total
    tokens_start = {model_name: dict(bucket) for model_name, bucket in spend.tokens.items()}

    for turn_idx, user_prompt in enumerate(scenario["turns"], start=1):
        messages.append({"role": "user", "content": user_prompt})
        turn_tools: list[str] = []
        turn_answer = ""
        turn_error: str | None = None
        turn_exhausted = False
        calls_this_turn = 0
        max_rounds = max_tool_calls_per_turn + 2

        for round_idx in range(max_rounds):
            spend.check()
            resp = answer_llm.create(
                system=system_prompt,
                messages=messages,
                tools=tool_defs,
                max_tokens=max_tokens_answer,
            )
            spend.charge(answer_llm.model, resp.usage)
            if resp.error:
                turn_error = resp.error
                turn_answer = ""
                break
            assistant_blocks = _assistant_blocks_from_response(resp)
            if assistant_blocks:
                messages.append({"role": "assistant", "content": assistant_blocks})

            turn_answer = (resp.text or "").strip()
            if not resp.tool_calls or resp.stop_reason != "tool_use":
                break
            if round_idx + 1 >= max_rounds:
                turn_exhausted = True

            tool_result_blocks: list[dict[str, Any]] = []
            for tc in resp.tool_calls:
                inp = dict(tc.input or {})
                cap_reason: str | None = None
                if calls_this_turn >= max_tool_calls_per_turn:
                    cap_reason = "per_turn"

                if cap_reason is not None:
                    capped_tool_calls += 1
                    msg = (
                        f"Tool call limit ({max_tool_calls_per_turn}) reached for this turn. "
                        "Answer now using the evidence already retrieved."
                    )
                    blocks: list[dict[str, Any]] = [{"type": "text", "text": msg}]
                    log_txt = msg
                    had_img = False
                else:
                    calls_this_turn += 1
                    calls_this_scenario += 1
                    tools_used.add(tc.name)
                    if tc.name in ("get_card", "get_db_object"):
                        cid = inp.get("card_id") or inp.get("object_id")
                        if cid:
                            cards_opened.append(str(cid))
                    elif tc.name == "get_record" and inp.get("record_id"):
                        records_opened.append(str(inp["record_id"]))
                    elif tc.name == "get_asset" and inp.get("asset_id"):
                        assets_inspected.append(str(inp["asset_id"]))
                    try:
                        blocks, log_txt, had_img = executor.execute(tc.name, inp)
                    except Exception as exc:  # noqa: BLE001
                        log_txt = f"Tool error: {exc}"
                        blocks = [{"type": "text", "text": log_txt}]
                        had_img = False

                turn_tools.append(tc.name)
                tool_trace.append(
                    {
                        "turn": turn_idx,
                        "tool": tc.name,
                        "input": inp,
                        "capped": cap_reason is not None,
                        "cap_reason": cap_reason,
                        "had_image": had_img,
                        "result_chars": len(log_txt),
                        "result_excerpt": (
                            log_txt
                            if tc.name in CARD_TOOLS
                            else log_txt[:TOOL_TRACE_EXCERPT_CHARS]
                        ),
                    }
                )
                tool_result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tc.id,
                        "content": blocks,
                    }
                )
            messages.append({"role": "user", "content": tool_result_blocks})

        turn_is_empty = not turn_answer and not turn_exhausted
        if turn_is_empty:
            answer_empty = True
        if turn_exhausted:
            rounds_exhausted = True
        turn_logs.append(
            {
                "turn": turn_idx,
                "user": user_prompt,
                "assistant": turn_answer,
                "tool_calls": calls_this_turn,
                "tools": turn_tools,
                "empty": turn_is_empty,
                "rounds_exhausted": turn_exhausted,
                "error": turn_error,
            }
        )
        if turn_error:
            answer_error = turn_error
            break

    # Grade the conversation directly against the verbatim raw sources.
    verdict: dict[str, Any] | None = None
    judge_empty = False
    judge_error: str | None = None
    judge_api_error: str | None = None
    if not answer_empty:
        spend.check()
        judge_system = build_judge_system_prompt(suite)
        judge_user = _build_judge_user_prompt(scenario, turn_logs, tool_trace, raw_sources)
        judge_schema = build_judge_schema(suite.scored_dimensions)
        jresp = judge_llm.create(
            system=judge_system,
            messages=[{"role": "user", "content": judge_user}],
            max_tokens=max_tokens_judge,
            json_schema=judge_schema,
        )
        spend.charge(judge_llm.model, jresp.usage)
        judge_api_error = jresp.error
        verdict, judge_empty, judge_error = parse_judge_verdict(jresp.text, suite.scored_dimensions)

    hallucinations = list(verdict["hallucinations"]) if verdict else []
    gaps = list(verdict["card_vs_raw_source_gaps"]) if verdict else []
    overall_pass = (
        bool(verdict["overall_pass"]) if verdict and not rounds_exhausted else False
    )

    scenario_tokens: dict[str, dict[str, int]] = {}
    for model_name, bucket in spend.tokens.items():
        before = tokens_start.get(model_name)
        delta = {
            key: bucket[key] - (before[key] if before else 0)
            for key in ("input", "cache_write", "cache_read", "output", "calls")
        }
        if delta["calls"] > 0:
            scenario_tokens[model_name] = delta

    return {
        "id": scenario["id"],
        "title": scenario["title"],
        "turns_count": len(turn_logs),
        "total_tool_calls": calls_this_scenario,
        "capped_tool_calls": capped_tool_calls,
        "tools_used": sorted(tools_used),
        "cards_opened": sorted(set(cards_opened)),
        "records_opened": sorted(set(records_opened)),
        "assets_inspected": sorted(set(assets_inspected)),
        "raw_sources_checked": [
            {
                "ref": rs.ref,
                "source_kind": rs.source_kind,
                "chars": rs.chars,
                "included_chars": rs.included_chars,
                "truncated": rs.truncated,
            }
            for rs in raw_sources
        ],
        "turns": turn_logs,
        "tool_trace": tool_trace,
        "answer_empty": answer_empty,
        "answer_error": answer_error,
        "rounds_exhausted": rounds_exhausted,
        "judge_empty": judge_empty,
        "judge_api_error": judge_api_error,
        "judge_error": judge_error,
        "verdict": verdict,
        "hallucinations": hallucinations,
        "card_vs_raw_source_gaps": gaps,
        "overall_pass": overall_pass,
        "tokens_by_model": scenario_tokens,
        "cost_usd": round(spend.total - cost_start, 6),
        "seconds": round(time.monotonic() - t0, 2),
    }


# -- Aggregation & ASD-STE100 Markdown scorecard ----------------------------------------------


def summarize_results(
    results: Sequence[Mapping[str, Any]],
    *,
    suite: SuiteConfig,
    spend: SpendTracker,
    scenarios_requested: int,
    answer_model: str,
    judge_model: str,
    client: str | None,
    budget_exceeded: bool = False,
    halted_reason: str | None = None,
) -> dict[str, Any]:
    completed = len(results)
    judged = [r for r in results if r.get("verdict") is not None]
    judged_n = len(judged)

    dim_pass: dict[str, int] = {}
    dim_pass_rate: dict[str, float] = {}
    dim_mean_score: dict[str, float] = {}
    for dim in suite.scored_dimensions:
        passes = sum(1 for r in judged if r["verdict"]["dimensions"][dim]["pass"])
        scores = [int(r["verdict"]["dimensions"][dim]["score"]) for r in judged]
        dim_pass[dim] = passes
        dim_pass_rate[dim] = round(passes / completed, 4) if completed else 0.0
        dim_mean_score[dim] = round(sum(scores) / judged_n, 3) if judged_n else 0.0

    gaps_by_severity = {sev: 0 for sev in _VALID_SEVERITIES}
    total_hallucinations = 0
    for r in results:
        verdict = r.get("verdict")
        if verdict:
            total_hallucinations += int(verdict["hallucination_count"])
            for gap in verdict["card_vs_raw_source_gaps"]:
                sev = gap["severity"]
                if sev in gaps_by_severity:
                    gaps_by_severity[sev] += 1

    overall_pass = sum(1 for r in results if r.get("overall_pass") is True)
    answer_empty_n = sum(1 for r in results if r.get("answer_empty"))
    judge_empty_n = sum(1 for r in results if r.get("judge_empty"))
    judge_error_n = sum(1 for r in results if r.get("judge_error"))
    rounds_exhausted_n = sum(1 for r in results if r.get("rounds_exhausted"))
    model_errors = {
        role: next((str(r[key]) for r in results if r.get(key)), None)
        for role, key in (("answer", "answer_error"), ("judge", "judge_api_error"))
    }

    summary: dict[str, Any] = {
        "corpus_name": suite.corpus_name,
        "client": client,
        "clients_dir_isolated": client is None,
        "answer_model": answer_model,
        "judge_model": judge_model,
        "dimensions": list(suite.scored_dimensions),
        "scenarios_requested": scenarios_requested,
        "scenarios_completed": completed,
        "overall_pass": overall_pass,
        "overall_pass_rate": round(overall_pass / completed, 4) if completed else 0.0,
        "dimension_pass": dim_pass,
        "dimension_pass_rate": dim_pass_rate,
        "dimension_mean_score": dim_mean_score,
        "total_hallucinations": total_hallucinations,
        "total_gaps": sum(gaps_by_severity.values()),
        "gaps_by_severity": gaps_by_severity,
        "total_turns": sum(int(r.get("turns_count") or 0) for r in results),
        "total_tool_calls": sum(int(r.get("total_tool_calls") or 0) for r in results),
        "capped_tool_calls": sum(int(r.get("capped_tool_calls") or 0) for r in results),
        "answer_empty": answer_empty_n,
        "rounds_exhausted": rounds_exhausted_n,
        "judge_empty": judge_empty_n,
        "model_errors": {role: msg for role, msg in model_errors.items() if msg},
        "judge_errors": judge_error_n,
        "budget_exceeded": budget_exceeded,
        "halted_reason": halted_reason,
        "max_spend_usd": round(spend.cap, 6),
        "spend_usd": round(spend.total, 6),
        "spend_by_model": {k: round(v, 6) for k, v in spend.by_model.items()},
        "tokens_by_model": {m: dict(b) for m, b in spend.tokens.items()},
    }
    empty_roles = [role for role, _count in empty_model_roles(summary)]
    summary["empty_model_roles"] = empty_roles
    summary["failed"] = bool(empty_roles or judge_error_n > 0 or budget_exceeded)
    return summary


def render_markdown_report(
    results: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
) -> str:
    """Render a concise ASD-STE100 plain-English Markdown scorecard."""
    dims: list[str] = list(summary["dimensions"])
    completed = int(summary["scenarios_completed"])
    requested = int(summary["scenarios_requested"])
    isolation_note = (
        "CLIENTS_DIR disabled (shared corpus only)"
        if summary["clients_dir_isolated"]
        else f"Scoped to client `{summary['client']}` only"
    )
    gaps_by_sev = summary["gaps_by_severity"]

    lines: list[str] = [
        f"# Deep Multi-Turn Raw-Source Evaluation Scorecard: {summary['corpus_name']}",
        "",
        (
            f"- **Scenarios completed:** {completed}/{requested} "
            f"({summary['total_turns']} turns, {summary['total_tool_calls']} tool calls, "
            f"{summary['capped_tool_calls']} capped)"
        ),
        (
            f"- **Models:** `{summary['answer_model']}` (assistant) and "
            f"`{summary['judge_model']}` (raw-source judge)"
        ),
        f"- **Client isolation:** {isolation_note}",
        f"- **Spend:** ${summary['spend_usd']:.4f} of ${summary['max_spend_usd']:.2f} cap",
    ]
    if summary.get("budget_exceeded"):
        lines.append(f"- **Run status:** HALTED ({summary.get('halted_reason') or 'max_spend_exceeded'})")
    elif summary.get("empty_model_roles"):
        lines.append(
            f"- **Run status:** FAILED (empty model roles: {', '.join(summary['empty_model_roles'])})"
        )
    elif int(summary.get("judge_errors") or 0) > 0:
        lines.append(f"- **Run status:** FAILED ({summary['judge_errors']} judge error(s))")
    else:
        lines.append("- **Run status:** COMPLETE")

    lines.extend(
        [
            "",
            "## 1. Aggregate Scorecard",
            "",
            "| Metric | Result | Notes |",
            "|---|---:|---|",
            (
                f"| **Overall pass rate** | "
                f"**{summary['overall_pass']}/{completed} ({100 * summary['overall_pass_rate']:.1f}%)** | "
                "All scored dimensions pass with zero hallucinations |"
            ),
        ]
    )
    for dim in dims:
        p = summary["dimension_pass"][dim]
        rate = 100 * summary["dimension_pass_rate"][dim]
        mean = summary["dimension_mean_score"][dim]
        lines.append(f"| `{dim}` | {p}/{completed} ({rate:.1f}%) | Mean score: {mean:.2f}/5 |")
    lines.append(
        f"| `hallucinations` | {summary['total_hallucinations']} | Total flagged claims |"
    )
    lines.append(
        f"| `card_vs_raw_source_gaps` | {summary['total_gaps']} | "
        f"High: {gaps_by_sev['high']}, Medium: {gaps_by_sev['medium']}, Low: {gaps_by_sev['low']} |"
    )

    lines.extend(["", "## 2. Per-Scenario Results", ""])
    dim_headers = " | ".join(f"`{d}`" for d in dims)
    dim_align = " | ".join("---:" for _ in dims)
    lines.append(
        f"| Scenario | Turns | Tools | {dim_headers} | Hallucinations | Gaps | Overall | USD |"
    )
    lines.append(f"|---|---:|---:| {dim_align} |---:|---:|---|---:|")
    for r in results:
        verdict = r.get("verdict")
        if verdict:
            dim_cells = " | ".join(
                f"{verdict['dimensions'][d]['score']}/5 "
                f"({'PASS' if verdict['dimensions'][d]['pass'] else 'FAIL'})"
                for d in dims
            )
            halluc_cell = str(verdict["hallucination_count"])
            gap_cell = str(len(verdict["card_vs_raw_source_gaps"]))
            status = "PASS" if r["overall_pass"] else "FAIL"
        else:
            dim_cells = " | ".join("ERROR" for _ in dims)
            halluc_cell = "-"
            gap_cell = "-"
            status = "ERROR"
        lines.append(
            f"| `{r['id']}` | {r['turns_count']} | {r['total_tool_calls']} | "
            f"{dim_cells} | {halluc_cell} | {gap_cell} | **{status}** | ${r['cost_usd']:.4f} |"
        )

    lines.extend(["", "## 3. Hallucinations and `card_vs_raw_source_gaps`", ""])
    for r in results:
        lines.append(f"### `{r['id']}` - {r['title']}")
        verdict = r.get("verdict")
        if r.get("answer_empty"):
            lines.append("- **Warning:** Assistant returned an empty response on one or more turns.")
        if r.get("judge_error"):
            lines.append(f"- **Judge error:** {r['judge_error']}")
        if verdict:
            lines.append(f"- **Summary:** {verdict['overall_summary']}")
            for dim in dims:
                info = verdict["dimensions"][dim]
                lines.append(f"- **`{dim}` ({info['score']}/5):** {info['reason']}")
            if verdict["hallucinations"]:
                lines.append("- **Hallucinations:**")
                for h in verdict["hallucinations"]:
                    lines.append(f"  - {h}")
            else:
                lines.append("- **Hallucinations:** None")
            if verdict["card_vs_raw_source_gaps"]:
                lines.append("- **`card_vs_raw_source_gaps`:**")
                for g in verdict["card_vs_raw_source_gaps"]:
                    lines.append(
                        f"  - `[{g['severity'].upper()}]` `{g['raw_source_ref']}`: "
                        f"{g['missing_detail']}"
                    )
            else:
                lines.append("- **`card_vs_raw_source_gaps`:** None")
        lines.append("")

    lines.extend(
        [
            "## 4. Token and Spend Ledger",
            "",
            "| Model | Calls | Input | Cache Write | Cache Read | Output | USD |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    tokens_by_model: Mapping[str, Mapping[str, int]] = summary.get("tokens_by_model") or {}
    spend_by_model: Mapping[str, float] = summary.get("spend_by_model") or {}
    for model, tok in sorted(tokens_by_model.items()):
        lines.append(
            f"| `{model}` | {tok['calls']} | {tok['input']:,} | {tok['cache_write']:,} | "
            f"{tok['cache_read']:,} | {tok['output']:,} | ${spend_by_model.get(model, 0.0):.4f} |"
        )
    lines.append(
        f"| **Total** | **{sum(t['calls'] for t in tokens_by_model.values())}** | "
        f"- | - | - | - | **${summary['spend_usd']:.4f}** |"
    )
    lines.append("")
    return "\n".join(lines)


# -- Top-level orchestration & CLI ------------------------------------------------------------


def _validate_eval_roots(
    *,
    concepts_dir: Path | str,
    records_dir: Path | str,
    clients_dir: Path | str,
    assets_dir: Path | str,
    client: str | None,
    scenarios: Sequence[Mapping[str, Any]],
) -> tuple[Path, Path | None, str, Path | None]:
    concepts = corpus_cards(str(concepts_dir))

    validated_client = validate_client_name(client)
    effective_clients: Path | None = None
    if validated_client is not None:
        given_clients = str(clients_dir or "").strip()
        if not given_clients:
            raise DeepEvalConfigError(
                f"CLIENTS_DIR is not set, but --client={validated_client!r} was requested. "
                "Set CLIENTS_DIR to the corpus client directory, or omit --client for a "
                "shared-only evaluation."
            )
        cpath = Path(given_clients).expanduser()
        if not cpath.is_dir():
            raise DeepEvalConfigError(
                f"CLIENTS_DIR={given_clients} is not a directory, so --client={validated_client!r} "
                "cannot be evaluated."
            )
        effective_clients = cpath.resolve()

    rdir_str = str(records_dir or "").strip()
    uses_record_refs = any(
        parse_id(ref.strip()) is not None
        for sc in scenarios
        for ref in sc["raw_source_refs"]
    )
    if rdir_str:
        try:
            require_shared_records(rdir_str)
        except ValueError as exc:
            raise DeepEvalConfigError(str(exc)) from exc
    elif uses_record_refs and validated_client is None:
        raise DeepEvalConfigError(
            "RECORDS_DIR is not set, but scenarios reference record IDs in raw_source_refs. "
            "Set RECORDS_DIR to the shared records directory before running eval-deep."
        )

    try:
        effective_assets = assets.require_assets_dir(
            assets_dir,
            corpus_dirs={
                "CONCEPTS_DIR": concepts,
                "CLIENTS_DIR": effective_clients or "",
                "RECORDS_DIR": rdir_str,
            },
        )
    except ValueError as exc:
        raise DeepEvalConfigError(str(exc)) from exc

    return concepts, effective_clients, rdir_str, effective_assets


def run_deep_eval(
    *,
    scenarios_path: Path,
    out_dir: Path,
    concepts_dir: Path | str,
    answer_llm: DeepEvalLLM,
    judge_llm: DeepEvalLLM,
    records_dir: Path | str = "",
    clients_dir: Path | str = "",
    assets_dir: Path | str = "",
    corpus_root: Path | None = None,
    suite_config_path: Path | None = None,
    client: str | None = None,
    scenario_ids: Sequence[str] | None = None,
    max_spend: float = DEFAULT_MAX_SPEND_USD,
    max_tool_calls_per_turn: int = DEFAULT_MAX_TOOL_CALLS_PER_TURN,
    max_cards: int = 8,
    max_chars: int = 40_000,
    max_chars_per_source: int = DEFAULT_MAX_CHARS_PER_SOURCE,
    max_total_source_chars: int = DEFAULT_MAX_TOTAL_SOURCE_CHARS,
) -> dict[str, Any]:
    """Validate inputs, run multi-turn raw-source evaluation, and write output artifacts."""
    if max_tool_calls_per_turn < 1:
        raise DeepEvalConfigError("--max-tool-calls-per-turn must be >= 1")

    validated_client = validate_client_name(client)
    suite = load_suite_config(suite_config_path, scenarios_path=scenarios_path)
    spend = SpendTracker(cap=max_spend, prices=suite.prices)
    scenarios = load_scenarios(scenarios_path, client=validated_client)

    if scenario_ids:
        want = {sid.strip() for sid in scenario_ids if sid.strip()}
        scenarios = [s for s in scenarios if s["id"] in want]
        if not scenarios:
            raise DeepEvalConfigError(f"no scenarios matched --ids={','.join(sorted(want))!r}")

    concepts, effective_clients, rdir_str, effective_assets = _validate_eval_roots(
        concepts_dir=concepts_dir,
        records_dir=records_dir,
        clients_dir=clients_dir,
        assets_dir=assets_dir,
        client=validated_client,
        scenarios=scenarios,
    )

    configured_clients = (
        Path(str(clients_dir).strip()).expanduser() if str(clients_dir or "").strip() else None
    )

    # Pre-validate ALL raw_source_refs before making any LLM call.
    preloaded_sources: dict[str, list[RawSource]] = {}
    for sc in scenarios:
        preloaded_sources[sc["id"]] = load_raw_sources(
            sc["raw_source_refs"],
            records_dir=rdir_str,
            clients_dir=effective_clients,
            clients_root=configured_clients,
            client=validated_client,
            corpus_root=corpus_root,
            max_per_source=max_chars_per_source,
            max_total=max_total_source_chars,
        )

    out_resolved = out_dir.resolve()
    out_resolved.mkdir(parents=True, exist_ok=True)
    results_path = out_resolved / "results.jsonl"
    summary_path = out_resolved / "summary.json"
    report_path = out_resolved / "report.md"

    results: list[dict[str, Any]] = []

    executor = RetrievalToolExecutor(
        concepts_dir=concepts,
        clients_dir=effective_clients,
        records_dir=rdir_str,
        assets_dir=effective_assets,
        client=validated_client,
        max_cards=max_cards,
        max_chars=max_chars,
    )

    budget_exceeded = False
    halted_reason: str | None = None
    for sc in scenarios:
        try:
            spend.check()
            row = run_scenario(
                sc,
                executor=executor,
                raw_sources=preloaded_sources[sc["id"]],
                answer_llm=answer_llm,
                judge_llm=judge_llm,
                suite=suite,
                spend=spend,
                max_tool_calls_per_turn=max_tool_calls_per_turn,
            )
        except BudgetExceeded as exc:
            budget_exceeded = True
            halted_reason = str(exc)
            break
        with results_path.open("a" if results else "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        results.append(row)

    if not results:
        results_path.write_text("", encoding="utf-8")

    summary = summarize_results(
        results,
        suite=suite,
        spend=spend,
        scenarios_requested=len(scenarios),
        answer_model=answer_llm.model,
        judge_model=judge_llm.model,
        client=validated_client,
        budget_exceeded=budget_exceeded,
        halted_reason=halted_reason,
    )
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    report_md = render_markdown_report(results, summary)
    report_path.write_text(report_md, encoding="utf-8")

    return {
        "results": results,
        "summary": summary,
        "paths": {
            "results_jsonl": results_path,
            "summary_json": summary_path,
            "report_md": report_path,
        },
    }


def refuse_if_failed(summary: Mapping[str, Any]) -> None:
    """Exit non-zero after persisting artifacts when model roles are empty or run halted/errored."""
    failures = empty_model_roles(summary)
    for role, count in failures:
        model_name = summary.get(f"{role}_model", "?")
        cause = (summary.get("model_errors") or {}).get(role)
        print(
            f"[eval-deep] FAILED: the {role} model ({model_name!r}) returned nothing on "
            f"{count} of {summary['scenarios_completed']} completed scenario(s). "
            + (
                f"First API error: {cause}"
                if cause
                else "Check ANTHROPIC_API_KEY, model availability, and provider quota."
            ),
            file=sys.stderr,
            flush=True,
        )
    if failures:
        raise SystemExit(1)
    if summary.get("budget_exceeded"):
        print(
            f"[eval-deep] HALTED: {summary.get('halted_reason')}. "
            f"Completed {summary['scenarios_completed']} of {summary['scenarios_requested']} scenarios.",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    if int(summary.get("judge_errors") or 0) > 0:
        print(
            f"[eval-deep] FAILED: {summary['judge_errors']} scenario(s) produced malformed judge JSON.",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach `eval-deep` CLI flags to a parser (shared by `hiveserve eval-deep` and `-m`)."""
    parser.add_argument(
        "scenarios",
        help="Bare scenario set name under EVAL_DIR, or path to a .jsonl scenario pack.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for results.jsonl, summary.json, and report.md.",
    )
    parser.add_argument(
        "--suite-config",
        type=Path,
        default=None,
        help="Optional suite_config.yaml path (auto-discovered beside scenarios.jsonl if omitted).",
    )
    parser.add_argument(
        "--corpus-root",
        type=Path,
        default=None,
        help="Corpus root directory for relative file paths in raw_source_refs.",
    )
    parser.add_argument(
        "--client",
        default=None,
        help="Optional single client scope. Omit to enforce strict CLIENTS_DIR isolation.",
    )
    parser.add_argument(
        "--ids",
        default=None,
        help="Comma-separated scenario IDs to run.",
    )
    parser.add_argument(
        "--max-spend",
        type=float,
        default=DEFAULT_MAX_SPEND_USD,
        help=f"Hard USD spend cap across assistant and judge calls (default {DEFAULT_MAX_SPEND_USD}).",
    )
    parser.add_argument(
        "--max-tool-calls-per-turn",
        type=int,
        default=DEFAULT_MAX_TOOL_CALLS_PER_TURN,
        help=f"Maximum tool calls allowed per user turn (default {DEFAULT_MAX_TOOL_CALLS_PER_TURN}).",
    )
    parser.add_argument(
        "--answer-model",
        default=DEFAULT_ANSWER_MODEL,
        help=f"Assistant model ID (default {DEFAULT_ANSWER_MODEL}).",
    )
    parser.add_argument(
        "--judge-model",
        default=DEFAULT_JUDGE_MODEL,
        help=f"Raw-source judge model ID (default {DEFAULT_JUDGE_MODEL}).",
    )


def run_cli(
    args: argparse.Namespace,
    *,
    settings: Settings | None = None,
    answer_llm: DeepEvalLLM | None = None,
    judge_llm: DeepEvalLLM | None = None,
) -> dict[str, Any]:
    """Execute the `eval-deep` CLI from parsed arguments."""
    s = settings if settings is not None else get_settings()
    try:
        scenarios_path = qa_set_path(args.scenarios, s.eval_dir)
        out_dir = (
            args.out
            if args.out is not None
            else Path(s.okf_data_dir) / "deep-eval" / scenarios_path.stem
        )
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        base_url = (
            os.environ.get("ANTHROPIC_BASE_URL", DEFAULT_ANTHROPIC_BASE).strip()
            or DEFAULT_ANTHROPIC_BASE
        )
        if answer_llm is None:
            answer_llm = AnthropicHTTPClient(api_key, args.answer_model, base_url=base_url)
        if judge_llm is None:
            judge_llm = AnthropicHTTPClient(api_key, args.judge_model, base_url=base_url)

        result = run_deep_eval(
            scenarios_path=scenarios_path,
            out_dir=out_dir,
            concepts_dir=s.concepts_dir,
            records_dir=s.records_dir,
            clients_dir=s.clients_dir,
            assets_dir=s.assets_dir,
            corpus_root=args.corpus_root,
            suite_config_path=args.suite_config,
            client=args.client,
            scenario_ids=args.ids.split(",") if args.ids else None,
            answer_llm=answer_llm,
            judge_llm=judge_llm,
            max_spend=args.max_spend,
            max_tool_calls_per_turn=args.max_tool_calls_per_turn,
            max_cards=s.max_cards,
            max_chars=s.max_chars,
        )
    except DeepEvalConfigError as exc:
        raise SystemExit(str(exc)) from None

    summary = result["summary"]
    paths = result["paths"]
    print(
        f"[eval-deep] {summary['overall_pass']}/{summary['scenarios_completed']} pass, "
        f"hallucinations={summary['total_hallucinations']}, gaps={summary['total_gaps']}, "
        f"spend=${summary['spend_usd']:.4f} -> {paths['report_md']}",
        flush=True,
    )
    refuse_if_failed(summary)
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m hiveserve.deep_eval",
        description="Run multi-turn raw-source evaluation over live hive-serve retrieval tools.",
    )
    add_cli_arguments(parser)
    args = parser.parse_args(argv)
    run_cli(args)


if __name__ == "__main__":
    main()
