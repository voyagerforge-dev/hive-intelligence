"""Published corpus decision record reference index and cross-run reuse resolver.

Compiles one or more published `decisions.jsonl` files (or a corpus directory holding
`ingest-runs/`) into a compact, deterministic, per-kind reference index without raw passage text,
OCR prose, file paths or secrets. Also loads `decisions.jsonl` files directly when no compiled
index exists yet.

Authority order is strict: `person > claude > jev > code`. Within equal authority, the newer
decision wins. Corrections (such as a person `restore`), higher-authority superseding decisions
and explicit cancellations cancel earlier lower-authority answers for the same fingerprint so
errors are never replayed.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hiveingest import fingerprints as fp
from hiveingest.credentials import holds_credentials, named_like_keys
from hiveingest.ladder import (
    _FORBIDDEN_ALONE,
    BLOAT,
    CLAUDE,
    CODE,
    DECIDED,
    DISAGREEMENT_RULES,
    EDGE,
    EXCLUDE,
    HANDLER,
    HEADER_ROW,
    JEV,
    KEEP,
    NEEDS_HANDLER,
    PERSON,
    PICTURE,
    PLACEMENT,
    RESCAN,
    RESTORE,
    RULE_WITHHELD_EDGE,
    RULE_WITHHELD_PICTURE,
    TEXT,
    TITLE_ROW,
    LadderError,
)

INDEX_FORMAT = "hive-ingest-reference-index"
SCHEMA_VERSION = 1

AUTHORITY_RANK: dict[str, int] = {
    CODE: 1,
    JEV: 2,
    CLAUDE: 3,
    PERSON: 4,
}
AUTHORITY_ORDER: tuple[str, ...] = (PERSON, CLAUDE, JEV, CODE)

MATCH_EXACT = "exact"
MATCH_PERCEPTUAL = "perceptual"
MATCH_NEAR = "near"
MATCH_KINDS: tuple[str, ...] = (MATCH_EXACT, MATCH_PERCEPTUAL, MATCH_NEAR)

REFERENCE_KINDS: tuple[str, ...] = (
    HANDLER,
    PICTURE,
    EDGE,
    TEXT,
    BLOAT,
    HEADER_ROW,
    TITLE_ROW,
    PLACEMENT,
)

_SAFE_FINGERPRINT_KEYS = frozenset({
    "exact",
    "excerpt",
    "ref",
    "perceptual",
    "near",
    "token_count",
    "ident_digest",
})
_WITHHELD_RULES = frozenset({RULE_WITHHELD_PICTURE, RULE_WITHHELD_EDGE})
_CREDENTIAL_MARKERS = (
    "holds credentials",
    "holds a credential",
    "file of credentials",
    "not sent to a model",
    "not sent to jev",
    "withheld: they may hold credentials",
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CANCEL_CHOICES: dict[str, frozenset[str]] = {
    HANDLER: frozenset({EXCLUDE, NEEDS_HANDLER, RESCAN}),
    PLACEMENT: frozenset({EXCLUDE}),
}


class ReferenceError(LadderError):
    """A reference index or decision-record path that cannot be loaded or built."""


def authority_rank(actor: str) -> int:
    """Numeric authority rank for `actor`, or 0 if not a recognised authority."""
    return AUTHORITY_RANK.get(actor, 0)


def is_safe_to_reuse(kind: str, actor: str, choice: str) -> bool:
    """Enforce Gap 3 hard safety boundaries (`_FORBIDDEN_ALONE`).

    Never allow a non-person decision (especially Jev) to settle a forbidden-alone answer such as
    `bloat`=`remove` or `text`=`wrong`.
    """
    if actor not in AUTHORITY_RANK or not choice:
        return False
    forbidden = _FORBIDDEN_ALONE.get(kind, frozenset())
    return not (choice in forbidden and actor != PERSON)


@dataclass(frozen=True)
class ReferenceEntry:
    """One safe, text-free reference entry for a single content fingerprint."""

    kind: str
    fingerprints: dict[str, Any]
    choice: str | None
    actor: str
    authority_rank: int
    model: str | None = None
    confidence: float | None = None
    source_job_id: str = ""
    source_decision_id: str = ""
    recorded_at: str = ""
    cancelled: bool = False
    cancellation_reason: str = ""
    superseded: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def sort_key(self) -> tuple[int, str, str, str]:
        return (
            self.authority_rank,
            self.recorded_at,
            self.source_job_id,
            self.source_decision_id,
        )

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "fingerprints": dict(sorted(self.fingerprints.items())),
            "choice": self.choice,
            "actor": self.actor,
            "authority_rank": self.authority_rank,
            "model": self.model,
            "confidence": self.confidence,
            "source_job_id": self.source_job_id,
            "source_decision_id": self.source_decision_id,
            "recorded_at": self.recorded_at,
            "cancelled": self.cancelled,
        }
        if self.cancellation_reason:
            payload["cancellation_reason"] = self.cancellation_reason
        if self.superseded:
            payload["superseded"] = list(self.superseded)
        return payload


@dataclass(frozen=True)
class ReferenceMatch:
    """A resolved reference hit ready to settle a decision."""

    entry: ReferenceEntry
    match_kind: str
    distance: int = 0

    def provenance(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "source_job_id": self.entry.source_job_id,
            "source_decision_id": self.entry.source_decision_id,
            "original_actor": self.entry.actor,
            "match_kind": self.match_kind,
        }
        if self.entry.model is not None:
            info["model"] = self.entry.model
        if self.entry.confidence is not None:
            info["confidence"] = self.entry.confidence
        if self.match_kind != MATCH_EXACT:
            info["distance"] = self.distance
        if self.entry.recorded_at:
            info["recorded_at"] = self.entry.recorded_at
        return info


def _clean_fingerprints(raw: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key in sorted(raw):
        if key not in _SAFE_FINGERPRINT_KEYS:
            continue
        value = raw[key]
        if key == "token_count":
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                cleaned[key] = value
        elif isinstance(value, str) and value:
            cleaned[key] = value
        elif key == "ident_digest" and value == "":
            cleaned[key] = ""
    return cleaned


def _iter_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield from obj.splitlines()
    elif isinstance(obj, Mapping):
        for value in obj.values():
            yield from _iter_strings(value)
    elif isinstance(obj, list | tuple):
        for item in obj:
            yield from _iter_strings(item)


def _has_credential_marker(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in _CREDENTIAL_MARKERS)


def _is_credential_record(record: Mapping[str, Any]) -> bool:
    """Whether a decision record involves credential-like or withheld content."""
    if str(record.get("rule") or "") in _WITHHELD_RULES:
        return True
    for field_name in ("escalation", "why"):
        if _has_credential_marker(str(record.get(field_name) or "")):
            return True
    subjects = record.get("subjects")
    if isinstance(subjects, list) and any(named_like_keys(str(s)) for s in subjects):
        return True
    kind = str(record.get("kind") or "")
    steps = record.get("steps")
    if not isinstance(steps, list):
        steps = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        if step.get("check") == "credential":
            return True
        if _has_credential_marker(str(step.get("why") or "")):
            return True
    if kind in (HEADER_ROW, TITLE_ROW) and (
        not steps or not isinstance(steps[0], Mapping) or "state" not in steps[0]
    ):
        return True
    if kind == PLACEMENT:
        placement = record.get("placement")
        if not isinstance(placement, Mapping) or placement.get("element") is None:
            return True
    lines: list[str] = []
    if isinstance(record.get("question"), Mapping):
        lines.extend(_iter_strings(record["question"]))
    for step in steps:
        if isinstance(step, Mapping):
            if "state" in step:
                lines.extend(_iter_strings(step["state"]))
            if "question" in step:
                lines.extend(_iter_strings(step["question"]))
    if isinstance(record.get("placement"), Mapping):
        elem = record["placement"].get("element")
        if elem is not None:
            lines.extend(_iter_strings(elem))
    if isinstance(record.get("about"), str) and record["about"]:
        lines.extend(record["about"].splitlines())
    return bool(lines) and holds_credentials(lines)


def _effective_actor(record: Mapping[str, Any]) -> str | None:
    actor = record.get("actor")
    if not isinstance(actor, str):
        return None
    rule = str(record.get("rule") or "")
    choice = record.get("choice")
    steps = record.get("steps")
    if actor == CODE and rule in DISAGREEMENT_RULES and isinstance(steps, list):
        claude_answer = next(
            (s.get("answer") for s in reversed(steps)
             if isinstance(s, Mapping) and s.get("actor") == CLAUDE and "answer" in s),
            None,
        )
        if claude_answer is not None and claude_answer == choice:
            return CLAUDE
    return actor if actor in AUTHORITY_RANK else None


def _jev_details(record: Mapping[str, Any], choice: str | None) -> tuple[str | None, float | None]:
    reused = record.get("reused")
    if isinstance(reused, Mapping) and reused.get("original_actor") == JEV:
        model = reused.get("model")
        conf = reused.get("confidence")
        return (
            str(model) if isinstance(model, str) and model else None,
            round(float(conf), 4) if isinstance(conf, int | float) else None,
        )
    steps = record.get("steps")
    if not isinstance(steps, list):
        return None, None
    jev_step = next(
        (s for s in reversed(steps)
         if isinstance(s, Mapping) and s.get("actor") == JEV and "answer" in s),
        None,
    )
    if jev_step is None:
        return None, None
    model_raw = jev_step.get("model")
    model = str(model_raw) if isinstance(model_raw, str) and model_raw else None
    conf_raw = jev_step.get("confidence")
    confidence: float | None = None
    if isinstance(conf_raw, int | float) and not isinstance(conf_raw, bool):
        confidence = round(float(conf_raw), 4)
    else:
        probs = jev_step.get("probabilities")
        if isinstance(probs, Mapping) and choice in probs:
            prob = probs[choice]
            if isinstance(prob, int | float) and not isinstance(prob, bool):
                confidence = round(float(prob), 4)
    return model, confidence


def _recorded_at(record: Mapping[str, Any]) -> str:
    steps = record.get("steps")
    if isinstance(steps, list):
        for step in reversed(steps):
            if isinstance(step, Mapping) and isinstance(step.get("at"), str) and step["at"]:
                return str(step["at"])
    raw = record.get("recorded_at")
    return str(raw) if isinstance(raw, str) else ""


def _read_sibling_ledger(decisions_path: Path) -> dict[str, tuple[str, str]]:
    """Optional `{path: (sha256, format)}` from sibling `ledger.jsonl`, if present."""
    ledger_path = decisions_path.parent / "ledger.jsonl"
    if not ledger_path.is_file():
        return {}
    by_path: dict[str, tuple[str, str]] = {}
    try:
        with ledger_path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if (isinstance(entry, Mapping)
                        and isinstance(entry.get("path"), str)
                        and isinstance(entry.get("sha256"), str)
                        and isinstance(entry.get("format"), str)):
                    by_path[entry["path"]] = (entry["sha256"], entry["format"])
    except (OSError, ValueError):
        return {}
    return by_path


def _picture_dhash_from_disk(decisions_path: Path, record: Mapping[str, Any], sha256: str) -> str | None:
    """Compute perceptual dHash for a legacy picture decision if its local image file exists."""
    candidates: list[Path] = []
    pictures_dir = decisions_path.parent / "diagrams" / "pictures"
    if pictures_dir.is_dir():
        candidates.extend(sorted(pictures_dir.glob(f"{sha256}.*")))
    view = record.get("view")
    if isinstance(view, str) and view:
        view_path = Path(view)
        if view_path.is_file():
            candidates.append(view_path)
    for path in candidates:
        try:
            dhash = fp.picture_dhash(path.read_bytes())
        except OSError:
            continue
        if dhash:
            return dhash
    return None


def _extract_fingerprints(
    record: Mapping[str, Any],
    decisions_path: Path,
    ledger_map: Mapping[str, tuple[str, str]],
) -> dict[str, Any]:
    """Derive durable content fingerprints for a decision record (old or new schema)."""
    existing = record.get("fingerprints")
    result = _clean_fingerprints(existing) if isinstance(existing, Mapping) else {}
    kind = str(record.get("kind") or "")
    options_raw = record.get("options")
    options = list(options_raw.keys()) if isinstance(options_raw, Mapping) else []
    raw_steps = record.get("steps")
    steps: list[Any] = raw_steps if isinstance(raw_steps, list) else []
    state = next(
        (s["state"] for s in reversed(steps)
         if isinstance(s, Mapping) and isinstance(s.get("state"), Mapping)),
        None,
    )

    if kind == PICTURE:
        ref = str(record.get("ref") or "")
        if "exact" not in result and _HEX64.fullmatch(ref):
            result["exact"] = ref
        if "exact" in result and "perceptual" not in result:
            dhash = _picture_dhash_from_disk(decisions_path, record, str(result["exact"]))
            if dhash:
                result["perceptual"] = dhash
        return _clean_fingerprints(result)

    if kind == BLOAT:
        question = record.get("question")
        passage = ""
        if isinstance(question, Mapping) and isinstance(question.get("passage"), str):
            passage = question["passage"]
        elif isinstance(state, Mapping) and isinstance(state.get("passage"), str):
            passage = state["passage"]
        ref = str(record.get("ref") or "")
        if passage:
            computed = fp.bloat_fingerprints(passage, ref=ref)
            merged = {**computed, **result}
            return _clean_fingerprints(merged)
        if "exact" not in result and ref:
            result["exact"] = ref
            result["ref"] = ref
        return _clean_fingerprints(result)

    if kind == HANDLER:
        file_sha256: str | None = None
        fmt = ""
        subjects = record.get("subjects")
        if isinstance(subjects, list) and subjects:
            info = ledger_map.get(str(subjects[0]))
            if info:
                file_sha256, fmt = info
        if not fmt and isinstance(state, Mapping) and isinstance(state.get("format"), str):
            fmt = str(state["format"])
        computed = fp.handler_fingerprints(options, file_sha256=file_sha256, fmt=fmt, state=state)
        merged = {**computed, **result}
        return _clean_fingerprints(merged)

    if kind in (HEADER_ROW, TITLE_ROW):
        if "exact" not in result and isinstance(state, Mapping):
            computed = fp.sheet_fingerprints(kind, options, state)
            result = {**computed, **result}
        return _clean_fingerprints(result)

    if kind == PLACEMENT:
        if "exact" not in result:
            placement = record.get("placement")
            if isinstance(placement, Mapping):
                scope = str(placement.get("scope") or "")
                elem = placement.get("element")
                if scope and isinstance(elem, Mapping):
                    computed = fp.placement_fingerprints(scope, options, elem)
                    result = {**computed, **result}
        return _clean_fingerprints(result)

    if kind in (EDGE, TEXT):
        if "exact" not in result:
            q_step = next(
                (s for s in reversed(steps)
                 if isinstance(s, Mapping) and isinstance(s.get("question"), Mapping)),
                None,
            )
            instructions = ""
            if q_step is not None:
                raw_inst = q_step["question"].get("instructions")
                if isinstance(raw_inst, str):
                    instructions = raw_inst
            if instructions:
                computed = fp.diagram_claim_fingerprints(kind, instructions, state)
                result = {**computed, **result}
        return _clean_fingerprints(result)

    return _clean_fingerprints(result)


def _source_job_id(decisions_path: Path) -> str:
    job_file = decisions_path.parent / "job.json"
    if job_file.is_file():
        try:
            data = json.loads(job_file.read_text(encoding="utf-8"))
            if isinstance(data, Mapping) and isinstance(data.get("job"), str) and data["job"]:
                return str(data["job"])
        except (OSError, ValueError):
            pass
    parent = decisions_path.parent.name
    return parent if parent else decisions_path.stem


def _read_decisions_file(
    decisions_path: Path,
) -> tuple[list[ReferenceEntry], int, int]:
    """Read one `decisions.jsonl` file into `(entries, skipped_credentials, skipped_unsafe)`."""
    latest: dict[str, dict[str, Any]] = {}
    try:
        with decisions_path.open(encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                if not raw_line.strip():
                    continue
                record = json.loads(raw_line)
                if not isinstance(record, dict) or "id" not in record:
                    raise ReferenceError(
                        f"{decisions_path}:{line_no}: expected decision JSON object with 'id'")
                latest[str(record["id"])] = record
    except (OSError, ValueError) as error:
        raise ReferenceError(f"cannot read {decisions_path}: {error}") from error

    job_id = _source_job_id(decisions_path)
    ledger_map = _read_sibling_ledger(decisions_path)
    entries: list[ReferenceEntry] = []
    skipped_credentials = 0
    skipped_unsafe = 0

    # Map bloat element ids to their bloat record fingerprints so a person `restore` correction
    # supersedes the earlier bloat verdict on the same fingerprint.
    bloat_by_element: dict[str, tuple[str, dict[str, Any]]] = {}
    bloat_fps: dict[str, dict[str, Any]] = {}

    for decision_id, record in latest.items():
        kind = str(record.get("kind") or "")
        if kind != BLOAT:
            continue
        if _is_credential_record(record):
            continue
        fps = _extract_fingerprints(record, decisions_path, ledger_map)
        if "exact" not in fps:
            continue
        bloat_fps[decision_id] = fps
        elements = record.get("elements")
        if isinstance(elements, list):
            for elem in elements:
                bloat_by_element[str(elem)] = (decision_id, fps)

    for decision_id, record in latest.items():
        kind = str(record.get("kind") or "")
        if kind == RESTORE:
            if record.get("status") != DECIDED or record.get("actor") != PERSON:
                continue
            elements = record.get("elements")
            if not isinstance(elements, list):
                continue
            seen_exact: set[str] = set()
            recorded_at = _recorded_at(record)
            for elem in elements:
                found = bloat_by_element.get(str(elem))
                if found is None:
                    continue
                _, fps = found
                exact = str(fps["exact"])
                if exact in seen_exact:
                    continue
                seen_exact.add(exact)
                entries.append(ReferenceEntry(
                    kind=BLOAT,
                    fingerprints=dict(fps),
                    choice=KEEP,
                    actor=PERSON,
                    authority_rank=AUTHORITY_RANK[PERSON],
                    source_job_id=job_id,
                    source_decision_id=decision_id,
                    recorded_at=recorded_at,
                    cancelled=False,
                ))
            continue

        if kind not in REFERENCE_KINDS:
            continue
        explicit_cancel = (
            record.get("cancelled") is True
            or str(record.get("status") or "") == "cancelled"
        )
        if not explicit_cancel and record.get("status") != DECIDED:
            continue
        if _is_credential_record(record):
            skipped_credentials += 1
            continue
        actor = _effective_actor(record)
        if actor is None:
            continue
        fps = (
            bloat_fps[decision_id]
            if kind == BLOAT and decision_id in bloat_fps
            else _extract_fingerprints(record, decisions_path, ledger_map)
        )
        if "exact" not in fps:
            continue
        choice_raw = record.get("choice")
        choice = str(choice_raw) if isinstance(choice_raw, str) and choice_raw else None
        recorded_at = _recorded_at(record)
        model, confidence = _jev_details(record, choice) if actor == JEV else (None, None)

        if explicit_cancel or (choice is not None and choice in _CANCEL_CHOICES.get(kind, frozenset())):
            entries.append(ReferenceEntry(
                kind=kind,
                fingerprints=dict(fps),
                choice=None,
                actor=actor,
                authority_rank=AUTHORITY_RANK[actor],
                model=model,
                confidence=confidence,
                source_job_id=job_id,
                source_decision_id=decision_id,
                recorded_at=recorded_at,
                cancelled=True,
                cancellation_reason="cancelled",
            ))
            continue

        if choice is None:
            continue
        if not is_safe_to_reuse(kind, actor, choice):
            skipped_unsafe += 1
            continue
        entries.append(ReferenceEntry(
            kind=kind,
            fingerprints=dict(fps),
            choice=choice,
            actor=actor,
            authority_rank=AUTHORITY_RANK[actor],
            model=model,
            confidence=confidence,
            source_job_id=job_id,
            source_decision_id=decision_id,
            recorded_at=recorded_at,
            cancelled=False,
        ))

    return entries, skipped_credentials, skipped_unsafe


def _parse_compiled_entry(raw: Mapping[str, Any], source: Path) -> ReferenceEntry:
    kind = str(raw.get("kind") or "")
    if kind not in REFERENCE_KINDS:
        raise ReferenceError(f"{source}: unknown decision kind {kind!r}")
    actor = str(raw.get("actor") or "")
    if actor not in AUTHORITY_RANK:
        raise ReferenceError(f"{source}: unknown actor {actor!r}")
    fps_raw = raw.get("fingerprints")
    if not isinstance(fps_raw, Mapping):
        raise ReferenceError(f"{source}: entry is missing fingerprints")
    fps = _clean_fingerprints(fps_raw)
    if "exact" not in fps:
        raise ReferenceError(f"{source}: entry is missing fingerprints.exact")
    cancelled = bool(raw.get("cancelled", False))
    choice_raw = raw.get("choice")
    choice = str(choice_raw) if isinstance(choice_raw, str) and choice_raw else None
    model_raw = raw.get("model")
    model = str(model_raw) if isinstance(model_raw, str) and model_raw else None
    conf_raw = raw.get("confidence")
    confidence = (
        round(float(conf_raw), 4)
        if isinstance(conf_raw, int | float) and not isinstance(conf_raw, bool)
        else None
    )
    superseded_raw = raw.get("superseded") or []
    superseded: list[dict[str, Any]] = []
    if isinstance(superseded_raw, list):
        for item in superseded_raw:
            if isinstance(item, Mapping):
                superseded.append({
                    "source_job_id": str(item.get("source_job_id") or ""),
                    "source_decision_id": str(item.get("source_decision_id") or ""),
                    "actor": str(item.get("actor") or ""),
                    "choice": item.get("choice") if isinstance(item.get("choice"), str) else None,
                })
    return ReferenceEntry(
        kind=kind,
        fingerprints=fps,
        choice=None if cancelled else choice,
        actor=actor,
        authority_rank=AUTHORITY_RANK[actor],
        model=model,
        confidence=confidence,
        source_job_id=str(raw.get("source_job_id") or ""),
        source_decision_id=str(raw.get("source_decision_id") or ""),
        recorded_at=str(raw.get("recorded_at") or ""),
        cancelled=cancelled,
        cancellation_reason=str(raw.get("cancellation_reason") or ("cancelled" if cancelled else "")),
        superseded=tuple(superseded),
    )


def _is_compiled_index(path: Path) -> dict[str, Any] | None:
    """Return parsed JSON object if `path` is a compiled reference index, else None."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReferenceError(f"cannot read reference file {path}: {error}") from error
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, dict) and parsed.get("format") == INDEX_FORMAT:
        return parsed
    return None


