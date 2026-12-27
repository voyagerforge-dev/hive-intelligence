"""The model-neutral System One judgment contract: typed state, questions and answers.

This module is the ONE place the System One wire format lives, shared by the engine packages
that call it: hive-gen's ingestion facet pass, hive-serve's query-time semantic layer and
hive-ingest's decision ladder. It is model neutral by construction:

  - a caller passes an OPAQUE model identifier to `ask(model=...)`; nothing here checks a
    name, a prefix, or an allowlist, and the id is sent to the service untouched. Versioned
    ids and aliases are both accepted, exactly as the service accepts them.
  - every judgment is expressed as `state` plus typed `questions` (Noul / Choice)
    and parsed back from typed `answers`; policy code in the engines consumes the parsed
    values, never free text.
  - the response's `model` field - the id that actually answered, which may differ from the
    requested id when an alias resolved - is preserved for bounded diagnostics.

Jev is TypeSafe's System One model and is the first, reference-tested implementation of this
contract (`VALIDATED_MODEL_ID`). It is the calibration posture the engine trusts by default,
not the shape of the contract itself.

Errors are split by what the caller should do with them, because the engines consume them
through fail-open (read) and fail-closed (consequential) state machines:
  - `SystemOneTransient` (429/529, timeout, connection, a body that cannot be read as JSON):
    retryable; a read path degrades, a consequential path abstains, and a circuit breaker
    counts it.
  - `SystemOnePermanent` (401/422): our key or our request is wrong. Never silent - it should
    alert - and never retried, because retrying a malformed request just burns budget.

httpx is imported lazily inside the client, so this module imports fine in a base install that
did not pull the optional `semantic` extra; the client is only ever constructed when a key is
configured, which is also the only time the semantic layer is on at all.
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

ENDPOINT = "https://api.typesafe.ai/v1/systemone"

#: The model identity with a built-in calibration posture: the version whose thresholds this
#: engine was reference-tested against, preserved as the compatibility default. Any other id
#: may still be sent to the service (there is no identifier allowlist) but must be declared
#: via `model_has_calibration_posture` before its judgments may influence decisions.
VALIDATED_MODEL_ID = "jev-1.13.0"


class SystemOneError(Exception):
    """Base for every System One failure."""


class SystemOneTransient(SystemOneError):
    """A retryable failure (429/529, timeout, connection, unreadable body). Degrade or abstain;
    count it."""


class SystemOnePermanent(SystemOneError):
    """A non-retryable failure (401 auth, 422 validation): our config or our request is wrong."""


class SystemOne(Protocol):
    def ask(self, state: Any, questions: dict[str, dict], *, model: str) -> dict: ...


@dataclass(frozen=True)
class SystemOneResponse:
    """A validated System One response: the typed answers plus the diagnostics policy keeps.

    `model` is the RESOLVED id the service reports in the response - an alias such as
    `jev-latest` resolves to a versioned id like `jev-1.13.0`, and a resolved id that differs
    from the requested one is normal alias behaviour, not corruption. It is None only when
    the service omitted the field; callers treat that as unknown, never as an error."""

    answers: dict[str, dict]
    model: str | None = None
    input_tokens: int = 0


def model_has_calibration_posture(model_id: str, declared: Iterable[str] = ()) -> bool:
    """Whether judgments from `model_id` may influence decisions under the configured floors.

    This is deterministic policy over an opaque identifier, not an allowlist: the id is
    passed through to the service either way. Only the validated model (`VALIDATED_MODEL_ID`)
    carries a built-in posture; any other id must be explicitly declared in `declared` after
    the operator calibrated the configured thresholds on held-out in-domain data. A model
    without a posture cannot influence filtering, ranking, facet expansion, sufficiency, or
    consequential advice - reads serve the labelled deterministic fallback and consequential
    judgments abstain."""
    return model_id == VALIDATED_MODEL_ID or model_id in set(declared)


def parse_declared_models(raw: str) -> set[str]:
    """A comma-separated env value into the set of declared model ids, trimmed identically to
    the comma-separated settings the rest of the engine reads (the serve-side semantic layer
    trims its `SYSTEMONE_CALIBRATED_MODELS` and denylist the same way), so an operator
    writing `acme-typer-3, beta-2 ` declares {acme-typer-3, beta-2} whichever package reads
    it. Empty and whitespace-only values declare nothing."""
    return {t.strip() for t in (raw or "").split(",") if t.strip()}


def _compact_json(value: Any) -> str:
    """The one JSON encoding everything that leaves the process uses: compact separators,
    literal UTF-8 (never \\u escapes), and `allow_nan=False` so a NaN or Infinity in the
    payload fails loudly at the boundary instead of smuggling JSON's non-standard `NaN`
    literal onto the wire."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def json_bytes(value: Any) -> int:
    """`value`'s size in the wire encoding, byte for byte what `encode_request` sends. The
    one size function for request budgets and anything else that counts what leaves, so a
    budget can never drift from the encoder's choices."""
    return len(_compact_json(value).encode("utf-8"))


