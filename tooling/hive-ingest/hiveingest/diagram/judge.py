"""The diagram judgments that `decide` puts on the ladder: whether a picture is decoration, and
whether an edge that code or Claude read, or a text that Claude transcribed, is right.

Jev judges from the text of the files only. It never sees a picture.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from itertools import groupby

from hivegen.systemone import SystemOne, SystemOnePermanent

from hiveingest import fingerprints
from hiveingest.diagram.publish import publish
from hiveingest.diagram.resolve import (
    CONTENT_CHOICE,
    DECORATION,
    DECORATION_CHOICE,
    EDGE_OPTIONS,
    HOLDS,
    PICTURE_OPTIONS,
    SECRET_WHY,
    TEXT_OPTIONS,
    TRANSCRIPT,
    WAIT_DECIDE,
    Picture,
    Question,
    _by_code,
)
from hiveingest.diagram.state import DiagramState
from hiveingest.excerpt import STATE_BYTES, bounded
from hiveingest.jobs import JobStore
from hiveingest.ladder import (
    CLAUDE,
    CODE,
    EDGE,
    JEV,
    MODEL,
    PICTURE,
    RULE_WITHHELD_EDGE,
    RULE_WITHHELD_PICTURE,
    TEXT,
    WRONG,
    Decision,
    LadderStopped,
    Thresholds,
    ask_jev_together,
    last_number,
)
from hiveingest.names import shown
from hiveingest.reference import (
    AUTHORITY_RANK,
    MATCH_EXACT,
    ReferenceIndex,
    authority_rank,
)

_SILENT_PICTURE = ("silent", "The texts do not say enough to tell.")
_SILENT_CLAIM = ("silent", "The texts say nothing for or against it.")
_OPTIONS = {EDGE: EDGE_OPTIONS, TEXT: TEXT_OPTIONS}
_PICTURE_INSTRUCTIONS = (
    "Is the picture of this state decoration or content? Judge by its caption, the text around "
    "it and the text in it. You do not see the picture.")
# Questions of one page or picture that go in one request.
_TOGETHER = 20


class _Run:
    def __init__(self, store: JobStore, job_id: str, jev: Callable[[], SystemOne],
                 floors: Thresholds | None, model: str,
                 reference: ReferenceIndex | None = None):
        self.store, self.job_id, self.floors, self.model = store, job_id, floors, model
        self.reference = reference
        self._jev = jev
        self.number = last_number(store.load(job_id).decisions)
        self.asked = self.transient = self.reused = 0

    def decision(self, kind: str, subjects: list[str], options: dict[str, str], ref: str,
                 about: str, view: str) -> Decision:
        self.number += 1
        made = Decision.new(f"d-{self.number:04d}", kind, subjects, options)
        made.ref, made.about = ref, about
        made.view = str(self.store.directory / self.job_id / view) if view else ""
        return made

    def ask(self, state: dict, questions: list[tuple[Decision, str]],
            abstain: tuple[str, str]) -> None:
        try:
            ask_jev_together(self._jev(), bounded(state, STATE_BYTES), questions, self.floors,
                             abstain, model=self.model)
        except SystemOnePermanent as error:
            raise LadderStopped(
                f"Jev refused a question about {shown(questions[0][0].subjects[0])}: {error}. "
                "This is a permanent error, so the run stopped. The decisions made before it "
                "are saved. Correct the Hive Jev key or the request, then run decide again."
            ) from None
        for decision, _ in questions:
            self.asked += any(
                s["actor"] == JEV and s.get("outcome") != "reused" for s in decision.steps
            )
            self.transient += any(s["actor"] == JEV and bool(s.get("transient"))
                                  for s in decision.steps)
            self.store.save_decision(self.job_id, decision)

    def picture(self, picture: Picture) -> None:
        decision = self.decision(
            PICTURE, picture.paths, PICTURE_OPTIONS, picture.sha256,
            f"is the picture {picture.id} decoration or content", picture.view or "")
        evidence = picture.evidence()
        assert evidence is not None, "a picture that no text speaks of does not wait for decide"
        if picture.secret:
            decision.step(CODE, "escalated", why=SECRET_WHY)
            decision.settle_by_rule(RULE_WITHHELD_PICTURE, CONTENT_CHOICE, "not verified")
            self.store.save_decision(self.job_id, decision)
            return
        decision.fingerprints = fingerprints.picture_fingerprints(picture.sha256, picture.dhash)
        decision.step(CODE, "escalated", why="no code rule settles it")
        self.ask(evidence, [(decision, _PICTURE_INSTRUCTIONS)], _SILENT_PICTURE)

    def claims(self, questions: list[Question]) -> None:
        """The edges of one page, or the edges and texts of one transcription."""
        made: list[tuple[Decision, str]] = []
        for question in questions:
            decision = self.decision(question.kind, question.subjects, _OPTIONS[question.kind],
                                     question.ref, question.about, question.view)
            if question.claim is not None:
                decision.claude_claims(HOLDS, question.claim)
            if question.secret:
                decision.step(CODE, "escalated", why=SECRET_WHY)
                if question.claim is None:
                    if question.kind == EDGE:
                        decision.settle_by_rule(RULE_WITHHELD_EDGE, WRONG, "not verified")
                    else:
                        decision.to_claude(SECRET_WHY)
                else:
                    decision.decide(CLAUDE, HOLDS, question.claim)
                self.store.save_decision(self.job_id, decision)
                continue
            decision.fingerprints = fingerprints.diagram_claim_fingerprints(
                question.kind, question.instructions, question.evidence)
            if self.reference is not None:
                match = self.reference.lookup(
                    question.kind, decision.fingerprints,
                    allowed_choices=set(_OPTIONS[question.kind]))
                if match is not None:
                    # Against a live Claude transcription claim, only agreement (`holds`) or a
                    # higher-authority decision (`person`) may settle from the reference.
                    allowed = (
                        question.claim is None
                        or match.entry.choice == HOLDS
                        or match.entry.authority_rank > AUTHORITY_RANK[CLAUDE]
                    )
                    if allowed:
                        decision.settle_from_reference(match)
                        self.reused += 1
                        self.store.save_decision(self.job_id, decision)
                        continue
            made.append((decision, question.instructions))
        for start in range(0, len(made), _TOGETHER):
            self.ask(questions[0].evidence, made[start:start + _TOGETHER], _SILENT_CLAIM)


def reuse_pictures(store: JobStore, job_id: str, pictures: Iterable[Picture],
                   reference: ReferenceIndex) -> int:
    """Settle from the published reference each picture that this job has not answered. A picture
    held from the local register keeps that answer unless the reference outranks it. Returns the
    number settled. The caller holds the lock of the job."""
    job = store.load(job_id)
    state = DiagramState(job.ledger_path.parent)
    held = state.reused()
    answered = {d.ref for d in job.decisions} | {t["sha256"] for t in state.transcriptions()}
    number = last_number(job.decisions)
    settled = 0
    for picture in pictures:
        if picture.secret or picture.sha256 in answered:
            continue
        fps = fingerprints.picture_fingerprints(picture.sha256, picture.dhash)
        match = reference.lookup(PICTURE, fps, allowed_choices=set(PICTURE_OPTIONS))
        if match is None:
            continue
        earlier = held.get(picture.sha256)
        leaves_out = match.entry.choice == DECORATION_CHOICE
        code = replace(picture)
        if _by_code(code) and (
            earlier is None
            or (earlier.get("outcome") == DECORATION) == leaves_out
            or (code.state == DECORATION) != leaves_out
        ):
            continue
        if earlier and (
            match.match_kind != MATCH_EXACT
            or authority_rank(str(earlier.get("actor", ""))) > match.entry.authority_rank
            or (earlier.get("outcome") == TRANSCRIPT and match.entry.choice == CONTENT_CHOICE)
        ):
            continue
        number += 1
        decision = Decision.new(f"d-{number:04d}", PICTURE, picture.paths, PICTURE_OPTIONS)
        decision.ref = picture.sha256
        decision.about = f"is the picture {picture.id} decoration or content"
        decision.view = str(store.directory / job_id / picture.view) if picture.view else ""
        decision.fingerprints = fps
        decision.settle_from_reference(match)
        store.save_decision(job_id, decision)
        settled += 1
    return settled


def judge(store: JobStore, job_id: str, jev: Callable[[], SystemOne],
          floors: Thresholds | None = None,
          *, model: str = MODEL,
          reference: ReferenceIndex | None = None) -> dict[str, int]:
    """Ask every open diagram question of a job. The caller holds the lock of the job.

    Each decision is saved as it is made, so a run that stops resumes where it was.
    """
    resolved = publish(store, job_id)
    if resolved is None:
        return {"jev_asked": 0, "jev_transient_errors": 0, "reused": 0}
    reused = 0
    if reference is not None:
        reused = reuse_pictures(store, job_id, resolved.pictures.values(), reference)
        resolved = publish(store, job_id)
        assert resolved is not None
    run = _Run(store, job_id, jev, floors, model, reference=reference)
    run.reused = reused
    try:
        for picture in resolved.pictures.values():
            if (picture.state == WAIT_DECIDE and picture.decision is None
                    and picture.transcription is None):
                run.picture(picture)
        resolved = publish(store, job_id)
        assert resolved is not None
        for _, group in groupby(resolved.questions, key=lambda q: q.group):
            run.claims(list(group))
    finally:
        publish(store, job_id)
    return {"jev_asked": run.asked, "jev_transient_errors": run.transient, "reused": run.reused}