def _read_compiled_index(path: Path, data: Mapping[str, Any]) -> tuple[list[ReferenceEntry], int]:
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ReferenceError(
            f"{path}: unsupported reference index schema_version {data.get('schema_version')!r}")
    kinds_map = data.get("kinds")
    if not isinstance(kinds_map, Mapping):
        raise ReferenceError(f"{path}: reference index is missing 'kinds'")
    entries: list[ReferenceEntry] = []
    skipped_unsafe = 0
    for kind, items in kinds_map.items():
        if kind not in REFERENCE_KINDS:
            raise ReferenceError(f"{path}: unknown decision kind {kind!r}")
        if not isinstance(items, list):
            raise ReferenceError(f"{path}: entries for {kind!r} must be a list")
        for raw in items:
            if not isinstance(raw, Mapping):
                raise ReferenceError(f"{path}: invalid entry in {kind!r}")
            entry = _parse_compiled_entry(raw, path)
            if not entry.cancelled and (
                entry.choice is None or not is_safe_to_reuse(entry.kind, entry.actor, entry.choice)
            ):
                skipped_unsafe += 1
                continue
            entries.append(entry)
    return entries, skipped_unsafe


def _discover_sources(path: Path) -> list[Path]:
    """Expand one input path (file, job dir, or corpus dir) into concrete source files."""
    if not str(path).strip():
        raise ReferenceError("reference path is empty: name a reference index, decisions.jsonl or corpus directory")
    resolved = path.expanduser()
    if not resolved.exists():
        raise ReferenceError(f"reference path does not exist: {path}")
    if resolved.is_file():
        return [resolved]
    if not resolved.is_dir():
        raise ReferenceError(f"reference path is neither a file nor a directory: {path}")
    direct = resolved / "decisions.jsonl"
    if direct.is_file():
        return [direct]
    ingest_runs = resolved / "ingest-runs"
    search_root = ingest_runs if ingest_runs.is_dir() else resolved
    found = sorted(search_root.rglob("decisions.jsonl"))
    if found:
        return found
    for candidate in (resolved / "reference-index.json", ingest_runs / "reference-index.json"):
        if candidate.is_file():
            return [candidate]
    raise ReferenceError(
        f"no decisions.jsonl or compiled reference index found under {path}")


