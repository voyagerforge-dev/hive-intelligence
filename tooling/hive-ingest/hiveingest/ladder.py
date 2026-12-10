"""The escalation ladder: code, then Jev, then Claude, then a person.

Each decision starts with the cheapest actor that can make it well, and goes up only when that
actor is unsure or two actors disagree. Each step is kept on the decision with its actor, so the
ledger shows who decided what. A person sees four kinds of item only (`PERSON_KINDS`). Anything
else that reaches the top of the ladder is a bug, and the gate refuses it.

Jev's answer to a Choice is read against two floors on the probability of its chosen option. A
Noul, a yes or no question, is read the same way: the side with the higher probability is the
choice. The floors, and the answers that Jev may settle alone, are set per decision kind for an
exact model id (`CALIBRATION`).

  - at `act` or above, Jev decides, if the answer is one that it may settle alone;
  - from `lean` up to `act`, Jev takes a side but Claude decides, and a different answer from
    Claude is a disagreement that a standing rule or a person settles;
  - below `lean`, Jev takes no side, and Claude decides alone.

A passage of the grey zone does not go to Claude: code keeps what Jev does not settle.

A sheet question comes from an extraction, which calls no model. It stays open until `decide`
puts it to Jev. One that no model may see goes straight to a person, as an unhandled file does.

Claude is the session that runs the tools. Nothing here calls Claude.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hivegen.systemone import (
    VALIDATED_MODEL_ID,
    SystemOne,
    SystemOneTransient,
    choice_question,
    model_has_calibration_posture,
    noul_question,
    parse_choice,
    parse_noul,
    parse_response,
)

from hiveingest.registry import CATCH_ALL, CLAIMED, EXCLUDED, UNHANDLED, is_credential

CODE, JEV, CLAUDE, PERSON = "code", "jev", "claude", "person"
# Not a rung: a routing file settled the file before the ladder. Nothing shows who wrote that
# file, so it is never `PERSON`, which only an answer to the person queue records.
PIN = "pin"
ACTORS = (CODE, PIN, JEV, CLAUDE, PERSON)

OPEN, WAITING_CLAUDE, WAITING_PERSON, DECIDED = "open", "waiting-claude", "waiting-person", "decided"

DISAGREEMENT, FAILED_CHECK = "disagreement", "failed-check"
CARD_OVERRIDE, UNHANDLED_FILE = "card-override", "unhandled-file"
PERSON_KINDS = (DISAGREEMENT, FAILED_CHECK, CARD_OVERRIDE, UNHANDLED_FILE)

# The decision kinds: which handler takes a file; whether a picture is decoration, whether an edge
# of a diagram is right, whether a transcribed text is right, and a check that failed; whether a
# passage of a record is bloat, and a person's correction that restores an element from a
# left-out list; which row of a sheet names its columns, and whether a row of a mapping sheet is a
# title or a field; and where an element of a record belongs in a corpus.
HANDLER, PICTURE, EDGE, TEXT, CHECK = "handler", "picture", "edge", "text", "check"
BLOAT, RESTORE, PLACEMENT = "bloat", "restore", "placement"
HEADER_ROW, TITLE_ROW = "header-row", "title-row"
# The choices on a placement that are not a card id.
NEW_CONCEPT, DUPLICATE = "new concept", "duplicate, skip"
# The choices on a passage of the grey zone.
KEEP, REMOVE = "keep", "remove"
# The choices on diagram pictures, edges, texts and label checks.
DECORATION_CHOICE, CONTENT_CHOICE = "decoration", "content"
HOLDS, WRONG = "holds", "wrong"
ACCEPT, REJECT = "accept", "reject"
CHECK_CONFIRM, CHECK_UNCONFIRMED = "confirm", "unconfirmed"
CHECK_SECOND_LOOK_OPTIONS = {
    CHECK_CONFIRM: "A second fresh look at the picture confirms every flagged label.",
    CHECK_UNCONFIRMED: "At least one flagged label is not confirmed; leave open for a person.",
}
# Choices that are not a handler name.
NONE, EXCLUDE, NEEDS_HANDLER, RESCAN = "none", "exclude", "needs-handler", "rescan"
HANDLER_OPTIONS = {
    "document": "Prose that a person reads: a design, a specification, notes or an article.",
    "mapping": "A field mapping: at least one sheet maps fields or values of one system or message "
               "to fields, values or rules of another, for example source and target fields, "
               "value translations or JSON mapping columns.",
    "table": "Any other spreadsheet: test scripts, tracking matrices, logs, plans, estimates, "
             "reference lists, data extracts or load templates. No sheet is a field mapping.",
    "diagram": "A drawing or picture: shapes, boxes and connectors.",
    "api": "An API description: operations, requests, schemas or the variables they use.",
    "xml-schema": "An XML schema, or a sample of an XML message of an interface.",
    "dbobject": "SQL that defines or documents database objects.",
    NONE: "None of the other options fits this file.",
}

# Standing rules that settle recurring disagreements, withheld diagram questions, keep-only
# boilerplate and confirmed second looks without sending them to a person.
RULE_BLOAT_JEV_REMOVE = "bloat-jev-remove-claude-keep"
RULE_BLOAT_JEV_KEEP = "bloat-jev-keep-claude-remove"
RULE_BLOAT_SAFE_KEEP = "bloat-safe-keep"
RULE_EDGE_DOUBTED = "edge-jev-wrong-claude-holds"
RULE_WITHHELD_EDGE = "withheld-edge"
RULE_PICTURE_CHECK_SECOND_LOOK = "picture-check-second-look"
RULE_PICTURE_CLAUDE_WINS = "picture-decoration-content"
RULE_TEXT_JEV_DOUBT = "text-jev-doubt"
RULE_WITHHELD_PICTURE = "withheld-picture"
STANDING_RULES = (
    RULE_BLOAT_JEV_REMOVE,
    RULE_BLOAT_JEV_KEEP,
    RULE_BLOAT_SAFE_KEEP,
    RULE_EDGE_DOUBTED,
    RULE_WITHHELD_EDGE,
    RULE_PICTURE_CHECK_SECOND_LOOK,
    RULE_PICTURE_CLAUDE_WINS,
    RULE_TEXT_JEV_DOUBT,
    RULE_WITHHELD_PICTURE,
)
DISAGREEMENT_RULES = (
    RULE_BLOAT_JEV_REMOVE,
    RULE_BLOAT_JEV_KEEP,
    RULE_EDGE_DOUBTED,
    RULE_PICTURE_CLAUDE_WINS,
    RULE_TEXT_JEV_DOUBT,
)

# Decision kinds that the ladder puts to Jev.
JEV_KINDS = (HANDLER, HEADER_ROW, TITLE_ROW, BLOAT, PICTURE, EDGE, TEXT, PLACEMENT)

# Default model id; another model requires an explicit calibration entry in CALIBRATION.
MODEL = VALIDATED_MODEL_ID
_QUESTION_ID = "choice"

# The answers of each kind that a calibration can let Jev settle alone. None means any offered
# option.
ALONE: dict[str, tuple[str, ...] | None] = {
    HANDLER: tuple(HANDLER_OPTIONS),
    HEADER_ROW: ("mapping", "columns", "none"),
    TITLE_ROW: ("title", "field"),
    BLOAT: (KEEP,),
    PICTURE: (DECORATION_CHOICE, CONTENT_CHOICE),
    EDGE: (HOLDS,),
    TEXT: (HOLDS,),
    PLACEMENT: None,
}

# Hard safety invariants: answers Jev may NEVER settle alone at any probability, under any model.
_FORBIDDEN_ALONE: dict[str, frozenset[str]] = {
    BLOAT: frozenset({REMOVE}),
    TEXT: frozenset({WRONG}),
}


class LadderError(ValueError):
    """A request the ladder refuses. Nothing changed."""


class LadderStopped(RuntimeError):
    """The ladder cannot go on, for example after a permanent Jev error."""


class LadderBug(RuntimeError):
    """Something reached the top of the ladder that must not."""


@dataclass(frozen=True)
class Thresholds:
    act: float
    lean: float
    # Answers that Jev may settle on its own. None means any offered option (used for kinds with
    # dynamic option sets such as placement). An empty tuple allows no answer alone.
    alone: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.lean <= self.act <= 1.0:
            raise LadderError(
                f"a floor is out of range: need 0 <= lean ({self.lean}) <= act ({self.act}) <= 1")
        if self.alone is not None:
            object.__setattr__(self, "alone", tuple(self.alone))

    def allows_alone(self, choice: str) -> bool:
        return self.alone is None or choice in self.alone

    def as_record(self) -> dict[str, Any]:
        record: dict[str, Any] = {"act": self.act, "lean": self.lean}
        if self.alone is not None:
            record["alone"] = list(self.alone)
        return record


# Per-decision-kind calibration keyed by exact Jev model id. Each model must be measured before
# an entry is added here. The `jev-1.13.0` floors were measured on the handler question about
# spreadsheets only, and every kind uses them. An entry covers every kind of `JEV_KINDS`: a model
# without a full entry is refused, and floating aliases such as `jev-latest` are never accepted. A
# kind on which Jev may never answer alone has `alone=()`. Boilerplate never settles `remove` alone
# and text checks never settle `wrong` alone under any model id.
CALIBRATION: dict[str, dict[str, Thresholds]] = {
    VALIDATED_MODEL_ID: {
        kind: Thresholds(act=0.93, lean=0.80, alone=ALONE[kind]) for kind in JEV_KINDS
    },
}


def is_floating_alias(model_id: str) -> bool:
    """Whether `model_id` is a floating alias (such as 'jev-latest') rather than a pinned id."""
    cleaned = model_id.strip().casefold()
    return (not cleaned or cleaned == "latest"
            or cleaned.endswith(("-latest", ":latest")))


def _validate_kind_floors(kind: str, floors: Thresholds) -> Thresholds:
    if kind in _FORBIDDEN_ALONE:
        if floors.alone is None:
            raise LadderError(
                f"calibration for decision kind {kind!r} must specify an explicit 'alone' allowlist")
        forbidden = sorted(set(floors.alone) & _FORBIDDEN_ALONE[kind])
        if forbidden:
            raise LadderError(
                f"calibration for decision kind {kind!r} may never allow "
                f"{', '.join(repr(a) for a in forbidden)} alone")
    return floors


def _validate_calibration_table(table: Mapping[str, Mapping[str, Thresholds]]) -> None:
    for model_id, kinds in table.items():
        if not model_id or model_id != model_id.strip() or is_floating_alias(model_id):
            raise LadderError(f"calibration table cannot hold floating or blank model {model_id!r}")
        for kind, floors in kinds.items():
            _validate_kind_floors(kind, floors)


_validate_calibration_table(CALIBRATION)


def require_calibrated_model(
    model: str,
    calibration: Mapping[str, Mapping[str, Thresholds]] = CALIBRATION,
) -> Mapping[str, Thresholds]:
    """Return the per-kind calibration map for `model`, or refuse with LadderError."""
    if not isinstance(model, str) or not model.strip() or model != model.strip():
        raise LadderError(
            f"Jev model id {model!r} is invalid; specify an exact calibrated model version "
            f"(calibrated: {', '.join(sorted(calibration))})")
    if is_floating_alias(model):
        raise LadderError(
            f"Jev model {model!r} is a floating alias and is refused; pin an exact calibrated "
            f"model version (calibrated: {', '.join(sorted(calibration))})")
    if not model_has_calibration_posture(model, calibration) or model not in calibration:
        raise LadderError(
            f"Jev model {model!r} has no calibration entry in hive-ingest "
            f"(calibrated: {', '.join(sorted(calibration))}). Measure it with "
            f"'hiveingest replay-calibrate --model {model}' before running Jev decisions.")
    missing = [kind for kind in JEV_KINDS if kind not in calibration[model]]
    if missing:
        raise LadderError(
            f"Jev model {model!r} has no calibration for decision kind(s) {', '.join(missing)}; "
            f"a model needs an entry for every kind. Measure it with "
            f"'hiveingest replay-calibrate --model {model}' before running Jev decisions.")
    return calibration[model]


def calibration_for(
    model: str,
    kind: str,
    calibration: Mapping[str, Mapping[str, Thresholds]] = CALIBRATION,
) -> Thresholds:
    """Return the calibrated floors and allowlist for `(model, kind)`, or refuse."""
    return _validate_kind_floors(kind, require_calibrated_model(model, calibration)[kind])


def resolve_floors(
    kind: str,
    model: str,
    override: Thresholds | None = None,
    calibration: Mapping[str, Mapping[str, Thresholds]] = CALIBRATION,
) -> Thresholds:
    """Resolve floors for `(model, kind)`, enforcing model calibration and hard safety rules."""
    base = calibration_for(model, kind, calibration)
    if override is None:
        return base
    alone = base.alone
    if override.alone is not None:
        _validate_kind_floors(kind, override)
        alone = (override.alone if base.alone is None
                 else tuple(a for a in override.alone if a in base.alone))
    return _validate_kind_floors(kind, Thresholds(override.act, override.lean, alone))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Decision:
    """One question, the steps it took up the ladder, and where it stands.

    `choice` and `actor` are the standing verdict. `escalation` says why it waits.
    """

    id: str
    kind: str
    subjects: list[str]
    options: dict[str, str]
    disagreement_options: list[str]
    status: str = OPEN
    choice: str | None = None
    actor: str | None = None
    why: str = ""
    escalation: str = ""
    person_kind: str | None = None
    person_options: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    # What the item is about, in words, when its subjects are ids; and the file to look at,
    # when it is not the first subject.
    about: str = ""
    view: str = ""
    # A decision on elements of records, whose subjects are the files of those records: the
    # elements that its answer decides, the sort of grey zone of each and the passage it is
    # about.
    elements: list[str] = field(default_factory=list)
    rules: dict[str, str] = field(default_factory=dict)
    question: dict[str, str] = field(default_factory=dict)
    # What the decision is about when its subjects, which are files, do not say it: a picture,
    # an edge of a diagram or the key of a passage.
    ref: str = ""
    # A placement: the element, what code found in the corpus, and the change that Claude wrote.
    placement: dict[str, Any] = field(default_factory=dict)
    # The standing rule that settled the decision automatically, if any.
    rule: str = ""
    # Durable content fingerprints for cross-run reference reuse (no raw text or secrets).
    fingerprints: dict[str, Any] = field(default_factory=dict)
    # Provenance when settled from a published reference decision record.
    reused: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(cls, number: str, kind: str, subjects: Sequence[str], options: dict[str, str],
            disagreement_options: Sequence[str] | None = None) -> Decision:
        return cls(number, kind, list(subjects), dict(options),
                   list(disagreement_options or options))

    def record(self) -> dict[str, Any]:
        from dataclasses import asdict

        return asdict(self)

    def step(self, actor: str, outcome: str, **detail: Any) -> None:
        self.steps.append({"actor": actor, "outcome": outcome, "at": _now(), **detail})

    def decide(self, actor: str, choice: str, why: str) -> None:
        self.status, self.actor, self.choice, self.why = DECIDED, actor, choice, why
        # A handler decision of "none" leaves a file that no handler takes.
        if self.kind == HANDLER and choice == NONE:
            self.to_person(UNHANDLED_FILE, [EXCLUDE, NEEDS_HANDLER],
                           f"{actor} says that no candidate handler takes it: {why}")

    def settle_by_rule(self, rule: str, choice: str, why: str) -> None:
        if rule not in STANDING_RULES:
            raise LadderBug(f"decision {self.id}: unknown standing rule {rule!r}")
        self.rule = rule
        self.step(CODE, "settled", rule=rule, answer=choice, why=why)
        self.decide(CODE, choice, why)

    def _settle_disagreement(self, jev_choice: str, jev_why: str,
                             claude_choice: str, claude_why: str) -> bool:
        """Apply a standing disagreement rule if one matches. Returns whether it settled."""
        if self.kind == BLOAT and jev_choice == REMOVE and claude_choice == KEEP:
            self.settle_by_rule(
                RULE_BLOAT_JEV_REMOVE, KEEP,
                f"{claude_why} (standing rule: bloat disagreement settles keep)")
            return True
        if self.kind == BLOAT and jev_choice == KEEP and claude_choice == REMOVE:
            self.settle_by_rule(
                RULE_BLOAT_JEV_KEEP, KEEP,
                f"Jev leaned keep ({jev_why}); standing rule settles keep despite Claude remove "
                f"({claude_why})")
            return True
        if self.kind == EDGE and jev_choice == WRONG and claude_choice == HOLDS:
            self.settle_by_rule(
                RULE_EDGE_DOUBTED, HOLDS,
                f"{claude_why}; doubted by Jev ({jev_why})")
            return True
        if self.kind == TEXT and jev_choice == WRONG and claude_choice == HOLDS:
            self.settle_by_rule(
                RULE_TEXT_JEV_DOUBT, HOLDS,
                f"{claude_why}; doubted by Jev ({jev_why})")
            return True
        if (self.kind == PICTURE
                and jev_choice in (DECORATION_CHOICE, CONTENT_CHOICE)
                and claude_choice in (DECORATION_CHOICE, CONTENT_CHOICE)
                and jev_choice != claude_choice):
            self.settle_by_rule(
                RULE_PICTURE_CLAUDE_WINS, claude_choice,
                f"{claude_why} (standing rule: Claude's picture judgment stands over Jev)")
            return True
        return False

    def settle_queued_disagreement(self) -> bool:
        """Apply a standing disagreement rule to a disagreement that already waits for a person,
        from the two answers its steps hold. Returns whether it settled."""
        if self.status != WAITING_PERSON or self.person_kind != DISAGREEMENT:
            return False
        answers = [s for s in self.steps
                   if "answer" in s and s["actor"] in (JEV, CLAUDE, PERSON)]
        jev = next((s for s in answers[-2:] if s["actor"] == JEV
                    and s["outcome"] in ("decided", "leaned")), None)
        claude = next((s for s in answers[-2:] if s["actor"] == CLAUDE
                       and s["outcome"] in ("claimed", "disagreed")), None)
        if jev is None or claude is None or not self._settle_disagreement(
                str(jev["answer"]), str(jev.get("why", "")),
                str(claude["answer"]), str(claude.get("why", ""))):
            return False
        self.person_kind, self.person_options = None, []
        return True

    def to_claude(self, why: str) -> None:
        self.status, self.escalation = WAITING_CLAUDE, why

    def to_person(self, person_kind: str, options: Sequence[str], why: str) -> None:
        if person_kind not in PERSON_KINDS:
            raise LadderBug(
                f"decision {self.id}: {person_kind!r} reached a person. A person sees only "
                f"{', '.join(PERSON_KINDS)}.")
        self.status, self.person_kind, self.escalation = WAITING_PERSON, person_kind, why
        self.person_options = list(options)
        self.rule = ""

    @property
    def excerpt(self) -> dict[str, Any] | None:
        """What of the file was put to Jev. None when nothing of it was."""
        return next((s["state"] for s in reversed(self.steps) if "state" in s), None)

    def jev_side(self) -> dict[str, Any] | None:
        """The Jev step that took a side without being sure enough to decide, if any."""
        return next((s for s in reversed(self.steps)
                     if s["actor"] == JEV and s["outcome"] == "leaned"), None)

    def ask_jev(self, client: SystemOne, state: dict[str, Any], instructions: str,
                floors: Thresholds | None = None, *, model: str = MODEL) -> None:
        """Put the Choice to Jev. A permanent error propagates: the caller stops the run."""
        resolved = resolve_floors(self.kind, model, floors)
        question = choice_question(instructions, self.options)
        asked: dict[str, Any] = {"model": model, "question": question, "state": state}
        try:
            raw = client.ask(state, {_QUESTION_ID: question}, model=model)
        except SystemOneTransient as error:
            why = f"Jev failed with a transient error: {error}"[:300]
            self.step(JEV, "failed", why=why, transient=True, **asked)
            self.to_claude(why)
            return
        response = parse_response(raw)
        parsed = (parse_choice(response.answers.get(_QUESTION_ID), options=self.options)
                  if response else None)
        if response is None or parsed is None:
            why = "Jev gave no usable answer"
            self.step(JEV, "failed", why=why, **asked)
            self.to_claude(why)
            return
        asked["model"] = response.model or model
        choice, probabilities, confidence = parsed
        self.read_jev(choice, probabilities, confidence, asked, resolved)

    def read_jev(self, choice: str, probabilities: dict[str, float], confidence: float,
                 asked: dict[str, Any], floors: Thresholds) -> None:
        """Read an answer of Jev against the floors and alone allowlist."""
        probability = probabilities[choice]
        asked.update(answer=choice, probabilities=probabilities, confidence=confidence,
                     floors=floors.as_record())
        why = f"probability {probability:.2f}"
        forbidden = _FORBIDDEN_ALONE.get(self.kind, frozenset())
        allowed = choice not in forbidden and floors.allows_alone(choice)
        if probability >= floors.act and allowed:
            self.step(JEV, "decided", why=why, **asked)
            self.decide(JEV, choice, why)
            return
        self.step(JEV, "leaned" if probability >= floors.lean else "abstained", why=why, **asked)
        self.to_claude("Jev was not sure")

    def claude_claims(self, choice: str, reason: str) -> None:
        """Claude said this before anyone asked: Jev now checks it."""
        self.step(CLAUDE, "claimed", answer=choice, why=reason)

    def claim(self) -> dict[str, Any] | None:
        return next((s for s in reversed(self.steps) if s["outcome"] == "claimed"), None)

    def claude_disputes(self, choice: str, reason: str) -> None:
        """Claude, looking for itself, contradicts what was decided."""
        prior_actor, prior_choice, prior_why = self.actor, self.choice, self.why
        self.step(CLAUDE, "disagreed", answer=choice, why=reason)
        if (prior_actor == JEV and prior_choice is not None
                and self._settle_disagreement(prior_choice, prior_why, choice, reason)):
            return
        self.to_person(DISAGREEMENT, self.disagreement_options,
                       f"Claude disagrees with {prior_actor}")
        self.actor = self.choice = None

    def jev_read(self, parsed: tuple[str, dict[str, float], float] | None, asked: dict[str, Any],
                 floors: Thresholds, abstain: str) -> None:
        """Take Jev's answer to a question in which `abstain` means that it cannot tell. Jev
        decides alone only a choice allowed by `floors.alone`. Against a claim of Claude, a side
        of Jev for another choice is a disagreement."""
        claim = self.claim()
        if parsed is None:
            self.step(JEV, "failed", why="Jev gave no usable answer", **asked)
            self._unchecked(claim, "Jev gave no usable answer")
            return
        choice, probabilities, confidence = parsed
        probability = probabilities[choice]
        asked = {**asked, "answer": choice, "probabilities": probabilities,
                 "confidence": confidence, "floors": floors.as_record()}
        why = f"probability {probability:.2f}"
        side = choice != abstain and probability >= floors.lean
        sure = side and probability >= floors.act
        forbidden = _FORBIDDEN_ALONE.get(self.kind, frozenset())
        allowed = choice not in forbidden and floors.allows_alone(choice)
        if claim is None:
            if sure and allowed:
                self.step(JEV, "decided", why=why, **asked)
                self.decide(JEV, choice, why)
                return
            self.step(JEV, "leaned" if side else "abstained", why=why, **asked)
            self.to_claude("Jev was not sure" if choice != abstain else "Jev cannot tell")
            return
        if side and choice != claim["answer"]:
            self.step(JEV, "leaned", why=why, **asked)
            if self._settle_disagreement(choice, why, str(claim["answer"]), str(claim["why"])):
                return
            self.to_person(DISAGREEMENT, self.disagreement_options, "Jev and Claude disagree")
        elif sure and allowed:
            self.step(JEV, "decided", why=why, **asked)
            self.decide(JEV, choice, why)
        else:
            self.step(JEV, "abstained", why=why, **asked)
            self.decide(CLAUDE, str(claim["answer"]), str(claim["why"]))

    def _unchecked(self, claim: dict[str, Any] | None, why: str) -> None:
        if claim is None:
            self.to_claude(why)
        else:
            self.decide(CLAUDE, str(claim["answer"]), str(claim["why"]))

    def claude_answers(self, choice: str, reason: str) -> None:
        side = self.jev_side()
        if side is not None and side["answer"] != choice:
            self.step(CLAUDE, "disagreed", answer=choice, why=reason)
            if self._settle_disagreement(
                    str(side["answer"]), str(side.get("why", "")), choice, reason):
                return
            self.to_person(DISAGREEMENT, self.disagreement_options, "Jev and Claude disagree")
            return
        self.step(CLAUDE, "decided", answer=choice, why=reason)
        self.decide(CLAUDE, choice, reason)

    def claude_checks(self, choice: str, reason: str, confirmed: Sequence[str]) -> None:
        """Take Claude's second fresh look at a failed picture label check.

        Accepted only when Claude chooses `confirm` and names every flagged label as confirmed.
        Otherwise the check stays open in the person queue.
        """
        flagged = [str(label) for label in (self.excerpt or {}).get("flagged_labels", [])]
        seen = {" ".join(label.split()) for label in confirmed}
        matched = [label for label in flagged if " ".join(label.split()) in seen]
        missing = [label for label in flagged if " ".join(label.split()) not in seen]
        if choice == CHECK_CONFIRM and flagged and not missing:
            self.step(CLAUDE, "confirmed", answer=CHECK_CONFIRM, confirmed=matched, why=reason)
            self.settle_by_rule(
                RULE_PICTURE_CHECK_SECOND_LOOK, ACCEPT,
                f"{reason} (second look confirmed all {len(flagged)} flagged label(s))")
            return
        self.step(CLAUDE, "checked", answer=CHECK_UNCONFIRMED, why=reason,
                  confirmed=matched, unconfirmed=missing)
        self.to_person(FAILED_CHECK, [ACCEPT, REJECT],
                       f"{self.escalation}; second look confirmed {len(matched)} of "
                       f"{len(flagged)} flagged labels")

    def person_answers(self, choice: str, reason: str) -> None:
        self.step(PERSON, "decided", answer=choice, why=reason)
        self.status, self.actor, self.choice, self.why = DECIDED, PERSON, choice, reason
        self.rule = ""

    def settle_from_reference(
        self,
        *,
        choice: str,
        original_actor: str,
        source_job_id: str,
        source_decision_id: str,
        match_kind: str,
        model: str | None = None,
        confidence: float | None = None,
        distance: int | None = None,
        recorded_at: str = "",
    ) -> None:
        """Settle a decision from a matching published reference decision record."""
        if original_actor not in (CODE, JEV, CLAUDE, PERSON):
            raise LadderBug(f"decision {self.id}: unknown reference actor {original_actor!r}")
        forbidden = _FORBIDDEN_ALONE.get(self.kind, frozenset())
        if choice in forbidden and original_actor != PERSON:
            raise LadderBug(
                f"decision {self.id}: cannot settle forbidden-alone choice {choice!r} for "
                f"{self.kind!r} from non-person actor {original_actor!r}")
        provenance: dict[str, Any] = {
            "source_job_id": source_job_id,
            "source_decision_id": source_decision_id,
            "original_actor": original_actor,
            "match_kind": match_kind,
        }
        if model is not None:
            provenance["model"] = model
        if confidence is not None:
            provenance["confidence"] = confidence
        if distance is not None and match_kind != "exact":
            provenance["distance"] = distance
        if recorded_at:
            provenance["recorded_at"] = recorded_at
        parts = [f"reused {original_actor} decision {source_decision_id}"]
        if source_job_id:
            parts.append(f"from job {source_job_id}")
        match_note = (f"{match_kind} match, distance {distance}"
                      if distance is not None and match_kind != "exact"
                      else f"{match_kind} match")
        parts.append(f"({match_note})")
        if original_actor == JEV and (model or confidence is not None):
            jev_meta = ", ".join(p for p in (
                model,
                f"confidence {confidence:.2f}" if confidence is not None else "",
            ) if p)
            if jev_meta:
                parts.append(f"[{jev_meta}]")
        why = " ".join(parts)
        detail: dict[str, Any] = {"answer": choice, "why": why, "reused": dict(provenance)}
        if model is not None:
            detail["model"] = model
        if confidence is not None:
            detail["confidence"] = confidence
        self.rule = ""
        self.reused = provenance
        self.step(original_actor, "reused", **detail)
        self.decide(original_actor, choice, why)


def ask_jev_together(client: SystemOne, state: dict[str, Any],
                     questions: Sequence[tuple[Decision, str]],
                     floors: Thresholds | None,
                     abstain: tuple[str, str],
                     *, model: str = MODEL) -> None:
    """One request with a Choice for each decision, over one shared state. `abstain` is the
    (name, description) of the option that means Jev cannot tell; the options of a decision are
    what Claude and a person choose from. A permanent error propagates."""
    resolved = {d.id: resolve_floors(d.kind, model, floors) for d, _ in questions}
    asked = {d.id: choice_question(instructions, {**d.options, abstain[0]: abstain[1]})
             for d, instructions in questions}
    try:
        raw = client.ask(state, asked, model=model)
    except SystemOneTransient as error:
        why = f"Jev failed with a transient error: {error}"[:300]
        for decision, _ in questions:
            decision.step(JEV, "failed", why=why, transient=True, model=model,
                          question=asked[decision.id], state=state)
            decision._unchecked(decision.claim(), why)
        return
    response = parse_response(raw)
    for decision, _ in questions:
        options = asked[decision.id]["criteria"]
        parsed = (parse_choice(response.answers.get(decision.id), options=options)
                  if response else None)
        detail = {"model": (response.model if response else None) or model,
                  "question": asked[decision.id], "state": state}
        decision.jev_read(parsed, detail, resolved[decision.id], abstain[0])


def ask_jev_nouls(client: SystemOne, state: dict[str, Any],
                  asked: Sequence[tuple[Decision, dict[str, str]]], criteria: tuple[str, str],
                  options: tuple[str, str],
                  floors: Thresholds | None = None,
                  *, model: str = MODEL) -> int:
    """One request with a Noul for each decision, over one shared state. Each pair holds the
    instructions of its question: the question and what it is about. `options` are the choices
    that a yes and a no stand for. An answer outside `floors.alone` never settles alone; it falls
    through to the next step of the ladder. A response that does not answer exactly these
    questions is no answer at all. Returns the number of questions that failed with a transient
    error. A permanent error propagates."""
    resolved = {d.id: resolve_floors(d.kind, model, floors) for d, _ in asked}
    questions = {d.id: noul_question(about, *criteria) for d, about in asked}

    def failed(why: str, **detail: Any) -> None:
        for decision, about in asked:
            decision.step(JEV, "failed", why=why, model=model,
                          question=questions[decision.id], state=_excerpt(about), **detail)
            decision.to_claude(why)

    try:
        raw = client.ask(state, questions, model=model)
    except SystemOneTransient as error:
        failed(f"Jev failed with a transient error: {error}"[:300], transient=True)
        return len(asked)
    response = parse_response(raw, questions)
    if response is None:
        failed("Jev gave no usable answer")
        return 0
    yes, no = options
    for decision, about in asked:
        value = parse_noul(response.answers[decision.id])
        assert value is not None  # `parse_response` checked every answer
        probabilities = {yes: value, no: 1.0 - value}
        choice = max(probabilities, key=probabilities.__getitem__)
        decision.read_jev(choice, probabilities, probabilities[choice],
                          {"model": response.model or model,
                           "question": questions[decision.id],
                           "state": _excerpt(about)},
                          resolved[decision.id])
    return 0


def _excerpt(about: dict[str, str]) -> dict[str, str]:
    """What of a file a Noul sent, which Claude is shown too."""
    return {k: v for k, v in about.items() if k != "question"}


def apply(entries: Sequence[dict[str, object]], decisions: Sequence[Decision]) -> None:
    """Write the standing verdict of each handler decision into the ledger entries of its files.

    What extraction found after a verdict stands: a claim does not undo a failed extraction, and
    no verdict undoes a credential exclusion. A verdict that takes a file from its handler ends the
    retries of a failed extraction. Applying the decisions twice changes nothing more.
    """
    by_path = {str(entry["path"]): entry for entry in entries}
    for decision in decisions:
        if decision.kind != HANDLER:
            continue
        for path in decision.subjects:
            entry = by_path.get(path)
            if entry is None:
                raise LadderBug(f"decision {decision.id} names a file the ledger does not hold")
            entry["decision"] = decision.id
            choice = decision.choice
            if choice is None or choice == RESCAN or is_credential(entry):
                continue
            if choice == EXCLUDE:
                entry.update(state=EXCLUDED, handler=None,
                             reason=f"excluded by a person: {decision.why}")
            elif choice == NEEDS_HANDLER:
                entry.update(state=UNHANDLED, handler=CATCH_ALL,
                             reason=f"a person asks for a handler: {decision.why}")
            elif choice == NONE:
                entry.update(state=UNHANDLED, handler=CATCH_ALL,
                             reason=f"no handler takes it ({decision.actor}: {decision.why})")
            elif entry.get("failed_handler"):
                continue
            else:
                entry.update(state=CLAIMED, handler=choice, reason=None)
            if entry["state"] != CLAIMED:
                entry.pop("failed_handler", None)
            entry["decided_by"] = decision.actor
            if decision.reused:
                entry["reused"] = dict(decision.reused)
            else:
                entry.pop("reused", None)


def last_number(decisions: Sequence[Decision]) -> int:
    """The highest number of a stored decision, or 0. A run that stopped can leave a gap below
    it, so the count of the decisions can be lower."""
    return max((int(d.id.partition("-")[2]) for d in decisions), default=0)


def verify(decisions: Sequence[Decision]) -> None:
    """The gate on the ladder: each decision stands somewhere, and a person sees four kinds.

    A sheet question that an extraction raised stays open until `decide` takes it up."""
    problems: list[str] = []
    for decision in decisions:
        open_question = decision.status == OPEN and decision.kind in (HEADER_ROW, TITLE_ROW)
        if not open_question and decision.status not in (WAITING_CLAUDE, WAITING_PERSON, DECIDED):
            problems.append(f"{decision.id}: no known status ({decision.status!r})")
        if decision.status == WAITING_PERSON and decision.person_kind not in PERSON_KINDS:
            problems.append(
                f"{decision.id}: {decision.person_kind!r} is in the person queue. It holds only "
                f"{', '.join(PERSON_KINDS)}.")
        if decision.status == DECIDED and decision.actor not in ACTORS:
            problems.append(f"{decision.id}: decided by no known actor ({decision.actor!r})")
        if decision.rule and decision.rule not in STANDING_RULES:
            problems.append(f"{decision.id}: settled by unknown standing rule ({decision.rule!r})")
        if decision.reused:
            needed = ("source_job_id", "source_decision_id", "original_actor", "match_kind")
            missing = [k for k in needed if k not in decision.reused]
            if missing:
                problems.append(
                    f"{decision.id}: reused decision is missing provenance field(s) "
                    f"{', '.join(missing)}")
    if problems:
        raise LadderBug("the ladder does not add up:\n  " + "\n  ".join(problems[:20]))