def encode_request(state: Any, questions: dict[str, dict], model: str) -> bytes:
    """The request body exactly as `HttpSystemOne` sends it: compact UTF-8 JSON. The one
    encoding for the wire, for request budgets and for anything that counts what leaves, so
    none of them depends on the encoding an HTTP library would otherwise choose."""
    return _compact_json({"state": state, "model": model,
                          "questions": questions}).encode("utf-8")


def noul_question(instructions: str | dict[str, Any], true_desc: str, false_desc: str) -> dict:
    """A yes/no judgment. The answer carries its own certainty (a value near 0.5 means the
    model is unsure, not that the answer is 'medium') and, unlike a Choice, can be low for
    every candidate - the 'is anything relevant?' signal a recall-limited corpus needs.

    `instructions` may be structured: the question text in one field and the data it refers
    to (by name, in backticks) in the others. That is how one request asks the same question
    about several candidates against a single shared state, each question carrying its own
    candidate."""
    return {"type": "noul", "instructions": instructions,
            "criteria": {"true": true_desc, "false": false_desc}}


def choice_question(instructions: str, options: dict[str, str]) -> dict:
    """Pick exactly one of an enumerated, predeclared set (<=255 options). Probabilities sum
    to 1, so something always ranks first; add a 'none' option when the set may not cover the
    input rather than trusting a forced pick."""
    return {"type": "choice", "instructions": instructions, "criteria": dict(options)}


def parse_response(raw: Any, questions: dict[str, dict] | None = None,
                   ) -> SystemOneResponse | None:
    """The wire response (the dict `HttpSystemOne.ask` returns) into a typed SystemOneResponse,
    or None when it is malformed: not a dict, or `answers` missing or not a dict. A malformed
    response is a first-class failure the state machines consume - a read degrades, a
    consequential judgment abstains - never a partial judgment applied as though complete.

    Given the `questions` it answers, the response is also malformed unless it answers exactly
    those: every asked id answered with a well-formed answer of its type, and no id that was
    not asked. The service's contract is one answer per question under the id it was given,
    so anything else is a partial or confused response, not a smaller judgment. The one
    caller that asks this of a response is the relevance batch; the other reads parse what
    they need from each answer themselves."""
    if not isinstance(raw, dict):
        return None
    answers = raw.get("answers")
    if not isinstance(answers, dict):
        return None
    if questions is not None and not _answers_exactly(questions, answers):
        return None
    usage = raw.get("usage") or {}
    model = raw.get("model")
    return SystemOneResponse(
        answers=answers,
        model=model if isinstance(model, str) and model else None,
        input_tokens=_tokens(usage.get("input_tokens")),
    )


def _answers_exactly(questions: dict[str, dict], answers: dict) -> bool:
    """Every asked question answered, well formed for its type, and nothing unasked. The
    exact answer set is the relevance batch's, which is all Nouls; a question of any other
    type fails closed, because an unvalidated shape must never pass as exact."""
    if set(answers) != set(questions):
        return False
    for qid, question in questions.items():
        if question.get("type") != "noul" or parse_noul(answers[qid]) is None:
            return False
    return True