def _resolve_entries(entries: Sequence[ReferenceEntry]) -> list[ReferenceEntry]:
    """Deduplicate and resolve authority/supersession per `(kind, exact)` fingerprint."""
    grouped: dict[tuple[str, str], list[ReferenceEntry]] = defaultdict(list)
    for entry in entries:
        grouped[(entry.kind, str(entry.fingerprints["exact"]))].append(entry)

    resolved: list[ReferenceEntry] = []
    for (_, _), group in sorted(grouped.items()):
        ordered = sorted(group, key=lambda e: e.sort_key())
        winner = ordered[-1]
        # Preserve auxiliary fingerprints (e.g. perceptual dHash, MinHash, ref, excerpt) from any
        # earlier entry for the same exact fingerprint when the winner lacks them.
        merged_fps = dict(winner.fingerprints)
        for earlier in ordered[:-1]:
            for key, value in earlier.fingerprints.items():
                if key not in merged_fps:
                    merged_fps[key] = value
        # Track superseded distinct entries deterministically.
        superseded: list[dict[str, Any]] = list(winner.superseded)
        seen_sup = {
            (s["source_job_id"], s["source_decision_id"], s["actor"], s["choice"])
            for s in superseded
        }
        winner_id = (winner.source_job_id, winner.source_decision_id, winner.actor, winner.choice)
        for earlier in ordered[:-1]:
            rec_id = (
                earlier.source_job_id, earlier.source_decision_id, earlier.actor, earlier.choice
            )
            if rec_id == winner_id or rec_id in seen_sup:
                continue
            seen_sup.add(rec_id)
            superseded.append({
                "source_job_id": earlier.source_job_id,
                "source_decision_id": earlier.source_decision_id,
                "actor": earlier.actor,
                "choice": earlier.choice,
            })
        superseded.sort(
            key=lambda s: (s["source_job_id"], s["source_decision_id"], s["actor"], str(s["choice"] or ""))
        )
        resolved.append(ReferenceEntry(
            kind=winner.kind,
            fingerprints=_clean_fingerprints(merged_fps),
            choice=winner.choice,
            actor=winner.actor,
            authority_rank=winner.authority_rank,
            model=winner.model,
            confidence=winner.confidence,
            source_job_id=winner.source_job_id,
            source_decision_id=winner.source_decision_id,
            recorded_at=winner.recorded_at,
            cancelled=winner.cancelled,
            cancellation_reason=winner.cancellation_reason,
            superseded=tuple(superseded),
        ))
    resolved.sort(
        key=lambda e: (e.kind, str(e.fingerprints["exact"]), e.source_job_id, e.source_decision_id)
    )
    return resolved


