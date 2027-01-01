"""Regression and unit tests for per-kind Jev calibration, keep-only boilerplate, text safety,
model refusal, and replay-calibrate. Every fixture here is synthetic; no test calls a network."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hive.gen.systemone import VALIDATED_MODEL_ID, SystemOneTransient
from hive.ingest import queues
from hive.ingest.bloat import judge as bloat_judge
from hive.ingest.cli import main
from hive.ingest.diagram.resolve import EDGE_OPTIONS, TEXT_OPTIONS
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    BLOAT,
    CALIBRATION,
    CLAUDE,
    CODE,
    CONTENT_CHOICE,
    DECIDED,
    DECORATION_CHOICE,
    DUPLICATE,
    EDGE,
    EXCLUDE,
    HANDLER,
    HEADER_ROW,
    HOLDS,
    JEV,
    JEV_KINDS,
    KEEP,
    MODEL,
    NEW_CONCEPT,
    PERSON,
    PICTURE,
    PLACEMENT,
    REMOVE,
    RULE_BLOAT_SAFE_KEEP,
    RULE_TEXT_JEV_DOUBT,
    TEXT,
    TITLE_ROW,
    WAITING_CLAUDE,
    WRONG,
    Decision,
    LadderError,
    Thresholds,
    ask_jev_nouls,
    ask_jev_together,
    require_calibrated_model,
    resolve_floors,
)
from hive.ingest.placement.place import place_record
from hive.ingest.placement.state import check_duplicate
from hive.ingest.replay import ReplayError, replay_calibrate
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from tests.ingest import builders as b
from tests.ingest.test_bloat import LEGAL, PROSE, SIGN_OFF, Nouls, removed, single, text_of

SILENT = ("silent", "The texts say nothing for or against it.")


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "jobs")


# -- Boilerplate keep-only protection -------------------------------------------------------------

@pytest.mark.parametrize("remove_prob", [0.95, 0.99, 1.00])
def test_boilerplate_jev_remove_at_high_probability_removes_nothing(
        store: JobStore, tmp_path: Path, remove_prob: float):
    job = single(store, tmp_path, PROSE, LEGAL, SIGN_OFF)
    keep_prob = round(1.0 - remove_prob, 6)
    jev = Nouls(lambda _: keep_prob)
    summary = decide(store, job, jev)
    assert removed(store, job) == []
    text = text_of(store, job)
    assert PROSE in text and LEGAL in text and SIGN_OFF in text
    assert queues.pending(store, job)["decisions"] == []
    assert queues.person_queue(store, job)["count"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_BLOAT_SAFE_KEEP] == 2
    for decision in store.load(job).decisions:
        assert (decision.kind, decision.status, decision.actor, decision.choice, decision.rule) == (
            BLOAT, DECIDED, CODE, KEEP, RULE_BLOAT_SAFE_KEEP)
        jev_step = next(s for s in decision.steps if s["actor"] == JEV)
        assert jev_step["answer"] == REMOVE
        assert jev_step["probabilities"][REMOVE] == pytest.approx(remove_prob)
        assert jev_step["outcome"] == "leaned"


def test_boilerplate_jev_keep_at_act_floor_settles_by_jev(store: JobStore, tmp_path: Path):
    job = single(store, tmp_path, LEGAL)
    decide(store, job, Nouls(lambda _: 0.95))
    assert LEGAL in text_of(store, job) and removed(store, job) == []
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice, decision.rule) == (JEV, KEEP, "")


def test_boilerplate_jev_unsure_keep_settles_safe_keep(store: JobStore, tmp_path: Path):
    job = single(store, tmp_path, LEGAL)
    decide(store, job, Nouls(lambda _: 0.85))
    assert LEGAL in text_of(store, job) and removed(store, job) == []
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice, decision.rule) == (CODE, KEEP, RULE_BLOAT_SAFE_KEEP)
    jev_step = next(s for s in decision.steps if s["actor"] == JEV)
    assert jev_step["answer"] == KEEP
    assert jev_step["probabilities"][KEEP] == pytest.approx(0.85)


@pytest.mark.parametrize("keep_prob", [0.01, 0.0])
def test_ask_jev_nouls_alone_allowlist_blocks_remove_at_99_and_100(keep_prob: float):
    decision = Decision.new("d-0001", BLOAT, ["doc.pdf"], bloat_judge.OPTIONS)
    about = {"question": bloat_judge.QUESTION, "passage": LEGAL, "section": "Overview"}
    floors = Thresholds(act=0.93, lean=0.80, alone=(KEEP,))
    ask_jev_nouls(Nouls(lambda _: keep_prob), bloat_judge.CONTEXT, [(decision, about)],
                  bloat_judge.CRITERIA, (KEEP, REMOVE), floors)
    assert decision.status == WAITING_CLAUDE
    assert decision.actor is None and decision.choice is None
    step = decision.steps[-1]
    assert step["actor"] == JEV and step["outcome"] == "leaned" and step["answer"] == REMOVE
    assert step["probabilities"][REMOVE] == pytest.approx(1.0 - keep_prob)


def test_choice_ask_jev_alone_allowlist_blocks_disallowed_answer_at_99():
    decision = Decision.new("d-0001", HANDLER, ["sheet.xlsx"],
                            {"table": "table", "mapping": "mapping", "none": "none"})
    floors = Thresholds(act=0.90, lean=0.80, alone=("table",))
    decision.ask_jev(b.FakeJev(lambda state: ("mapping", 0.99)),
                     {"path": "sheet.xlsx"}, "Pick handler.", floors)
    assert decision.status == WAITING_CLAUDE
    assert decision.actor is None and decision.choice is None
    step = decision.steps[-1]
    assert step["actor"] == JEV and step["outcome"] == "leaned" and step["answer"] == "mapping"


# -- Text checks: Jev may never settle "wrong" alone ----------------------------------------------

@pytest.mark.parametrize("wrong_prob", [0.99, 1.00])
def test_text_check_unclaimed_jev_wrong_at_99_and_100_never_rejects(wrong_prob: float):
    decision = Decision.new("d-0001", TEXT, ["screen.png"], dict(TEXT_OPTIONS))
    jev = b.BatchJev(lambda q, s: (WRONG, wrong_prob))
    ask_jev_together(jev, {"picture": "screen.png"}, [(decision, "Does label 'Save' hold?")],
                     None, SILENT)
    assert decision.status == WAITING_CLAUDE
    assert decision.actor is None and decision.choice is None
    assert decision.choice != WRONG
    step = decision.steps[-1]
    assert step["actor"] == JEV and step["outcome"] == "leaned" and step["answer"] == WRONG


@pytest.mark.parametrize("wrong_prob", [0.99, 1.00])
def test_text_check_claimed_jev_wrong_at_99_and_100_keeps_text(wrong_prob: float):
    decision = Decision.new("d-0001", TEXT, ["screen.png"], dict(TEXT_OPTIONS))
    decision.claude_claims(HOLDS, "read from screenshot")
    jev = b.BatchJev(lambda q, s: (WRONG, wrong_prob))
    ask_jev_together(jev, {"picture": "screen.png"}, [(decision, "Does label 'Save' hold?")],
                     None, SILENT)
    assert (decision.status, decision.actor, decision.choice, decision.rule) == (
        DECIDED, CODE, HOLDS, RULE_TEXT_JEV_DOUBT)


def test_text_check_jev_holds_at_act_floor_settles_holds():
    decision = Decision.new("d-0001", TEXT, ["screen.png"], dict(TEXT_OPTIONS))
    jev = b.BatchJev(lambda q, s: (HOLDS, 0.99))
    ask_jev_together(jev, {"picture": "screen.png"}, [(decision, "Does label 'Save' hold?")],
                     None, SILENT)
    assert (decision.status, decision.actor, decision.choice) == (DECIDED, JEV, HOLDS)


def test_forbidding_unsafe_bloat_or_text_allowlist():
    with pytest.raises(LadderError, match="remove"):
        resolve_floors(BLOAT, VALIDATED_MODEL_ID,
                       Thresholds(act=0.93, lean=0.80, alone=(KEEP, REMOVE)))
    with pytest.raises(LadderError, match="wrong"):
        resolve_floors(TEXT, VALIDATED_MODEL_ID,
                       Thresholds(act=0.93, lean=0.80, alone=(HOLDS, WRONG)))
    for model_id, kinds in CALIBRATION.items():
        if BLOAT in kinds:
            assert kinds[BLOAT].alone == (KEEP,), model_id
        if TEXT in kinds:
            assert kinds[TEXT].alone is not None and WRONG not in kinds[TEXT].alone, model_id


# -- Unknown model and floating alias refusal -----------------------------------------------------

@pytest.mark.parametrize("bad_model", [
    "jev-9.99.0", "uncalibrated-model", "jev-latest", "latest", "jev:latest", "", "  ",
    " jev-1.13.0 ",
])
def test_unknown_or_floating_model_is_refused(store: JobStore, tmp_path: Path, bad_model: str):
    with pytest.raises(LadderError):
        require_calibrated_model(bad_model)
    root = tmp_path / "folder"
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scan_folder(root, store)["job"]
    with pytest.raises(LadderError):
        decide(store, job, b.no_jev, model=bad_model)


def test_unknown_model_via_cli_is_refused(store: JobStore, tmp_path: Path, capsys):
    root = tmp_path / "folder"
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scan_folder(root, store)["job"]
    assert main(["--jobs-dir", str(store.directory), "decide", job,
                 "--model", "jev-9.99.0"]) == 1
    assert "calibration" in capsys.readouterr().err.lower()

    assert main(["--jobs-dir", str(store.directory), "decide", job, "--model", "jev-latest"]) == 1
    assert "floating alias" in capsys.readouterr().err.lower()


def test_place_record_refuses_unknown_model(store: JobStore, tmp_path: Path):
    root = tmp_path / "folder"
    b.write(root / "a.txt", "Synthetic note.")
    job = scan_folder(root, store)["job"]
    with pytest.raises(LadderError, match="calibration"):
        place_record(store, job, str(tmp_path / "corpus"), "acme", ["acme/doc/x@v1#p1"],
                     b.no_jev, model="jev-9.99.0")


@pytest.mark.parametrize("missing", JEV_KINDS)
def test_model_missing_one_kind_is_refused_before_jev_and_any_decision(
        store: JobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str):
    partial = {k: v for k, v in CALIBRATION[MODEL].items() if k != missing}
    monkeypatch.setitem(CALIBRATION, "jev-test-1", partial)
    root = tmp_path / "folder"
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    b.write(root / "tool.exe", "MZ")
    job = scan_folder(root, store)["job"]
    with pytest.raises(LadderError, match=missing):
        decide(store, job, b.no_jev, model="jev-test-1")
    with pytest.raises(LadderError, match=missing):
        place_record(store, job, str(tmp_path / "corpus"), "acme", ["acme/doc/x@v1#p1"],
                     b.no_jev, model="jev-test-1")
    assert store.load(job).decisions == []


# -- Default model and jev-1.13.0 parity ----------------------------------------------------------

def test_default_model_and_113_calibration_reproduce_baseline():
    assert MODEL == VALIDATED_MODEL_ID == "jev-1.13.0"
    entry = CALIBRATION["jev-1.13.0"]
    assert set(entry) == set(JEV_KINDS)
    for kind in JEV_KINDS:
        assert (entry[kind].act, entry[kind].lean) == (0.93, 0.80)
    assert entry[BLOAT].alone == (KEEP,)
    assert entry[TEXT].alone == (HOLDS,)
    assert entry[EDGE].alone == (HOLDS,)
    assert entry[PICTURE].alone == (DECORATION_CHOICE, CONTENT_CHOICE)

    # Handler at 0.93 settles by Jev; at 0.85 leans; at 0.70 abstains.
    for prob, expected_status, expected_actor, expected_outcome in (
        (0.93, DECIDED, JEV, "decided"),
        (0.85, WAITING_CLAUDE, None, "leaned"),
        (0.70, WAITING_CLAUDE, None, "abstained"),
    ):
        d = Decision.new("d-0001", HANDLER, ["a.xlsx"],
                         {"table": "t", "mapping": "m", "none": "n"})
        d.ask_jev(b.FakeJev(lambda s, p=prob: ("table", p)), {"path": "a.xlsx"}, "Pick.", None)
        assert (d.status, d.actor, d.steps[-1]["outcome"]) == (
            expected_status, expected_actor, expected_outcome)

    # Header-row, title-row, placement settle at 0.93.
    for kind, opts, pick in (
        (HEADER_ROW, {"columns": "c", "none": "n"}, "columns"),
        (TITLE_ROW, {"title": "t", "field": "f"}, "title"),
        (PLACEMENT, {"acme/widget": "w", "new concept": "n", "duplicate, skip": "d"},
         "acme/widget"),
    ):
        d = Decision.new("d-0002", kind, ["a.xlsx"], opts)
        d.ask_jev(b.FakeJev(lambda s, c=pick: (c, 0.94)), {"path": "a.xlsx"}, "Pick.", None)
        assert (d.status, d.actor, d.choice) == (DECIDED, JEV, pick)

    # Picture settles both decoration and content at 0.93; edge settles holds at 0.93 only.
    for pick in (DECORATION_CHOICE, CONTENT_CHOICE):
        d = Decision.new("d-0003", PICTURE, ["p.png"],
                         {DECORATION_CHOICE: "d", CONTENT_CHOICE: "c"})
        ask_jev_together(b.BatchJev(lambda q, s, c=pick: (c, 0.94)),
                         {"picture": "p.png"}, [(d, "Pic?")], None, SILENT)
        assert (d.status, d.actor, d.choice) == (DECIDED, JEV, pick)
    edge_d = Decision.new("d-0004", EDGE, ["d.vsdx"], dict(EDGE_OPTIONS))
    ask_jev_together(b.BatchJev(lambda q, s: (HOLDS, 0.94)),
                     {"file": "d.vsdx"}, [(edge_d, "Edge?")], None, SILENT)
    assert (edge_d.status, edge_d.actor, edge_d.choice) == (DECIDED, JEV, HOLDS)


# -- Replay calibration tool ----------------------------------------------------------------------

def _synthetic_decisions_file(path: Path) -> Path:
    records: list[dict[str, Any]] = []
    # 40 bloat decisions: 30 keep (5 person, 25 claude), 10 remove (claude)
    for i in range(1, 41):
        is_keep = i <= 30
        actor = PERSON if i <= 5 else CLAUDE
        passage = f"Synthetic passage marker BLOAT_TEXT_{i:03d} about widget scheduling."
        records.append({
            "id": f"d-{i:04d}",
            "kind": BLOAT,
            "subjects": [f"doc-{i}.pdf"],
            "options": bloat_judge.OPTIONS,
            "status": DECIDED,
            "actor": actor,
            "choice": KEEP if is_keep else REMOVE,
            "steps": [{
                "actor": JEV,
                "outcome": "leaned",
                "state": {"document": f"doc-{i}", "section": "Overview", "passage": passage,
                          "before": "", "after": ""},
                "question": {
                    "type": "noul",
                    "instructions": {"question": bloat_judge.QUESTION, "passage": passage,
                                     "section": "Overview", "document": f"doc-{i}",
                                     "before": "", "after": ""},
                    "criteria": {"true": bloat_judge.CRITERIA[0],
                                 "false": bloat_judge.CRITERIA[1]},
                },
            }],
        })
    # 5 handler decisions (too few -> insufficient_data)
    for i in range(1, 6):
        records.append({
            "id": f"d-h{i:03d}",
            "kind": HANDLER,
            "subjects": [f"sheet-{i}.xlsx"],
            "options": {"table": "t", "mapping": "m", "none": "n"},
            "status": DECIDED,
            "actor": CLAUDE,
            "choice": "table",
            "steps": [{
                "actor": JEV,
                "outcome": "leaned",
                "state": {"path": f"sheet-{i}.xlsx", "format": "xlsx",
                          "sheets": [f"Sheet {i}"], "first_rows": [["A", "B"]]},
                "question": {
                    "type": "choice",
                    "instructions": "Which handler?",
                    "criteria": {"table": "t", "mapping": "m", "none": "n"},
                },
            }],
        })
    # 40 text decisions (all holds; 4 person, 36 claude)
    for i in range(1, 41):
        records.append({
            "id": f"d-t{i:03d}",
            "kind": TEXT,
            "subjects": ["screen.png"],
            "options": dict(TEXT_OPTIONS),
            "status": DECIDED,
            "actor": PERSON if i <= 4 else CLAUDE,
            "choice": HOLDS,
            "steps": [{
                "actor": JEV,
                "outcome": "leaned",
                "state": {"picture": "screen.png", "read_by_ocr": ["Save", "Cancel"]},
                "question": {
                    "type": "choice",
                    "instructions": f"Does label 'Label_{i}' hold?",
                    "criteria": {**TEXT_OPTIONS, "silent": "Cannot tell."},
                },
            }],
        })
    # Decisions that must NOT be selected: jev-decided, credential subject, credential text
    records.append({
        "id": "d-jev1",
        "kind": HANDLER,
        "subjects": ["auto.xlsx"],
        "options": {"table": "t", "none": "n"},
        "status": DECIDED,
        "actor": JEV,
        "choice": "table",
        "steps": [{
            "actor": JEV, "outcome": "decided",
            "state": {"path": "auto.xlsx"},
            "question": {"type": "choice", "instructions": "Which?",
                         "criteria": {"table": "t", "none": "n"}},
        }],
    })
    records.append({
        "id": "d-cred1",
        "kind": BLOAT,
        "subjects": ["passwords.pdf"],
        "options": bloat_judge.OPTIONS,
        "status": DECIDED,
        "actor": CLAUDE,
        "choice": KEEP,
        "steps": [{
            "actor": JEV, "outcome": "leaned",
            "state": {"passage": "Synthetic text"},
            "question": {
                "type": "noul",
                "instructions": {"question": bloat_judge.QUESTION, "passage": "Synthetic text"},
                "criteria": {"true": "t", "false": "f"},
            },
        }],
    })
    records.append({
        "id": "d-cred2",
        "kind": BLOAT,
        "subjects": ["normal.pdf"],
        "options": bloat_judge.OPTIONS,
        "status": DECIDED,
        "actor": CLAUDE,
        "choice": KEEP,
        "steps": [{
            "actor": JEV, "outcome": "leaned",
            "state": {"passage": "-----BEGIN PRIVATE KEY-----"},
            "question": {
                "type": "noul",
                "instructions": {"question": bloat_judge.QUESTION,
                                 "passage": "-----BEGIN PRIVATE KEY-----"},
                "criteria": {"true": "t", "false": "f"},
            },
        }],
    })
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class _ReplayFakeJev:
    def __init__(self, *, tokens_per_call: int = 1000, fail_once: bool = False):
        self.calls = 0
        self.tokens_per_call = tokens_per_call
        self.fail_once = fail_once
        self.sent_ids: list[str] = []

    def __call__(self):
        return self

    def ask(self, state: Any, questions: dict[str, dict], *, model: str) -> dict:
        self.calls += 1
        if self.fail_once and self.calls == 1:
            raise SystemOneTransient("429")
        answers: dict[str, dict] = {}
        for qid, q in questions.items():
            self.sent_ids.append(qid)
            if q["type"] == "noul":
                passage = q["instructions"]["passage"]
                # Person items d-0001..d-0005 get remove @ 0.96 (1.14-style hazard!)
                # Claude keeps d-0006..d-0030 get keep @ 0.95; Claude removes get remove @ 0.96.
                num = int(passage.split("BLOAT_TEXT_")[1][:3])
                if 6 <= num <= 30:
                    answers[qid] = {"type": "noul", "noul": 0.95}
                else:
                    answers[qid] = {"type": "noul", "noul": 0.04}
            else:
                opts = list(q["criteria"])
                if "table" in opts:
                    probs = {o: (0.94 if o == "table" else 0.03) for o in opts}
                    answers[qid] = {"type": "choice", "choice": "table",
                                    "probabilities": probs, "confidence": 0.94}
                else:
                    # Text: half holds @ 0.96, half wrong @ 0.96
                    idx = int(qid.split("t")[1])
                    pick = HOLDS if idx % 2 == 0 else WRONG
                    probs = {o: (0.96 if o == pick else 0.02) for o in opts}
                    answers[qid] = {"type": "choice", "choice": pick,
                                    "probabilities": probs, "confidence": 0.96}
        return {"model": model, "answers": answers,
                "usage": {"input_tokens": self.tokens_per_call}}


def test_replay_calibrate_measures_caches_proposes_and_hides_passage_text(tmp_path: Path):
    decisions = _synthetic_decisions_file(tmp_path / "decisions.jsonl")
    out = tmp_path / "out" / "report.json"
    cache = tmp_path / "out" / "cache.jsonl"
    fake = _ReplayFakeJev()

    summary = replay_calibrate(
        decisions, "jev-1.14.0", out, fake,
        cache_path=cache, max_spend=5.0,
    )
    assert fake.calls > 0
    assert summary["cap_reached"] is False
    assert summary["skipped_credentials"] == {BLOAT: 2}
    # Bloat has 40 measured, keep-only allowlist hits 100% precision on keep @ 0.95 (0 person errors)
    assert summary["proposed_calibration"][BLOAT]["alone"] == [KEEP]
    assert summary["proposed_calibration"][BLOAT]["act"] <= 0.95
    # Text has 40 measured, holds-only allowlist hits 100% precision on holds (0 person errors)
    assert summary["proposed_calibration"][TEXT]["alone"] == [HOLDS]
    # Handler only had 5 items -> omitted from proposed calibration
    assert HANDLER not in summary["proposed_calibration"]
    assert summary["kinds"][HANDLER]["proposal_status"] == "insufficient_data"

    # Privacy: zero passage text in stdout summary, output JSON, or cache file.
    for blob in (json.dumps(summary), out.read_text(encoding="utf-8"),
                 cache.read_text(encoding="utf-8")):
        assert "BLOAT_TEXT_" not in blob
        assert "PRIVATE KEY" not in blob

    # Second run hits cache completely and makes 0 Jev calls.
    calls_before = fake.calls
    summary2 = replay_calibrate(
        decisions, "jev-1.14.0", out, fake,
        cache_path=cache, max_spend=5.0,
    )
    assert fake.calls == calls_before
    assert summary2["usage"]["cache_hits"] == summary["usage"]["selected_items"]
    assert summary2["usage"]["requests_sent"] == 0
    assert summary2["proposed_calibration"] == summary["proposed_calibration"]


def test_replay_measures_against_the_answer_of_claude_or_a_person(tmp_path: Path):
    ruled = Decision.new("d-0001", PICTURE, ["p.png"],
                         {DECORATION_CHOICE: "d", CONTENT_CHOICE: "c"})
    ask_jev_together(b.BatchJev(lambda q, s: (DECORATION_CHOICE, 0.85)),
                     {"picture": "p.png"}, [(ruled, "Pic?")], None, SILENT)
    ruled.claude_answers(CONTENT_CHOICE, "it shows a screen")

    unhandled = Decision.new("d-0002", HANDLER, ["a.xlsx"], {"table": "t", "none": "n"})
    unhandled.ask_jev(b.FakeJev(lambda s: ("none", 0.99)), {"path": "a.xlsx"}, "Pick.")
    unhandled.person_answers(EXCLUDE, "not part of the product")

    excluded = Decision.new("d-0003", PLACEMENT, ["a.txt"],
                            {"acme/widget": "w", NEW_CONCEPT: "n", DUPLICATE: "s"})
    excluded.ask_jev(b.FakeJev(lambda s: (DUPLICATE, 0.99)), {"element": "x"}, "Place.")
    excluded.placement = {"missing": ["GADGET_ID"]}
    check_duplicate(excluded)
    excluded.person_answers(EXCLUDE, "not part of the product")

    path = tmp_path / "decisions.jsonl"
    path.write_text("".join(json.dumps(d.record()) + "\n"
                            for d in (ruled, unhandled, excluded)), encoding="utf-8")
    candidate = b.BatchJev(lambda q, s: (
        DECORATION_CHOICE if DECORATION_CHOICE in q["criteria"] else "none", 0.96))
    replay_calibrate(path, "jev-1.14.0", tmp_path / "report.json", candidate)
    kinds = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["kinds"]

    assert (kinds[PICTURE]["claude_total"], kinds[PICTURE]["top1"]["claude_agree"]) == (1, 0)
    assert kinds[PICTURE]["floors"]["0.95"]["alone_allowed"]["disagree"] == 1
    assert (kinds[HANDLER]["person_total"], kinds[HANDLER]["top1"]["person_agree"]) == (1, 1)
    assert kinds[PLACEMENT]["selected"] == 0


@pytest.mark.parametrize(("agreeing", "disagreeing", "status", "alone", "act_bound"), [
    (19, 0, "insufficient_data", None, None),
    # 0.8389 is the 95% Wilson lower bound of 20 successes in 20 trials.
    (20, 0, "calibrated", ["document", "mapping", "table", "diagram", "api", "xml-schema",
                           "dbobject", "none"], 0.8389),
    (20, 1, "no_safe_floor", [], None),
])
def test_replay_proposes_a_floor_only_from_twenty_decided_answers(
        tmp_path: Path, agreeing: int, disagreeing: int, status: str,
        alone: list[str] | None, act_bound: float | None):
    records = []
    for number in range(agreeing + disagreeing):
        decision = Decision.new(f"d-{number:04d}", HANDLER, [f"{number}.xlsx"],
                                {"table": "t", "mapping": "m", "none": "n"})
        decision.ask_jev(b.FakeJev(lambda s: ("table", 0.5)), {"path": f"{number}.xlsx"}, "Pick.")
        decision.claude_answers("table" if number < agreeing else "mapping", "read the sheet")
        records.append(decision.record())
    path = tmp_path / "decisions.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    summary = replay_calibrate(path, "jev-1.14.0", tmp_path / "report.json",
                               b.BatchJev(lambda q, s: ("table", 0.96)))

    handler = summary["kinds"][HANDLER]
    assert handler["proposal_status"] == status
    entry = summary["proposed_calibration"].get(HANDLER)
    assert (entry and entry["alone"]) == alone
    bounds = handler["precision_lower_95"]
    assert (bounds and bounds["act"]) == act_bound


def test_replay_calibrate_respects_spend_cap_and_item_cap(tmp_path: Path):
    decisions = _synthetic_decisions_file(tmp_path / "decisions.jsonl")
    # Tiny spend cap stops before finishing all batches.
    fake = _ReplayFakeJev(tokens_per_call=500_000)
    summary = replay_calibrate(
        decisions, "jev-1.14.0", tmp_path / "cap.json", fake,
        cache_path=tmp_path / "cap.cache.jsonl",
        max_spend=0.01,
    )
    assert summary["cap_reached"] is True
    assert summary["stopped_reason"] == "spend_cap_reached"
    assert fake.calls <= 1

    # Item cap limits selected items and prioritizes person items.
    fake2 = _ReplayFakeJev()
    summary_items = replay_calibrate(
        decisions, "jev-1.14.0", tmp_path / "items.json", fake2,
        cache_path=tmp_path / "items.cache.jsonl",
        max_items_per_kind=6,
    )
    assert summary_items["kinds"][BLOAT]["selected"] == 6
    report = json.loads((tmp_path / "items.json").read_text(encoding="utf-8"))
    assert report["kinds"][BLOAT]["selected"] == 6
    assert report["kinds"][BLOAT]["person_total"] == 5  # all 5 person items selected first


def test_replay_calibrate_refuses_floating_alias(tmp_path: Path, capsys):
    decisions = _synthetic_decisions_file(tmp_path / "decisions.jsonl")
    with pytest.raises(ReplayError, match="floating alias"):
        replay_calibrate(decisions, "jev-latest", tmp_path / "out.json", b.no_jev)
    assert main(["replay-calibrate", str(decisions), "--model", "jev-latest",
                 "--out", str(tmp_path / "out.json")]) == 1
    assert "floating alias" in capsys.readouterr().err.lower()