def _tokens(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def _probability(value: Any) -> float | None:
    """`value` as a probability, or None. A bool is an int in Python and NaN compares false
    with everything, so either would otherwise be applied as a score - and NaN would scramble
    any sort it reached - which is why both are refused here rather than trusted."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Check before converting: an untrusted integer may overflow float().
    return float(value) if 0.0 <= value <= 1.0 else None


def _typed_as(answer: dict, kind: str) -> bool:
    """The answer's `type` may be omitted, but when present it must match the question: an
    answer typed as another question is the service answering something else."""
    return answer.get("type", kind) == kind


def parse_noul(answer: dict | None) -> float | None:
    """The P(yes) of a Noul answer, or None if the answer is missing or malformed: not a dict,
    typed as another question, or a value that is not a probability in [0, 1]."""
    if not isinstance(answer, dict) or not _typed_as(answer, "noul"):
        return None
    return _probability(answer.get("noul"))


def parse_choice(answer: dict | None, *, options: Iterable[str] | None = None,
                 ) -> tuple[str, dict[str, float], float] | None:
    """A usable (choice, probabilities, confidence), or None for invalid or ambiguous input.

    Probabilities must form a complete normalized distribution when options are supplied.
    A 1e-6 absolute sum tolerance admits serialization rounding, not missing probability
    mass; values are never dropped or renormalized. The stated choice must uniquely lead,
    regardless of reported confidence: code must not turn a tie or contradiction into a
    decision by selecting an argmax itself. Callers supply their exact offered options and
    retain their own confidence floor and 'none' policy.
    """
    if not isinstance(answer, dict) or not _typed_as(answer, "choice"):
        return None
    choice = answer.get("choice")
    probs = answer.get("probabilities")
    confidence = _probability(answer.get("confidence"))
    if not isinstance(choice, str) or not isinstance(probs, dict) or not probs:
        return None
    if confidence is None or choice not in probs:
        return None
    if options is not None and set(probs) != set(options):
        return None
    clean: dict[str, float] = {}
    for key, value in probs.items():
        probability = _probability(value)
        if not isinstance(key, str) or probability is None:
            return None
        clean[key] = probability
    if not math.isclose(math.fsum(clean.values()), 1.0, rel_tol=0.0, abs_tol=1e-6):
        return None
    if any(value >= clean[choice] for key, value in clean.items() if key != choice):
        return None
    return choice, clean, confidence


class HttpSystemOne:
    """The concrete adapter for the TypeSafe System One API. Bounded retries on transient
    failures so a read path fails FAST to its deterministic floor rather than hanging;
    sustained failure is the breaker's job, not an ever-growing backoff here."""

    def __init__(self, api_key: str, *, base: str = ENDPOINT, timeout_s: float = 30.0,
                 retries: int = 2, backoff_s: float = 0.5,
                 user_agent: str = "hive-systemone") -> None:
        self._url = base
        self._headers = {"Authorization": f"Bearer {api_key}", "User-Agent": user_agent,
                         "Content-Type": "application/json"}
        self._timeout = timeout_s
        self._retries = max(1, retries)
        self._backoff = backoff_s

    def ask(self, state: Any, questions: dict[str, dict], *, model: str) -> dict:
        import time

        import httpx  # lazy: base install may not have the optional `semantic` extra

        body = encode_request(state, questions, model)
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                r = httpx.post(self._url, headers=self._headers, timeout=self._timeout,
                               content=body)
            except httpx.RequestError as exc:
                last = SystemOneTransient(str(exc))
            else:
                if r.status_code in (401, 422):
                    raise SystemOnePermanent(f"{r.status_code}: {r.text[:200]}")
                if r.status_code in (429, 529):
                    last = SystemOneTransient(f"{r.status_code}")
                else:
                    try:
                        r.raise_for_status()
                        return r.json()
                    except (httpx.HTTPError, ValueError) as exc:
                        last = SystemOneTransient(str(exc))
            if attempt + 1 < self._retries:
                time.sleep(self._backoff * (attempt + 1))
        raise last or SystemOneTransient("no response")