class ReferenceIndex:
    """In-memory per-kind reference index for fast exact, perceptual and near-match lookup."""

    def __init__(self, entries: Sequence[ReferenceEntry]):
        self.entries: tuple[ReferenceEntry, ...] = tuple(_resolve_entries(entries))
        self._by_kind: dict[str, list[ReferenceEntry]] = defaultdict(list)
        self._exact: dict[tuple[str, str], list[ReferenceEntry]] = defaultdict(list)
        for entry in self.entries:
            self._by_kind[entry.kind].append(entry)
            for key_name in ("exact", "excerpt", "ref"):
                val = entry.fingerprints.get(key_name)
                if isinstance(val, str) and val:
                    self._exact[(entry.kind, val)].append(entry)

    def counts(self) -> dict[str, Any]:
        by_kind = Counter(entry.kind for entry in self.entries)
        cancelled = sum(1 for entry in self.entries if entry.cancelled)
        return {
            "entries": len(self.entries),
            "active": len(self.entries) - cancelled,
            "cancelled": cancelled,
            "by_kind": {kind: by_kind[kind] for kind in sorted(by_kind)},
        }

    def as_dict(self) -> dict[str, Any]:
        kinds: dict[str, list[dict[str, Any]]] = {}
        for kind in sorted(self._by_kind):
            kinds[kind] = [entry.as_dict() for entry in self._by_kind[kind]]
        return {
            "schema_version": SCHEMA_VERSION,
            "format": INDEX_FORMAT,
            "authority_order": list(AUTHORITY_ORDER),
            "counts": self.counts(),
            "kinds": kinds,
        }

    def save(self, out_path: str | Path) -> Path:
        target = Path(out_path).expanduser()
        if not str(out_path).strip():
            raise ReferenceError("--out path is empty")
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}.writing")
        text = json.dumps(self.as_dict(), ensure_ascii=False, indent=2) + "\n"
        staging.write_text(text, encoding="utf-8")
        staging.replace(target)
        return target

    def _exact_candidates(
        self, kind: str, query_fingerprints: Mapping[str, Any]
    ) -> list[ReferenceEntry]:
        seen: dict[tuple[str, str, str], ReferenceEntry] = {}
        for key_name in ("exact", "excerpt", "ref"):
            value = query_fingerprints.get(key_name)
            if not (isinstance(value, str) and value):
                continue
            for entry in self._exact.get((kind, value), ()):
                ident = (str(entry.fingerprints["exact"]), entry.source_job_id, entry.source_decision_id)
                seen[ident] = entry
        return list(seen.values())

    def exact_winner(
        self, kind: str, query_fingerprints: Mapping[str, Any]
    ) -> ReferenceEntry | None:
        """Highest-authority, newest entry matching an exact fingerprint (including cancelled)."""
        candidates = self._exact_candidates(kind, query_fingerprints)
        if not candidates:
            return None
        return max(candidates, key=lambda e: e.sort_key())

    def _fuzzy_lookup(
        self,
        kind: str,
        scored: list[tuple[int, ReferenceEntry]],
        match_kind: str,
        allowed_choices: Collection[str] | None,
        min_authority_rank: int,
    ) -> ReferenceMatch | None:
        if not scored:
            return None
        min_dist = min(dist for dist, _ in scored)
        closest = [entry for dist, entry in scored if dist == min_dist]
        max_rank = max(entry.authority_rank for entry in closest)
        top = [entry for entry in closest if entry.authority_rank == max_rank]
        if any(entry.cancelled for entry in top):
            return None
        choices = {entry.choice for entry in top if entry.choice is not None}
        if len(choices) != 1:
            # Ambiguous near/perceptual conflict at the same distance and authority: abstain.
            return None
        winner = max(top, key=lambda e: e.sort_key())
        if winner.choice is None or winner.authority_rank < min_authority_rank:
            return None
        if not is_safe_to_reuse(kind, winner.actor, winner.choice):
            return None
        if allowed_choices is not None and winner.choice not in allowed_choices:
            return None
        return ReferenceMatch(entry=winner, match_kind=match_kind, distance=min_dist)

    def lookup(
        self,
        kind: str,
        query_fingerprints: Mapping[str, Any],
        *,
        allowed_choices: Collection[str] | None = None,
        min_authority_rank: int = 1,
    ) -> ReferenceMatch | None:
        """Look up the authoritative reusable decision for `(kind, query_fingerprints)`.

        Exact matches always take priority over perceptual or near matches. Cancelled entries
        suppress replay. Safety boundaries (`_FORBIDDEN_ALONE`) are enforced unconditionally.
        """
        if kind not in REFERENCE_KINDS or not query_fingerprints:
            return None

        # 1. Exact match (always takes priority).
        winner = self.exact_winner(kind, query_fingerprints)
        if winner is not None:
            if winner.cancelled or winner.choice is None:
                return None
            if winner.authority_rank < min_authority_rank:
                return None
            if not is_safe_to_reuse(kind, winner.actor, winner.choice):
                return None
            if allowed_choices is not None and winner.choice not in allowed_choices:
                return None
            return ReferenceMatch(entry=winner, match_kind=MATCH_EXACT, distance=0)

        # 2. Perceptual match for pictures (conservative 64-bit dHash).
        if kind == PICTURE:
            q_dhash = query_fingerprints.get("perceptual")
            if isinstance(q_dhash, str) and q_dhash:
                scored: list[tuple[int, ReferenceEntry]] = []
                for entry in self._by_kind.get(PICTURE, ()):
                    c_dhash = entry.fingerprints.get("perceptual")
                    if not (isinstance(c_dhash, str) and c_dhash):
                        continue
                    try:
                        dist = fp.hamming_distance(q_dhash, c_dhash)
                    except ValueError:
                        continue
                    if dist <= fp.PICTURE_DHASH_MAX_DISTANCE:
                        scored.append((dist, entry))
                return self._fuzzy_lookup(
                    PICTURE, scored, MATCH_PERCEPTUAL, allowed_choices, min_authority_rank
                )

        # 3. Conservative near-match for boilerplate (64-band MinHash over 2-word shingles).
        if kind == BLOAT and isinstance(query_fingerprints.get("near"), str):
            scored = []
            for entry in self._by_kind.get(BLOAT, ()):
                dist_opt = fp.bloat_near_distance(query_fingerprints, entry.fingerprints)
                if dist_opt is not None:
                    scored.append((dist_opt, entry))
            return self._fuzzy_lookup(
                BLOAT, scored, MATCH_NEAR, allowed_choices, min_authority_rank
            )

        return None


