"""Replay saved person/Claude decisions against a candidate Jev model to measure calibration.

Reads a published `decisions.jsonl`, selects decisions settled by a person or by Claude that carry
their original Jev question and state, re-asks a specified exact Jev model id, caches answers
without storing passage text, and writes per-kind agreement/precision tables plus a proposed
calibration entry (floors and `alone` allowlist) to a local JSON file.

Nothing here prints passage text to stdout or writes passage text into cache or output files.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hivegen.systemone import (
    SystemOne,
    SystemOnePermanent,
    SystemOneTransient,
    json_bytes,
    parse_choice,
    parse_noul,
    parse_response,
)

from hiveingest.bloat import judge as bloat_judge
from hiveingest.credentials import holds_credentials, named_like_keys
from hiveingest.ladder import (
    BLOAT,
    CLAUDE,
    CONTENT_CHOICE,
    DECIDED,
    DECORATION_CHOICE,
    DUPLICATE,
    EDGE,
    HANDLER,
    HEADER_ROW,
    HOLDS,
    JEV,
    JEV_KINDS,
    KEEP,
    NEW_CONCEPT,
    NONE,
    PERSON,
    PICTURE,
    PLACEMENT,
    REMOVE,
    TEXT,
    TITLE_ROW,
    LadderError,
    LadderStopped,
    is_floating_alias,
)

PRICE_PER_MILLION_INPUT_TOKENS = 0.042
CANDIDATE_FLOORS = (0.70, 0.75, 0.80, 0.85, 0.90, 0.93, 0.95, 0.97, 0.99)
DEFAULT_MIN_ITEMS = 20
DEFAULT_MAX_SPEND = 15.0
ABSTAIN_OPTION = "silent"
_BLOAT_BATCH_BYTES = 24_000
_CHOICE_BATCH_SIZE = 20
_ESTIMATED_BYTES_PER_TOKEN = 3.5

_PROPOSED_ALONE: dict[str, tuple[str, ...] | None] = {
    HANDLER: ("document", "mapping", "table", "diagram", "api", "xml-schema", "dbobject", NONE),
    HEADER_ROW: ("mapping", "columns", "none"),
    TITLE_ROW: ("title", "field"),
    BLOAT: (KEEP,),
    PICTURE: (DECORATION_CHOICE, CONTENT_CHOICE),
    EDGE: (HOLDS,),
    TEXT: (HOLDS,),
    PLACEMENT: None,
}


class ReplayError(LadderError):
    """A replay calibration request that cannot run."""


@dataclass(frozen=True)
class ReplayItem:
    decision_id: str
    kind: str
    gold_choice: str
    gold_actor: str
    question_type: str
    send_state: dict[str, Any]
    question: dict[str, Any]
    abstain: str | None
    cache_key: str


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _cache_key(model: str, decision_id: str, send_state: dict[str, Any],
               question: dict[str, Any]) -> str:
    payload = _compact([model, decision_id, send_state, question]).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _iter_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield from obj.splitlines()
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _iter_strings(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_strings(item)


def _has_credentials(subjects: Sequence[str], send_state: dict[str, Any],
                     question: dict[str, Any]) -> bool:
    if any(named_like_keys(str(subject)) for subject in subjects):
        return True
    lines = [*_iter_strings(send_state), *_iter_strings(question)]
    return holds_credentials(lines)


def _validate_model(model: str) -> str:
    if not isinstance(model, str) or not model.strip() or model != model.strip():
        raise ReplayError(f"invalid Jev model id {model!r}: specify an exact model version")
    if is_floating_alias(model):
        raise ReplayError(
            f"Jev model {model!r} is a floating alias; replay-calibrate requires an exact "
            "versioned model id")
    return model


def _validate_kinds(kinds: Sequence[str] | None) -> tuple[str, ...]:
    if not kinds:
        return JEV_KINDS
    unknown = [k for k in kinds if k not in JEV_KINDS]
    if unknown:
        raise ReplayError(
            f"unsupported decision kind(s): {', '.join(unknown)}. "
            f"Supported: {', '.join(JEV_KINDS)}")
    return tuple(dict.fromkeys(kinds))


def _stable_rank(decision_id: str) -> str:
    return hashlib.sha256(decision_id.encode("utf-8")).hexdigest()


def load_replay_items(
    decisions_path: Path,
    model: str,
    *,
    kinds: Sequence[str] | None = None,
    max_items: int | None = None,
    max_items_per_kind: int | None = None,
) -> tuple[list[ReplayItem], dict[str, int]]:
    """Select replayable person/Claude decisions from `decisions.jsonl`."""
    _validate_model(model)
    selected_kinds = _validate_kinds(kinds)
    if max_items is not None and max_items < 1:
        raise ReplayError(f"--max-items must be 1 or more, got {max_items}")
    if max_items_per_kind is not None and max_items_per_kind < 1:
        raise ReplayError(f"--max-items-per-kind must be 1 or more, got {max_items_per_kind}")
    if not decisions_path.is_file():
        raise ReplayError(f"decisions file does not exist: {decisions_path}")

    latest: dict[str, dict[str, Any]] = {}
    try:
        with decisions_path.open(encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                if not raw_line.strip():
                    continue
                record = json.loads(raw_line)
                if not isinstance(record, dict) or "id" not in record:
                    raise ReplayError(f"{decisions_path}:{line_no}: expected decision JSON object")
                latest[str(record["id"])] = record
    except (OSError, ValueError) as error:
        raise ReplayError(f"cannot read {decisions_path}: {error}") from error

    by_kind: dict[str, list[ReplayItem]] = defaultdict(list)
    skipped_credentials: dict[str, int] = defaultdict(int)
    for decision_id, record in latest.items():
        kind = str(record.get("kind", ""))
        if kind not in selected_kinds:
            continue
        if record.get("status") != DECIDED or record.get("actor") not in (CLAUDE, PERSON):
            continue
        choice = record.get("choice")
        if not isinstance(choice, str) or not choice:
            continue
        steps = record.get("steps")
        if not isinstance(steps, list):
            continue
        jev_step = next(
            (s for s in reversed(steps)
             if isinstance(s, dict) and s.get("actor") == JEV
             and isinstance(s.get("question"), dict) and isinstance(s.get("state"), dict)),
            None,
        )
        if jev_step is None:
            continue
        question = dict(jev_step["question"])
        qtype = str(question.get("type", ""))
        if qtype == "noul":
            send_state: dict[str, Any] = dict(bloat_judge.CONTEXT)
            abstain = None
        elif qtype == "choice":
            send_state = dict(jev_step["state"])
            criteria = question.get("criteria")
            if not isinstance(criteria, dict) or not criteria:
                continue
            abstain = ABSTAIN_OPTION if ABSTAIN_OPTION in criteria else None
        else:
            continue
        subjects = [str(s) for s in record.get("subjects", [])]
        if _has_credentials(subjects, send_state, question):
            skipped_credentials[kind] += 1
            continue
        key = _cache_key(model, decision_id, send_state, question)
        by_kind[kind].append(ReplayItem(
            decision_id=decision_id,
            kind=kind,
            gold_choice=choice,
            gold_actor=str(record["actor"]),
            question_type=qtype,
            send_state=send_state,
            question=question,
            abstain=abstain,
            cache_key=key,
        ))

    # Deterministic ordering: all person-settled decisions first, then a uniform hash order of
    # Claude-settled decisions so caps keep every hard person boundary and sample Claude evenly.
    ordered_by_kind: dict[str, list[ReplayItem]] = {}
    for kind in selected_kinds:
        items = by_kind.get(kind, [])
        items.sort(key=lambda item: (
            0 if item.gold_actor == PERSON else 1,
            item.decision_id if item.gold_actor == PERSON else _stable_rank(item.decision_id),
        ))
        if max_items_per_kind is not None:
            items = items[:max_items_per_kind]
        if items:
            ordered_by_kind[kind] = items

    if max_items is None:
        selected = [item for kind in selected_kinds for item in ordered_by_kind.get(kind, [])]
    else:
        # Round-robin across kinds so low-volume kinds are never starved by high-volume ones.
        selected = []
        indices = {kind: 0 for kind in ordered_by_kind}
        while len(selected) < max_items:
            progressed = False
            for kind in selected_kinds:
                kind_items = ordered_by_kind.get(kind)
                if not kind_items or indices[kind] >= len(kind_items):
                    continue
                selected.append(kind_items[indices[kind]])
                indices[kind] += 1
                progressed = True
                if len(selected) >= max_items:
                    break
            if not progressed:
                break

    return selected, dict(sorted(skipped_credentials.items()))


def _load_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    cached: dict[str, dict[str, Any]] = {}
    if not cache_path.is_file():
        return cached
    try:
        with cache_path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if isinstance(entry, dict) and isinstance(entry.get("key"), str):
                    cached[entry["key"]] = entry
    except (OSError, ValueError) as error:
        raise ReplayError(f"cannot read cache file {cache_path}: {error}") from error
    return cached


def _append_cache(cache_path: Path, entries: Sequence[dict[str, Any]]) -> None:
    if not entries:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not cache_path.exists()
    with cache_path.open("a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
    if new_file:
        try:
            os.chmod(cache_path, 0o600)
        except OSError:
            pass


def _batches(items: Sequence[ReplayItem]) -> list[tuple[dict[str, Any], list[ReplayItem]]]:
    """Group uncached items into wire-equivalent batches."""
    batches: list[tuple[dict[str, Any], list[ReplayItem]]] = []
    noul_items = [item for item in items if item.question_type == "noul"]
    if noul_items:
        current: list[ReplayItem] = []
        size = 0
        for item in noul_items:
            more = json_bytes(item.question)
            if current and size + more > _BLOAT_BATCH_BYTES:
                batches.append((current[0].send_state, current))
                current, size = [], 0
            current.append(item)
            size += more
        if current:
            batches.append((current[0].send_state, current))

    # Batch choice questions that share a state (picture/edge/text) up to 20 per request.
    grouped_choice: dict[str, list[ReplayItem]] = defaultdict(list)
    for item in items:
        if item.question_type != "choice":
            continue
        if item.abstain is not None:
            grouped_choice[_compact(item.send_state)].append(item)
        else:
            batches.append((item.send_state, [item]))
    for group in grouped_choice.values():
        for start in range(0, len(group), _CHOICE_BATCH_SIZE):
            chunk = group[start:start + _CHOICE_BATCH_SIZE]
            batches.append((chunk[0].send_state, chunk))
    return batches


def _estimate_batch_tokens(state: dict[str, Any], questions: dict[str, dict[str, Any]]) -> int:
    total_bytes = json_bytes({"state": state, "questions": questions})
    return max(1, math.ceil(total_bytes / _ESTIMATED_BYTES_PER_TOKEN))


def _ask_batch(
    client: SystemOne,
    model: str,
    state: dict[str, Any],
    batch: list[ReplayItem],
) -> tuple[list[dict[str, Any]], int, bool]:
    """Send one batch to Jev. Returns (records_to_store, input_tokens, transient_failed)."""
    single_choice = (len(batch) == 1 and batch[0].question_type == "choice"
                     and batch[0].abstain is None)
    if single_choice:
        questions = {"choice": batch[0].question}
        qid_for = {batch[0].decision_id: "choice"}
    else:
        questions = {item.decision_id: item.question for item in batch}
        qid_for = {item.decision_id: item.decision_id for item in batch}

    try:
        raw = client.ask(state, questions, model=model)
    except SystemOneTransient as error:
        why = f"transient: {error}"[:200]
        return ([{
            "key": item.cache_key,
            "model": model,
            "decision_id": item.decision_id,
            "kind": item.kind,
            "resolved_model": None,
            "answer": None,
            "probabilities": None,
            "confidence": None,
            "input_tokens": 0,
            "error": why,
        } for item in batch], 0, True)

    response = parse_response(raw)
    if response is None:
        return ([{
            "key": item.cache_key,
            "model": model,
            "decision_id": item.decision_id,
            "kind": item.kind,
            "resolved_model": None,
            "answer": None,
            "probabilities": None,
            "confidence": None,
            "input_tokens": 0,
            "error": "malformed_response",
        } for item in batch], 0, False)

    total_tokens = response.input_tokens
    per_item_tokens = total_tokens // len(batch) if batch else 0
    remainder = total_tokens % len(batch) if batch else 0
    results: list[dict[str, Any]] = []
    for index, item in enumerate(batch):
        tokens = per_item_tokens + (1 if index < remainder else 0)
        raw_answer = response.answers.get(qid_for[item.decision_id])
        entry: dict[str, Any] = {
            "key": item.cache_key,
            "model": model,
            "decision_id": item.decision_id,
            "kind": item.kind,
            "resolved_model": response.model or model,
            "answer": None,
            "probabilities": None,
            "confidence": None,
            "input_tokens": tokens,
            "error": None,
        }
        if item.question_type == "noul":
            prob_yes = parse_noul(raw_answer)
            if prob_yes is None:
                entry["error"] = "malformed_noul"
            else:
                probs = {KEEP: prob_yes, REMOVE: 1.0 - prob_yes}
                chosen = max(probs, key=probs.__getitem__)
                entry["answer"] = chosen
                entry["probabilities"] = probs
                entry["confidence"] = probs[chosen]
        else:
            options = item.question.get("criteria")
            parsed = parse_choice(raw_answer, options=options)
            if parsed is None:
                entry["error"] = "malformed_choice"
            else:
                choice, probs, confidence = parsed
                entry["answer"] = choice
                entry["probabilities"] = probs
                entry["confidence"] = confidence
        results.append(entry)
    return results, total_tokens, False


def _label_bucket(kind: str, label: str) -> str:
    if kind == PLACEMENT and label not in (NEW_CONCEPT, DUPLICATE):
        return "<card>"
    return label


def _floor_stats(
    rows: Sequence[tuple[ReplayItem, dict[str, Any]]],
    floor: float,
    allowed: tuple[str, ...] | None,
) -> dict[str, Any]:
    total = len(rows)
    decided = agree = disagree = person_decided = person_disagree = 0
    for item, result in rows:
        answer = result.get("answer")
        probs = result.get("probabilities")
        if not isinstance(answer, str) or not isinstance(probs, dict) or answer not in probs:
            continue
        if item.abstain is not None and answer == item.abstain:
            continue
        if allowed is not None and answer not in allowed:
            continue
        if float(probs[answer]) < floor:
            continue
        decided += 1
        matched = answer == item.gold_choice
        if matched:
            agree += 1
        else:
            disagree += 1
        if item.gold_actor == PERSON:
            person_decided += 1
            if not matched:
                person_disagree += 1
    return {
        "decided": decided,
        "coverage": round(decided / total, 4) if total else 0.0,
        "agree": agree,
        "disagree": disagree,
        "precision": round(agree / decided, 4) if decided else None,
        "person_decided": person_decided,
        "person_disagree": person_disagree,
    }


def _propose_entry(
    kind: str,
    measured: int,
    floors_report: dict[str, dict[str, Any]],
    min_items: int,
) -> tuple[str, dict[str, Any] | None, str]:
    proposed_alone = _PROPOSED_ALONE[kind]
    if measured < min_items:
        return (
            "insufficient_data",
            None,
            f"measured {measured} item(s), below minimum {min_items}",
        )
    min_decided = min(5, max(1, measured // 10))
    chosen_act: float | None = None
    for floor in (0.80, 0.85, 0.90, 0.93, 0.95, 0.97, 0.99):
        stats = floors_report[f"{floor:.2f}"]["alone_allowed"]
        decided = int(stats["decided"])
        precision = stats["precision"]
        person_disagree = int(stats["person_disagree"])
        disagree = int(stats["disagree"])
        if decided < min_decided or precision is None or person_disagree > 0 or disagree > 0:
            continue
        chosen_act = floor
        break
    if chosen_act is None:
        return (
            "no_safe_floor",
            None,
            "no candidate floor achieved safe precision with zero person disagreements",
        )
    chosen_lean = chosen_act
    for floor in (0.80, 0.85, 0.90, 0.93, 0.95):
        if floor > chosen_act:
            break
        stats = floors_report[f"{floor:.2f}"]["alone_allowed"]
        precision = stats["precision"]
        if stats["decided"] >= min_decided and precision is not None and precision >= 0.90:
            chosen_lean = floor
            break
    return (
        "calibrated",
        {
            "act": chosen_act,
            "lean": chosen_lean,
            "alone": list(proposed_alone) if proposed_alone is not None else None,
        },
        f"act={chosen_act:.2f}, lean={chosen_lean:.2f} with zero person disagreements",
    )


def evaluate_kind(
    kind: str,
    items: Sequence[ReplayItem],
    results_by_key: dict[str, dict[str, Any]],
    *,
    min_items: int = DEFAULT_MIN_ITEMS,
) -> dict[str, Any]:
    """Compute agreement, per-answer breakdown, floor precision, and proposed calibration."""
    proposed_alone = _PROPOSED_ALONE[kind]
    measured_rows: list[tuple[ReplayItem, dict[str, Any]]] = []
    errors = 0
    abstained_silent = 0
    claude_total = claude_agree = person_total = person_agree = 0
    by_predicted_counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "agree": 0, "disagree": 0, "person_total": 0, "person_disagree": 0}
    )

    for item in items:
        result = results_by_key.get(item.cache_key)
        if result is None:
            continue
        if result.get("error") or not isinstance(result.get("answer"), str):
            errors += 1
            continue
        measured_rows.append((item, result))
        answer = str(result["answer"])
        matched = answer == item.gold_choice
        if item.abstain is not None and answer == item.abstain:
            abstained_silent += 1
        if item.gold_actor == CLAUDE:
            claude_total += 1
            claude_agree += int(matched)
        else:
            person_total += 1
            person_agree += int(matched)
        bucket = by_predicted_counts[_label_bucket(kind, answer)]
        bucket["total"] += 1
        bucket["agree" if matched else "disagree"] += 1
        if item.gold_actor == PERSON:
            bucket["person_total"] += 1
            if not matched:
                bucket["person_disagree"] += 1

    measured = len(measured_rows)
    agree_all = claude_agree + person_agree
    floors_report: dict[str, dict[str, Any]] = {}
    for floor in CANDIDATE_FLOORS:
        floors_report[f"{floor:.2f}"] = {
            "all": _floor_stats(measured_rows, floor, allowed=None),
            "alone_allowed": _floor_stats(measured_rows, floor, allowed=proposed_alone),
        }

    status, proposed, reason = _propose_entry(kind, measured, floors_report, min_items)
    return {
        "selected": len(items),
        "measured": measured,
        "errors": errors,
        "abstained_silent": abstained_silent,
        "claude_total": claude_total,
        "person_total": person_total,
        "top1": {
            "agree": agree_all,
            "total": measured,
            "rate": round(agree_all / measured, 4) if measured else None,
            "claude_agree": claude_agree,
            "claude_total": claude_total,
            "claude_rate": round(claude_agree / claude_total, 4) if claude_total else None,
            "person_agree": person_agree,
            "person_total": person_total,
            "person_rate": round(person_agree / person_total, 4) if person_total else None,
        },
        "by_predicted": {
            label: {
                **counts,
                "precision": round(counts["agree"] / counts["total"], 4)
                if counts["total"] else None,
            }
            for label, counts in sorted(by_predicted_counts.items())
        },
        "floors": floors_report,
        "proposal": {
            "status": status,
            "reason": reason,
            "entry": proposed,
        },
    }


def replay_calibrate(
    decisions_path: str | os.PathLike[str],
    model: str,
    out_path: str | os.PathLike[str],
    jev: Callable[[], SystemOne],
    *,
    cache_path: str | os.PathLike[str] | None = None,
    max_spend: float = DEFAULT_MAX_SPEND,
    max_items: int | None = None,
    max_items_per_kind: int | None = None,
    kinds: Sequence[str] | None = None,
    min_items: int = DEFAULT_MIN_ITEMS,
    price_per_million: float = PRICE_PER_MILLION_INPUT_TOKENS,
    workers: int = 4,
) -> dict[str, Any]:
    """Run replay calibration on `decisions_path` for `model` and write results to `out_path`."""
    _validate_model(model)
    if max_spend <= 0:
        raise ReplayError(f"--max-spend must be positive, got {max_spend}")
    if min_items < 1:
        raise ReplayError(f"--min-items must be 1 or more, got {min_items}")
    if price_per_million < 0:
        raise ReplayError(f"--price-per-million must be non-negative, got {price_per_million}")
    if workers < 1 or workers > 16:
        raise ReplayError(f"--workers must be between 1 and 16, got {workers}")

    decisions_file = Path(decisions_path).expanduser().resolve()
    output_file = Path(out_path).expanduser().resolve()
    cache_file = (Path(cache_path).expanduser().resolve() if cache_path is not None
                  else output_file.with_suffix(output_file.suffix + ".cache.jsonl"))

    items, skipped_credentials = load_replay_items(
        decisions_file, model, kinds=kinds, max_items=max_items,
        max_items_per_kind=max_items_per_kind,
    )
    cached = _load_cache(cache_file)
    results_by_key: dict[str, dict[str, Any]] = {}
    uncached: list[ReplayItem] = []
    cache_hits = 0
    for item in items:
        existing = cached.get(item.cache_key)
        if existing is not None and not existing.get("error"):
            results_by_key[item.cache_key] = existing
            cache_hits += 1
        else:
            uncached.append(item)

    requests_sent = 0
    new_input_tokens = 0
    transient_errors = 0
    cap_reached = False
    stopped_reason = ""
    cost_per_token = price_per_million / 1_000_000.0

    if uncached:
        client = jev()
        all_batches = _batches(uncached)
        lock = threading.Lock()
        estimated_reserved_usd = 0.0

        def spent_usd() -> float:
            return new_input_tokens * cost_per_token

        if workers == 1:
            for state, batch in all_batches:
                q_map = ({"choice": batch[0].question}
                         if len(batch) == 1 and batch[0].question_type == "choice"
                         and batch[0].abstain is None
                         else {item.decision_id: item.question for item in batch})
                est_usd = _estimate_batch_tokens(state, q_map) * cost_per_token
                if spent_usd() + est_usd > max_spend:
                    cap_reached = True
                    stopped_reason = "spend_cap_reached"
                    break
                try:
                    batch_results, tokens, transient = _ask_batch(client, model, state, batch)
                except SystemOnePermanent as error:
                    raise LadderStopped(
                        f"Jev refused replay request for model {model!r}: {error}") from None
                requests_sent += 1
                new_input_tokens += tokens
                if transient:
                    transient_errors += len(batch)
                else:
                    _append_cache(cache_file, batch_results)
                for result in batch_results:
                    results_by_key[result["key"]] = result
                if spent_usd() >= max_spend:
                    cap_reached = True
                    stopped_reason = "spend_cap_reached"
                    break
        else:
            # Wave-based bounded parallelism so spend cap is checked before each wave.
            batch_iter = iter(all_batches)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                exhausted = False
                while not exhausted and not cap_reached:
                    wave: list[tuple[dict[str, Any], list[ReplayItem]]] = []
                    with lock:
                        reserved = spent_usd()
                    while len(wave) < workers:
                        try:
                            state, batch = next(batch_iter)
                        except StopIteration:
                            exhausted = True
                            break
                        q_map = ({"choice": batch[0].question}
                                 if len(batch) == 1 and batch[0].question_type == "choice"
                                 and batch[0].abstain is None
                                 else {item.decision_id: item.question for item in batch})
                        est_usd = _estimate_batch_tokens(state, q_map) * cost_per_token
                        if reserved + est_usd > max_spend:
                            cap_reached = True
                            stopped_reason = "spend_cap_reached"
                            break
                        reserved += est_usd
                        estimated_reserved_usd = reserved
                        wave.append((state, batch))
                    if not wave:
                        break
                    futures = {
                        pool.submit(_ask_batch, client, model, state, batch): batch
                        for state, batch in wave
                    }
                    permanent_error: SystemOnePermanent | None = None
                    for future in as_completed(futures):
                        batch = futures[future]
                        try:
                            batch_results, tokens, transient = future.result()
                        except SystemOnePermanent as error:
                            permanent_error = error
                            continue
                        requests_sent += 1
                        new_input_tokens += tokens
                        if transient:
                            transient_errors += len(batch)
                        else:
                            _append_cache(cache_file, batch_results)
                        for result in batch_results:
                            results_by_key[result["key"]] = result
                    if permanent_error is not None:
                        raise LadderStopped(
                            f"Jev refused replay request for model {model!r}: "
                            f"{permanent_error}") from None
                    if spent_usd() >= max_spend:
                        cap_reached = True
                        stopped_reason = "spend_cap_reached"
                        break
        del estimated_reserved_usd

    selected_kinds = _validate_kinds(kinds)
    items_by_kind: dict[str, list[ReplayItem]] = defaultdict(list)
    for item in items:
        items_by_kind[item.kind].append(item)

    kinds_report: dict[str, dict[str, Any]] = {}
    proposed_calibration: dict[str, dict[str, Any]] = {}
    for kind in selected_kinds:
        if kind not in items_by_kind:
            continue
        evaluated = evaluate_kind(kind, items_by_kind[kind], results_by_key, min_items=min_items)
        kinds_report[kind] = evaluated
        if evaluated["proposal"]["entry"] is not None:
            proposed_calibration[kind] = evaluated["proposal"]["entry"]

    cached_tokens = sum(
        int(results_by_key[item.cache_key].get("input_tokens") or 0)
        for item in items if item.cache_key in results_by_key
    )
    new_cost_usd = round(new_input_tokens * cost_per_token, 6)
    total_cost_usd = round(cached_tokens * cost_per_token, 6)

    report: dict[str, Any] = {
        "model": model,
        "decisions_file": str(decisions_file),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "min_items": min_items,
        "max_spend_usd": max_spend,
        "price_per_million_input_tokens": price_per_million,
        "cap_reached": cap_reached,
        "stopped_reason": stopped_reason,
        "usage": {
            "selected_items": len(items),
            "cache_hits": cache_hits,
            "new_items_sent": len(uncached),
            "requests_sent": requests_sent,
            "transient_errors": transient_errors,
            "new_input_tokens": new_input_tokens,
            "new_cost_usd": new_cost_usd,
            "total_input_tokens": cached_tokens,
            "total_cost_usd": total_cost_usd,
        },
        "skipped_credentials": skipped_credentials,
        "kinds": kinds_report,
        "proposed_calibration": proposed_calibration,
    }

    output_file.parent.mkdir(parents=True, exist_ok=True)
    staging = output_file.with_name(f".{output_file.name}.writing")
    staging.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    staging.replace(output_file)

    # Compact stdout summary: strictly counts, rates, usage, and proposed floors — zero text.
    return {
        "model": model,
        "out": str(output_file),
        "cache": str(cache_file),
        "cap_reached": cap_reached,
        "stopped_reason": stopped_reason,
        "usage": report["usage"],
        "skipped_credentials": skipped_credentials,
        "kinds": {
            kind: {
                "selected": data["selected"],
                "measured": data["measured"],
                "errors": data["errors"],
                "top1_rate": data["top1"]["rate"],
                "proposal_status": data["proposal"]["status"],
            }
            for kind, data in kinds_report.items()
        },
        "proposed_calibration": proposed_calibration,
    }
