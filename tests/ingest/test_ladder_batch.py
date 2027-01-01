"""The two moves of the ladder that diagrams need: one Jev request for several questions, in
which one answer means that Jev cannot tell, and a Jev check of what Claude already said."""
import pytest

from hive.gen.systemone import SystemOnePermanent, SystemOneTransient
from hive.ingest.ladder import (
    CLAUDE,
    CODE,
    DECIDED,
    DISAGREEMENT,
    EDGE,
    JEV,
    RULE_EDGE_DOUBTED,
    WAITING_CLAUDE,
    WAITING_PERSON,
    Decision,
    Thresholds,
    ask_jev_together,
)
from tests.ingest import builders as b

FLOORS = Thresholds(act=0.9, lean=0.6, alone=("holds",))
OPTIONS = {"holds": "The evidence supports it.", "wrong": "The evidence contradicts it."}
SILENT = ("silent", "The evidence does not say.")


def edge(number: int = 1) -> Decision:
    return Decision.new(f"d-{number:04d}", EDGE, [f"r#e{number}"], dict(OPTIONS))


def ask(decisions, jev):
    questions = [(d, f"Is edge {d.subjects[0]} right?") for d in decisions]
    ask_jev_together(jev, {"evidence": "text"}, questions, FLOORS, SILENT)


@pytest.mark.parametrize(("answer", "status", "actor", "leaned"), [
    (("holds", 0.95), DECIDED, JEV, None),
    (("holds", 0.7), WAITING_CLAUDE, None, "holds"),
    # Jev never rejects alone, and takes no side when it cannot tell.
    (("wrong", 0.97), WAITING_CLAUDE, None, "wrong"),
    (("silent", 0.99), WAITING_CLAUDE, None, None),
    (("holds", 0.4), WAITING_CLAUDE, None, None),
])
def test_each_question_of_one_request_goes_its_own_way(answer, status, actor, leaned):
    jev = b.BatchJev(lambda question, state: answer)
    first, second = edge(1), edge(2)
    ask([first, second], jev)
    assert len(jev.asked) == 1 and list(jev.asked[0][1]) == ["d-0001", "d-0002"]
    for decision in (first, second):
        assert (decision.status, decision.actor) == (status, actor)
        side = decision.jev_side()
        assert (side and side["answer"]) == leaned


@pytest.mark.parametrize(("answer", "status", "actor"), [
    (("holds", 0.95), DECIDED, JEV),
    (("holds", 0.7), DECIDED, CLAUDE),
    (("silent", 0.99), DECIDED, CLAUDE),
    (("wrong", 0.5), DECIDED, CLAUDE),
    (("wrong", 0.7), DECIDED, CODE),
    (("wrong", 0.99), DECIDED, CODE),
])
def test_what_claude_said_stands_unless_jev_takes_the_other_side(answer, status, actor):
    decision = edge()
    decision.claude_claims("holds", "read from the picture")
    ask([decision], b.BatchJev(lambda question, state: answer))
    assert (decision.status, decision.actor) == (status, actor)
    if actor == CODE:
        assert decision.choice == "holds" and decision.rule == RULE_EDGE_DOUBTED


def test_a_side_of_jev_that_no_standing_rule_covers_goes_to_a_person():
    decision = edge()
    decision.claude_claims("wrong", "the arrow is a legend")
    ask([decision], b.BatchJev(lambda question, state: ("holds", 0.7)))
    assert (decision.status, decision.actor, decision.rule) == (WAITING_PERSON, None, "")
    assert decision.person_kind == DISAGREEMENT
    assert decision.person_options == ["holds", "wrong"]


def test_a_transient_error_leaves_a_claim_standing_and_a_question_to_claude():
    claimed, open_ = edge(1), edge(2)
    claimed.claude_claims("holds", "read")
    ask([claimed, open_], b.BatchJev(lambda q, s: SystemOneTransient("429")))
    assert (claimed.status, claimed.actor) == (DECIDED, CLAUDE)
    assert open_.status == WAITING_CLAUDE


def test_a_permanent_error_changes_nothing():
    decision = edge()
    with pytest.raises(SystemOnePermanent):
        ask([decision], b.BatchJev(lambda q, s: SystemOnePermanent("401")))
    assert decision.steps == []


def test_claude_disputing_what_jev_decided_goes_to_a_person():
    decision = edge()
    ask([decision], b.BatchJev(lambda q, s: ("holds", 0.95)))
    decision.claude_disputes("wrong", "the picture shows no such line")
    assert (decision.status, decision.person_kind) == (WAITING_PERSON, DISAGREEMENT)