def _load_sources(
    sources: Sequence[str | Path],
) -> tuple[ReferenceIndex, int, int, int]:
    """Load and compile one or more reference sources into `(index, source_files, skipped_cred, skipped_unsafe)`."""
    if not sources:
        raise ReferenceError("name at least one decisions.jsonl, reference index or corpus directory")
    files: list[Path] = []
    seen_files: set[Path] = set()
    for raw in sources:
        if not str(raw).strip():
            raise ReferenceError("reference path is empty: name a reference index, decisions.jsonl or corpus directory")
        for found in _discover_sources(Path(raw)):
            resolved = found.resolve()
            if resolved not in seen_files:
                seen_files.add(resolved)
                files.append(resolved)

    all_entries: list[ReferenceEntry] = []
    skipped_credentials = 0
    skipped_unsafe = 0
    for file_path in files:
        compiled = _is_compiled_index(file_path)
        if compiled is not None:
            entries, unsafe = _read_compiled_index(file_path, compiled)
            all_entries.extend(entries)
            skipped_unsafe += unsafe
        else:
            entries, creds, unsafe = _read_decisions_file(file_path)
            all_entries.extend(entries)
            skipped_credentials += creds
            skipped_unsafe += unsafe
    return ReferenceIndex(all_entries), len(files), skipped_credentials, skipped_unsafe


def load_reference(source: str | Path | ReferenceIndex | None) -> ReferenceIndex | None:
    """Load a `ReferenceIndex` from a compiled index file, `decisions.jsonl`, or corpus dir."""
    if source is None:
        return None
    if isinstance(source, ReferenceIndex):
        return source
    index, _, _, _ = _load_sources([source])
    return index


def build_reference(sources: Sequence[str | Path], out_path: str | Path) -> dict[str, Any]:
    """Compile one or more published `decisions.jsonl` files, corpus dirs or existing indices
    into a compact, deterministic, per-kind reference index file."""
    index, file_count, skipped_credentials, skipped_unsafe = _load_sources(sources)
    saved = index.save(out_path)
    return {
        "out": str(saved),
        "sources": file_count,
        "counts": index.counts(),
        "skipped_credentials": skipped_credentials,
        "skipped_unsafe": skipped_unsafe,
    }
