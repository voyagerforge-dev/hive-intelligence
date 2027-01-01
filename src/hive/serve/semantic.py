"""The query-time semantic layer: a System One judgment contract as Hive's direct dependency.

OFF unless a key is configured - `SemanticLayer.from_settings` returns None when
`semantic_enabled` is false, and every caller treats None as "behave exactly as today". When
on, it does three things over the deterministic candidate union built in code, each behind the
privacy projection and one circuit breaker:

  - `route_facets`      classify the query against the closed taxonomy (Choice) -> widen U
  - `select_relevant`   score every shareable candidate (one Noul each, one request for the
                        whole union) -> reorder, fail-OPEN
  - `judge_consequential`  advise a write (Choice confidence) -> fail-CLOSED (abstain)

The model is an OPAQUE identifier passed through to the service untouched (no name allowlist;
aliases and versioned ids work exactly as the service accepts them). Jev
(`hive.gen.systemone.VALIDATED_MODEL_ID`) is the engine's built-in calibration posture: its
behavior is the compatibility default and its thresholds were tested against the judgment
contract; its retrieval quality is not measured yet - no floor is calibrated, so no claim
about it is supported (`hive.serve.calibrate` is the measurement to make). A DIFFERENT model
may be selected, but its
judgments cannot influence filtering, ranking, facet expansion, sufficiency, or consequential
advice until the operator declares a calibration posture for it (`systemone_calibrated_models`)
- without one, reads serve the labelled deterministic fallback and consequential judgments
abstain, rather than silently reusing thresholds tuned for another model.

The safety asymmetry is the whole design. A read that refuses, fails, or is uncertain returns
the deterministic union unchanged (worst case = today's ranking, recall intact because the
union is code's). A consequential judgment that refuses, fails, or is uncertain ABSTAINS,
because a wrong write or a leak is not recoverable. The privacy projection is an allowlist
every call passes: client-scoped text and un-attested text are refused BEFORE any egress,
never sent, and the owner id / client selector / headers are never even given to it.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable
from enum import Enum
from typing import NamedTuple, cast

from hive.core.corpus import CLIENT_SCOPED_TYPES
from hive.gen.facet_taxonomy import FacetDimension, load_facet_taxonomy
from hive.gen.systemone import (
    HttpSystemOne,
    SystemOne,
    SystemOneError,
    SystemOnePermanent,
    SystemOneResponse,
    choice_question,
    encode_request,
    json_bytes,
    model_has_calibration_posture,
    noul_question,
    parse_choice,
    parse_noul,
    parse_response,
)
from hive.serve import metrics

_RELEVANCE_QUESTION = "Does `card` contain information that helps answer `query`?"
_RELEVANCE_TRUE = "`card` answers `query` or directly informs it"
_RELEVANCE_FALSE = "`card` is unrelated or does not help answer `query`"


def relevance_question(card_text: str) -> dict:
    """One candidate's relevance Noul. The candidate rides in the question's structured
    instructions and the state holds only the query, so a single request can ask this for
    every candidate - the vendor's pattern for comparing one state against many records, whose
    questions it documents as evaluated independently - and each answer is still one
    candidate's typed probability. Whether answers match one card per request is unmeasured
    for this shape, which is why calibration records this request, the one serving sends."""
    return noul_question({"card": card_text, "question": _RELEVANCE_QUESTION},
                         true_desc=_RELEVANCE_TRUE, false_desc=_RELEVANCE_FALSE)


def is_client_scoped(card: dict) -> bool:
    """A card whose text is never egressed: client memory/issue, structurally by id path too."""
    return (card.get("type") in CLIENT_SCOPED_TYPES
            or str(card.get("id", "")).startswith("clients/"))


def default_shareable(card: dict) -> bool:
    """The conservative default egress policy: a card's text may leave only with an explicit
    `shareable: true` attestation. An un-attested corpus therefore never reaches the service -
    the safe reading of 'do not submit the real corpus unless proven shareable'."""
    return card.get("shareable") is True


def _parse_csv(raw: str) -> tuple[str, ...]:
    """A comma-separated env setting into a tuple of non-empty terms. Comma-separated rather
    than JSON so an operator writes `AcmeCorp, Beta LLC`, and empty stays empty (redacts
    nothing / declares nothing)."""
    return tuple(t.strip() for t in (raw or "").split(",") if t.strip())


def project_query(query: str, denylist: Iterable[str] = ()) -> str:
    """The query, with configured client identifiers redacted. The query never carries the
    owner or client selector (the layer is not given them), so this only guards free-text
    mentions an operator lists as sensitive."""
    out = query or ""
    for term in denylist or ():
        if term:
            out = re.sub(re.escape(term), "[redacted]", out, flags=re.IGNORECASE)
    return out.strip()


def project_card(card: dict, *, shareable=default_shareable) -> str | None:
    """The minimal card text safe to egress, or None to refuse.

    None (refuse) whenever the card is client-scoped or not attested shareable. Even when it is
    egress-eligible, ONLY title + description leave - never the body, the id path, the client,
    the owner, the status, or the related links. Refusal is a first-class outcome the state
    machines consume (a read degrades, a consequential judgment abstains), not an error."""
    if is_client_scoped(card) or not shareable(card):
        return None
    text = f"{(card.get('title') or '').strip()}\n{(card.get('description') or '').strip()}".strip()
    return text or None


class _TTLCache:
    """A judgment cache: value valid only within its TTL. Mirrors metrics.ContentCollector -
    a stale entry is dropped, never served, and only successful judgments are stored."""

    def __init__(self, ttl_s: float, clock=time.monotonic) -> None:
        self._ttl = ttl_s
        self._clock = clock
        self._data: dict[str, tuple[float, float]] = {}

    def get(self, key: str) -> float | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expiry = entry
        if self._clock() >= expiry:
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: float) -> None:
        self._data[key] = (value, self._clock() + self._ttl)


class _Breaker:
    """A circuit breaker. A gateway would have centralised failure handling; a direct
    dependency carries its own. After `threshold` consecutive failures it opens for
    `cooldown_s`, so an outage costs one bounded burst of failures, not one per candidate per
    query; after the cool-down the next call is a probe that re-closes it on success."""

    def __init__(self, threshold: int, cooldown_s: float, clock=time.monotonic) -> None:
        self._threshold = max(1, threshold)
        self._cooldown = cooldown_s
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        return self._clock() >= self._open_until

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._open_until = self._clock() + self._cooldown


class Verdict(str, Enum):
    PROPOSE = "propose"   # confident and correct-shaped: code may then execute the write
    HOLD = "hold"         # right call, not confident enough: a human confirms
    ABSTAIN = "abstain"   # failed, refused, uncertain, or negative: take no action


# How select_relevant ordered its result, surfaced to the caller so a degraded read is never
# mistaken for a model ranking. Ops already see `jev_events_total{event=degrade}`; this is the
# same signal for the MCP/HTTP consumer, which cannot read Prometheus. The wire value `"jev"`
# predates the model-neutral rename and is kept for compatibility: it means "the hosted
# semantic model ranked this" - the `reason` string names the actual model - as opposed to the
# deterministic fallback.
RANKING_MODEL = "jev"
RANKING_FALLBACK = "deterministic_fallback"
RANKING_JEV = RANKING_MODEL  # deprecated alias, kept for compatibility


class Ranking(NamedTuple):
    """select_relevant's result: the ordered candidates plus an honest label of HOW they were
    ordered. `hits` is always the whole candidate set reordered - never added to or dropped
    from - so recall is identical whichever branch ran; only the order and the label differ."""
    hits: list[dict]
    ranking: str          # RANKING_MODEL | RANKING_FALLBACK
    reason: str


class Relevance(NamedTuple):
    """judge_relevance's result: the model's P(relevant) for each judged candidate id, before
    any floor is applied, with the same honest label a Ranking carries. `scores` is empty
    whenever `ranking` is the fallback, because a degraded read judged nothing usable."""
    scores: dict[str, float]
    ranking: str          # RANKING_MODEL | RANKING_FALLBACK
    reason: str


def reorder(candidates: list[dict], scores: dict[str, float], floor: float) -> list[dict]:
    """The union reordered by judged relevance: every candidate scored at or above `floor`
    first, most relevant first (ties keep union order), then every other candidate in union
    order. Nothing is added or dropped. A floor of 0 sorts every judged candidate by its
    score; a floor above every score leaves the deterministic order untouched. Where between
    the two a floor belongs is a calibration result on held-out data (`hive.serve.calibrate`),
    never a constant."""
    position = {card["id"]: i for i, card in enumerate(candidates)}
    relevant = [c for c in candidates if c["id"] in scores and scores[c["id"]] >= floor]
    relevant.sort(key=lambda c: (-scores[c["id"]], position[c["id"]]))
    promoted = {c["id"] for c in relevant}
    return relevant + [c for c in candidates if c["id"] not in promoted]


def _entry_bytes(position: int, question_bytes: int) -> int:
    """What one question adds to a request on the wire: its positional key, the `:` after it,
    the question itself and the `,` separating it from its neighbour. The first entry has no
    separator, so this is exact for every other entry and one byte over for the first."""
    return json_bytes(f"c{position}") + 2 + question_bytes


class SemanticLayer:
    def __init__(self, client: SystemOne, *, model: str, taxonomy: list[FacetDimension],
                 relevance_floor: float, sufficiency_floor: float, confidence_floor: float,
                 keyword_limit: int, max_candidates: int, cache_ttl_s: float,
                 breaker_threshold: int, breaker_cooldown_s: float,
                 calibrated_models: Iterable[str] = (),
                 denylist: Iterable[str] = (), shareable=default_shareable,
                 batch_max_bytes: int,
                 clock=time.monotonic) -> None:
        self.enabled = True
        self.keyword_limit = keyword_limit
        self.max_candidates = max_candidates
        self._client = client
        self._model = model
        self._batch_max_bytes = batch_max_bytes
        self._taxonomy = taxonomy
        self._relevance_floor = relevance_floor
        self._sufficiency_floor = sufficiency_floor
        self._confidence_floor = confidence_floor
        self._denylist = tuple(denylist)
        self._shareable = shareable
        self._cache = _TTLCache(cache_ttl_s, clock)
        self._breaker = _Breaker(breaker_threshold, breaker_cooldown_s, clock)
        self.request_failures = 0
        # The model-neutral posture gate: the validated reference model is postured by
        # default; any other id only when the operator declared it calibrated.
        self._postured = model_has_calibration_posture(model, calibrated_models)

    @property
    def postured(self) -> bool:
        """Whether the configured model has a declared calibration posture. Every model read
        egresses through this gate, so it is also the basis the MCP door holds its open-world
        claim for find_concepts against: an un-postured layer never reaches the provider."""
        return self._postured

    # -- construction --------------------------------------------------------------------
    @classmethod
    def from_settings(cls, settings, *, client: SystemOne | None = None,
                      clock=time.monotonic) -> SemanticLayer | None:
        """The layer, or None when no key is configured (the single on/off gate)."""
        if not settings.semantic_enabled:
            return None
        real: SystemOne = client or HttpSystemOne(
            settings.typesafe_api_key, timeout_s=settings.systemone_timeout_s)
        return cls(
            real, model=settings.systemone_model,
            taxonomy=load_facet_taxonomy(settings.facet_taxonomy_path),
            relevance_floor=settings.systemone_relevance_floor,
            sufficiency_floor=settings.systemone_sufficiency_floor,
            confidence_floor=settings.systemone_confidence_floor,
            keyword_limit=settings.systemone_keyword_limit,
            max_candidates=settings.systemone_max_candidates,
            cache_ttl_s=settings.systemone_cache_ttl_s,
            breaker_threshold=settings.systemone_breaker_threshold,
            breaker_cooldown_s=settings.systemone_breaker_cooldown_s,
            calibrated_models=_parse_csv(settings.systemone_calibrated_models),
            # Free-text client identifiers an operator lists as sensitive, redacted from the
            # query before any egress. Structural client scope (owner/selector, client-scoped
            # cards) is already refused before projection; this guards names inside the query
            # string itself. Comma-separated in the environment.
            denylist=_parse_csv(settings.systemone_query_denylist),
            batch_max_bytes=settings.systemone_batch_max_bytes,
            clock=clock)

    # -- read path: fail OPEN ------------------------------------------------------------
    def route_facets(self, query: str) -> dict[str, str]:
        """Classify the query against the closed taxonomy - every dimension's Choice in a single
        call. The state is the query alone - no card text - so this is privacy-clean for every
        tier and safely widens the union. Invalid, ambiguous and under-confident dimensions
        are skipped. Returns {} on no taxonomy, an un-postured model, or a failed call, so
        the facet-bucket arm is simply skipped rather than the query narrowed."""
        if not self._taxonomy or not self._breaker.allow() or not self._postured:
            return {}
        state = {"query": project_query(query, self._denylist)}
        questions: dict[str, dict] = {}
        for dim in self._taxonomy:
            options = dict(dim.options)
            options.setdefault("none", "none of these dimensions clearly applies")
            questions[dim.name] = choice_question(
                f"Which {dim.name} best fits the query?", options)
        answers = self._ask(questions, state)
        if answers is None:
            return {}
        facets: dict[str, str] = {}
        for dim in self._taxonomy:
            parsed = parse_choice(answers.answers.get(dim.name),
                                  options=questions[dim.name]["criteria"])
            if parsed is None:
                continue
            choice, _probs, confidence = parsed
            if choice != "none" and confidence >= self._confidence_floor:
                facets[dim.name] = choice
        return facets

    def select_relevant(self, query: str, candidates: list[dict]) -> Ranking:
        """Reorder the candidate union by the model's relevance judgment, failing OPEN to the
        union's order.

        Returns a `Ranking(hits, ranking, reason)`: `ranking` is `RANKING_MODEL` when the model
        scored and reordered, or `RANKING_FALLBACK` when the read degraded (un-postured model,
        breaker open, service failure, or nothing egress-eligible to judge). `hits` is the
        whole candidate set reordered either way - never added to or dropped from - so the
        worst case is exactly today's ranking and recall is untouched because the union is
        code's. Only egress-eligible candidates are judged; client-scoped and un-attested cards
        keep their deterministic place. The order is `reorder` at the configured floor."""
        judged = self.judge_relevance(query, candidates)
        if judged.ranking != RANKING_MODEL:
            return Ranking(list(candidates), judged.ranking, judged.reason)
        metrics.jev_event("select")
        return Ranking(reorder(candidates, judged.scores, self._relevance_floor),
                       RANKING_MODEL, judged.reason)

    def judge_relevance(self, query: str, candidates: list[dict]) -> Relevance:
        """The model's relevance judgment of every egress-eligible candidate, before a floor.

        Candidates are judged in as few requests as the byte budget allows - typically one
        for the default union - never one request per candidate: the state holds only the
        projected query, and each candidate is one Noul carrying its projected card, keyed by
        its position in the request so no id path is ever sent. Inclusion is deterministic: the
        egress-eligible candidates in union order, minus those with a cached judgment, and a
        candidate whose question alone exceeds the budget stays unjudged in its deterministic
        place, as an un-attested card does.

        Any failed, refused or malformed request degrades the whole read and sends nothing
        more. A response is used only when it answers exactly the questions asked, each with
        a probability, so a partial judgment is never applied as though it were complete."""
        if not self._breaker.allow():
            metrics.jev_event("degrade")
            return Relevance({}, RANKING_FALLBACK, "circuit breaker open")
        if not self._postured:
            metrics.jev_event("posture")
            return Relevance({}, RANKING_FALLBACK,
                             f"model {self._model} has no declared calibration posture")
        state = {"query": project_query(query, self._denylist)}
        scores: dict[str, float] = {}
        pending: list[tuple[str, str, str]] = []   # (card id, projected text, cache key)
        for card in candidates:
            card_text = project_card(card, shareable=self._shareable)
            if card_text is None:
                continue  # not egress-eligible: stays in the deterministic floor
            key = self._key(state["query"], card_text, "relevance")
            cached = self._cache.get(key)
            if cached is None:
                pending.append((card["id"], card_text, key))
            else:
                scores[card["id"]] = cached
                metrics.jev_event("cache_hit")
        batches, oversize = self._batches(state, pending)
        resolved: str | None = None
        for batch in batches:
            questions = {f"c{i}": relevance_question(card_text)
                         for i, (_cid, card_text, _key) in enumerate(batch)}
            answers = self._ask(questions, state, exact=True)
            if answers is None:
                metrics.jev_event("degrade")
                # the first failure degrades the whole read: no hammering, no partial ranking
                return Relevance({}, RANKING_FALLBACK, "system one call failed")
            resolved = resolved or answers.model
            for qid, (cid, _text, key) in zip(questions, batch):
                # _ask admitted the response only because every answer is a probability
                noul = cast(float, parse_noul(answers.answers[qid]))
                self._cache.set(key, noul)
                scores[cid] = noul
        if not scores:
            metrics.jev_event("degrade")  # nothing judgeable -> deterministic floor
            reason = ("no egress-eligible candidate fits the request budget" if oversize
                      else "no egress-eligible candidates")
            return Relevance({}, RANKING_FALLBACK, reason)
        return Relevance(scores, RANKING_MODEL,
                         _select_reason(self._model, resolved, len(scores), len(candidates)))

    def sufficient(self, query: str, cards: list[dict]) -> bool | None:
        """Whether the assembled shared bundle supports an answer. True/False from the
        model, or None when it cannot be judged (un-postured model, no shareable text, breaker
        open, or failure) so the caller keeps today's behaviour rather than refusing to answer
        on an absent signal."""
        if not self._breaker.allow() or not self._postured:
            return None
        texts = [t for t in (project_card(c, shareable=self._shareable) for c in cards) if t]
        if not texts:
            return None
        state = {"question": project_query(query, self._denylist), "bundle": texts}
        answers = self._ask({"ok": noul_question(
            "Does the bundle contain evidence sufficient to answer the question?",
            true_desc="the bundle supports a grounded answer",
            false_desc="the bundle does not contain the answer")}, state)
        if answers is None:
            return None
        noul = parse_noul(answers.answers.get("ok"))
        return None if noul is None else noul >= self._sufficiency_floor

    # -- consequential path: fail CLOSED -------------------------------------------------
    def judge_consequential(self, instructions: str, options: dict[str, str], *, positive: str,
                            cards: Iterable[dict] = (), context: str = "") -> Verdict:
        """Advise a write/promotion, failing CLOSED. Returns PROPOSE only on a confident,
        positive, egress-clean judgment; HOLD when positive but under-confident; ABSTAIN on any
        refusal, failure, breaker-open, un-postured model, invalid/ambiguous or negative choice.
        The write itself is always executed by code after PROPOSE, never here - the model is
        advisory throughout."""
        if not self._breaker.allow():
            metrics.jev_event("abstain")
            return Verdict.ABSTAIN
        if not self._postured:
            metrics.jev_event("posture")
            return Verdict.ABSTAIN
        projected = []
        for card in cards:
            text = project_card(card, shareable=self._shareable)
            if text is None:  # client-scoped or un-attested -> cannot judge safely -> abstain
                metrics.jev_event("abstain")
                return Verdict.ABSTAIN
            projected.append(text)
        state = {"context": project_query(context, self._denylist), "cards": projected}
        options = dict(options)
        options.setdefault(positive, options.get(positive, "the action is warranted"))
        answers = self._ask({"verdict": choice_question(instructions, options)}, state)
        if answers is None:
            metrics.jev_event("abstain")
            return Verdict.ABSTAIN
        parsed = parse_choice(answers.answers.get("verdict"), options=options)
        if parsed is None:
            metrics.jev_event("abstain")
            return Verdict.ABSTAIN
        choice, _probs, confidence = parsed
        if choice == positive and confidence >= self._confidence_floor:
            return Verdict.PROPOSE
        if choice == positive:
            metrics.jev_event("hold")
            return Verdict.HOLD
        metrics.jev_event("abstain")
        return Verdict.ABSTAIN

    # -- internals -----------------------------------------------------------------------
    def _ask(self, questions: dict[str, dict], state, *, exact: bool = False
             ) -> SystemOneResponse | None:
        """One call, returning the typed response, or None on any failure (breaker recorded).
        A permanent (401/422) failure is our config/bug: it is counted distinctly so it alerts
        rather than looking like a transient blip. With `exact`, the response must answer
        exactly the questions asked, each well formed for its type - the relevance batch's
        contract - and a malformed response degrades like any other failure. Without it, the
        response is trusted no further than its `answers` dict: each caller parses the
        answers it needs and skips what it cannot use, so one odd answer never fails a call
        another could have used."""
        metrics.jev_event("request")
        try:
            resp = self._client.ask(state, questions, model=self._model)
        except SystemOnePermanent:
            metrics.jev_event("permanent")
            self.request_failures += 1
            self._breaker.record_failure()
            return None
        except SystemOneError:
            metrics.jev_event("transient")
            self.request_failures += 1
            self._breaker.record_failure()
            return None
        parsed = parse_response(resp, questions if exact else None)
        if parsed is None:
            metrics.jev_event("malformed")
            self.request_failures += 1
            self._breaker.record_failure()
            return None
        self._breaker.record_success()
        if parsed.input_tokens:
            metrics.jev_input_tokens(parsed.input_tokens)
        return parsed

    def _batches(self, state: dict, pending: list[tuple[str, str, str]],
                 ) -> tuple[list[list[tuple[str, str, str]]], int]:
        """Pack the pending candidates, in union order, into requests of at most
        `batch_max_bytes`, and count those that cannot fit in any request on their own. Sizes
        are taken in the wire encoding and never under it, so a packed request's body never
        exceeds the budget."""
        base = len(encode_request(state, {}, self._model))
        batches: list[list[tuple[str, str, str]]] = []
        current: list[tuple[str, str, str]] = []
        size = base
        oversize = 0
        budget = self._batch_max_bytes
        for item in pending:
            question_bytes = json_bytes(relevance_question(item[1]))
            if base + _entry_bytes(0, question_bytes) > budget:
                oversize += 1
                metrics.jev_event("oversize")
                continue
            if current and size + _entry_bytes(len(current), question_bytes) > budget:
                batches.append(current)
                current, size = [], base
            size += _entry_bytes(len(current), question_bytes)
            current.append(item)
        if current:
            batches.append(current)
        return batches, oversize

    def _key(self, query: str, card_text: str, kind: str) -> str:
        blob = json.dumps([self._model, kind, query, card_text], ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _select_reason(requested: str, resolved: str | None, n: int, total: int) -> str:
    """The bounded diagnostic for a model ranking: the requested id, the resolved id from the
    response (an alias resolving to a different versioned id is reported, not treated as
    corruption), and how many candidates were judged."""
    if resolved and resolved != requested:
        return f"model {resolved} (requested {requested}) ranked {n} of {total} candidates"
    return f"model {resolved or requested} ranked {n} of {total} candidates"
