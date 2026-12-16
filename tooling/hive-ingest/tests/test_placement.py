"""Placement: where an element of a record belongs in the corpus. Code finds the candidate cards,
Jev picks, Claude writes the change, and a change that contradicts a card goes to a person. Every
card and row here is invented, and Jev is a fake: no test reaches a network."""
import json
import shutil
from pathlib import Path

import pytest
from hivegen.corrections import correction_to_record
from hivegen.systemone import SystemOnePermanent, SystemOneTransient, json_bytes

from hiveingest import queues
from hiveingest.cli import main
from hiveingest.jobs import JobStore
from hiveingest.ladder import (
    WAITING_CLAUDE,
    LadderError,
    LadderStopped,
    Thresholds,
)
from hiveingest.placement import candidates, identifiers
from hiveingest.placement import state as placement_state
from hiveingest.placement.changes import pending_changes, write_changes
from hiveingest.placement.corpus import PlacementError
from hiveingest.placement.place import PLACEMENT_STATE_BYTES, place_record
from hiveingest.reference import build_reference
from hiveingest.replay import replay_calibrate
from hiveingest.summary import coverage
from tests import builders as b
from tests import corpusbuild as c
from tests.test_server import drive

NEW, DUPLICATE = "new concept", "duplicate, skip"
FILL, EXTEND, CORRECT = "fill a gap", "extend", "correct"
# Words that no card of the synthetic corpus holds.
STRANGER = ["Qux", "ZZ_QUX", "ZZ_QUXOUT", "QuxBroker", "Qq"]
FULL = ["Vendor queue", "VENDORS_IN_Q", "", "StoreVendorBatch", "None"]


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def root(tmp_path):
    return c.corpus(tmp_path / "corpus")


def job_of(store, tmp_path, *rows, **more) -> str:
    return c.table_record(store, tmp_path / "folder", list(rows) or [c.VENDOR, c.GEAR], **more)


def sure(vendor: str = c.VENDOR_CARD, other: str = NEW, probability: float = 0.99):
    """A Jev that places the vendor row on the vendor card and every other row elsewhere."""
    def reply(state):
        named = "VENDORS_IN_Q" in json.dumps(state["element"])
        return (vendor if named else other), probability
    return b.FakeJev(reply)


def place(store, job, root, jev, *elements, scope: str = "acme") -> dict:
    return place_record(store, job, str(root), scope, list(elements) or [c.row(1), c.row(2)], jev)


def decision_of(store, job, element: str):
    (found,) = [d for d in store.load(job).decisions if d.ref == element]
    return found


def everything_written(store, job) -> str:
    directory = store.directory / job
    files = [directory / "placements.jsonl", directory / "decisions.jsonl",
             *sorted((directory / "queue").glob("*.md"))]
    return "".join(f.read_text(encoding="utf-8") for f in files if f.is_file())


# -- code finds the candidates, Jev picks --------------------------------------------------------

def test_a_row_that_no_client_card_holds_is_a_gap_and_a_held_row_names_its_card(
        store, tmp_path, root):
    job = job_of(store, tmp_path)

    summary = place(store, job, root, sure())

    assert summary["elements"] == 2
    assert summary["holding"] == {"gap": 1, "held": 1, "unknown": 0}
    held = c.placements(store, job)
    assert (held[c.row(1)]["holding"], held[c.row(1)]["target"]) == ("held", c.VENDOR_CARD)
    assert (held[c.row(1)]["actor"], held[c.row(1)]["probability"]) == ("jev", 0.99)
    # The product card holds the identifiers of the gear row, but no card of the client does.
    assert (held[c.row(2)]["holding"], held[c.row(2)]["target"]) == ("gap", NEW)


def test_a_card_that_only_says_a_loose_word_of_a_row_does_not_hold_it(store, tmp_path, root):
    # `loadBatch` can stand on a card about something else. The queue name cannot.
    c.memory(root, "clients/acme/memory/m03-conditions", "The condition screen calls loadBatch.")
    job = job_of(store, tmp_path, ["Create Part", "PARTS_IN_Q", "", "loadBatch", "None"])

    place(store, job, root, b.FakeJev(lambda s: (NEW, 0.99)), c.row(1))

    assert c.placements(store, job)[c.row(1)]["holding"] == "gap"


@pytest.mark.parametrize("name", ["ACMELabelOrder", "XYZFlag", "ZZQXSlotCode", "QXV42SlotBay"])
def test_a_name_that_starts_with_capitals_in_a_row_is_a_technical_name(name):
    assert identifiers.names([f"The field {name} is new."]) == [name]


@pytest.mark.parametrize("word", ["ACME", "SKUs", "IDs", "APIs", "Widget"])
def test_a_plain_word_in_capitals_is_no_technical_name(word):
    assert identifiers.names([f"All {word} here."]) == []


def test_a_card_that_holds_only_the_shared_entity_does_not_hold_the_field(store, tmp_path, root):
    # The field name starts with capitals. The entity stands in each row, and a card names it.
    c.memory(root, "clients/acme/memory/m03-orders", "A WidgetOrder is created on import.")
    job = job_of(store, tmp_path, ["Label order", "", "", "ACMELabelOrder", "WidgetOrder"],
                 ["Bay number", "", "", "ACMEBayNumber", "WidgetOrder"])

    place(store, job, root, b.FakeJev(lambda s: (NEW, 0.99)), c.row(1))

    assert c.placements(store, job)[c.row(1)]["holding"] == "gap"


def test_a_row_without_a_full_name_is_held_by_its_other_names(store, tmp_path, root):
    job = job_of(store, tmp_path, ["Vendor import", "", "", "StoreVendorBatch", "None"])

    place(store, job, root, sure(), c.row(1))

    assert c.placements(store, job)[c.row(1)]["holding"] == "held"


def test_jev_always_gets_new_concept_and_duplicate_and_only_cards_of_the_scope(
        store, tmp_path, root):
    job = job_of(store, tmp_path)
    jev = sure()

    place(store, job, root, jev)

    for state, question in jev.asked:
        options = set(question["criteria"])
        assert question["type"] == "choice" and {NEW, DUPLICATE} <= options
        assert all(o.startswith("clients/acme/") for o in options - {NEW, DUPLICATE})
        assert c.SHARED_CARD not in json.dumps(state)
    vendor_state = jev.asked[0][0]
    shared = {card["card"]: card["shares"] for card in vendor_state["cards"]}
    assert shared[c.VENDOR_CARD] == ["VENDORS_IN_Q", "StoreVendorBatch"]


def test_the_card_that_is_about_the_subject_comes_before_long_cards_that_pass_it(
        store, tmp_path, root):
    # Each long card says the loose words of the row somewhere, in a lot of other text.
    for number in range(12):
        passing = " ".join(f"topic{number}word{n}" for n in range(400))
        c.memory(root, f"clients/acme/memory/a{number:02d}-long",
                 f"{passing} The SRC queue creates and loads any mass record, and a "
                 "pallet waits.", title=f"Long interface notes {number}")
    for number in range(30):
        c.memory(root, f"clients/acme/memory/z{number:02d}-other", f"Unrelated text {number}.",
                 title=f"Other {number}")
    c.memory(root, "clients/acme/memory/m09-pallet-creation", "How a pallet comes to be.",
             title="Pallet creation")
    job = job_of(store, tmp_path, ["Create Pallet", "SRC_Q_PALLET", "ALL_LoadPallet",
                                   "MassLoadPallet", "None"])
    jev = b.FakeJev(lambda s: (NEW, 0.99))

    place(store, job, root, jev, c.row(1))

    ((state, _),) = jev.asked
    assert state["cards"][0]["card"] == "clients/acme/memory/m09-pallet-creation"


def test_the_plain_words_of_a_row_weigh_more_than_the_parts_of_its_names(
        store, tmp_path, root):
    # One card is about the parts of the message names. One is about what the row says in words.
    c.memory(root, "clients/acme/memory/a00-all-mass-cancel", "Notes.",
             title="All mass cancel load queue")
    c.memory(root, "clients/acme/memory/m09-pallet-creation", "Notes.", title="Pallet creation")
    for number in range(20):
        c.memory(root, f"clients/acme/memory/z{number:02d}-other", f"Unrelated text {number}.",
                 title=f"Other {number}")
    job = job_of(store, tmp_path, ["Create Pallet", "", "ALL_LoadCancel_Queue",
                                   "MassCancelLoad", ""])
    jev = b.FakeJev(lambda s: (NEW, 0.99))

    place(store, job, root, jev, c.row(1))

    ((state, _),) = jev.asked
    assert state["cards"][0]["card"] == "clients/acme/memory/m09-pallet-creation"


def test_a_card_that_cites_the_row_is_a_candidate(store, tmp_path, root):
    job = job_of(store, tmp_path, STRANGER)
    c.memory(root, "clients/acme/memory/m03-notes", "Nothing in these words is shared.",
             sources=[{"kind": "record", "ref": c.row(1)}])
    jev = b.FakeJev(lambda state: ("clients/acme/memory/m03-notes", 0.99))

    place(store, job, root, jev, c.row(1))

    ((state, _),) = jev.asked
    assert [card["cites"] for card in state["cards"]] == ["this element"]


def test_a_product_scope_places_on_the_product_cards(store, tmp_path, root):
    job = job_of(store, tmp_path, c.GEAR, namespace="gear")
    jev = b.FakeJev(lambda state: (c.SHARED_CARD, 0.99))

    place_record(store, job, str(root), "gear", ["gear/doc/widget-interfaces@v1.0#t1.r1"], jev)

    ((_, question),) = jev.asked
    assert set(question["criteria"]) == {c.SHARED_CARD, NEW, DUPLICATE}


def test_a_table_id_places_each_of_its_rows(store, tmp_path, root):
    job = job_of(store, tmp_path)

    summary = place(store, job, root, sure(), f"{c.DOCUMENT}#t1")

    assert summary["elements"] == 2
    assert set(c.placements(store, job)) == {c.row(1), c.row(2)}


def test_a_table_id_leaves_out_a_row_with_no_text(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR, [""] * len(c.COLUMNS), c.GEAR)

    summary = place(store, job, root, sure(), f"{c.DOCUMENT}#t1")

    assert summary["elements"] == 2
    assert set(c.placements(store, job)) == {c.row(1), c.row(3)}


@pytest.mark.parametrize("element", [c.row(2), f"{c.DOCUMENT}#t1"],
                         ids=["a blank row", "a table of blank rows"])
def test_an_id_that_gives_no_text_is_refused(store, tmp_path, root, element):
    blank = [""] * len(c.COLUMNS)
    job = job_of(store, tmp_path, blank, blank)

    with pytest.raises(PlacementError, match="holds no text"):
        place(store, job, root, b.no_jev, element)


def test_a_job_with_a_newer_version_does_not_hide_the_version_of_the_corpus(
        store, tmp_path, root):
    old = c.table_record(store, tmp_path / "old", [c.VENDOR])
    shutil.copytree(store.directory / old / "documents", root / "clients/acme/documents")
    job = c.table_record(store, tmp_path / "new", [c.GEAR], name="Widget Interfaces v2.0.pdf")
    newer = c.row(1).replace("@v1.0", "@v2.0")

    place(store, job, root, sure(), c.row(1), newer)

    assert set(c.placements(store, job)) == {c.row(1), newer}


def test_one_run_connects_to_jev_once(store, tmp_path, root):
    job = job_of(store, tmp_path)
    jev = sure()
    connections = []

    def connect():
        connections.append(jev)
        return jev

    place_record(store, job, str(root), "acme", [c.row(1), c.row(2)], connect)

    assert (len(jev.asked), len(connections)) == (2, 1)


def test_without_a_candidate_card_code_starts_a_new_concept(store, tmp_path, root):
    job = job_of(store, tmp_path, STRANGER)

    place(store, job, root, b.no_jev, c.row(1))

    placed = c.placements(store, job)[c.row(1)]
    assert (placed["target"], placed["actor"], placed["holding"]) == (NEW, "code", "gap")


def test_a_second_call_asks_nothing_twice(store, tmp_path, root):
    job = job_of(store, tmp_path)
    jev = sure()
    place(store, job, root, jev)

    summary = place(store, job, root, jev)

    assert len(jev.asked) == 2
    assert summary["placed_before"] == 2
    assert len(store.load(job).decisions) == 2


# -- up the ladder -------------------------------------------------------------------------------

def test_unsure_jev_defers_directly_to_card_writer_without_pending_decisions(
        store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    summary = place(store, job, root, sure(probability=0.5), c.row(1))

    assert summary["waiting_for_card_writer"] == 1
    assert summary["changes_waiting"] == 1
    assert summary["outcomes"] == {placement_state.FOR_WRITER: 1}
    assert queues.pending(store, job)["decisions"] == []

    (waiting,) = pending_changes(store, job)["changes"]
    assert waiting["needs_target"] is True
    assert waiting["target"] is None
    assert waiting["chosen_by"] is None
    assert c.VENDOR_CARD in waiting["allowed_targets"]
    assert {NEW, DUPLICATE} <= set(waiting["allowed_targets"])
    by_target = {cand["target"]: cand for cand in waiting["candidates"]}
    assert by_target[c.VENDOR_CARD]["card"] == str(root / f"{c.VENDOR_CARD}.md")
    assert by_target[c.VENDOR_CARD]["holds"] == ["Topic", "Service"]
    assert by_target[c.VENDOR_CARD]["missing"] == ["Message"]
    assert by_target[c.VENDOR_CARD]["allowed"] == [EXTEND, CORRECT]
    assert "probability" not in json.dumps(waiting)

    with pytest.raises(LadderError, match="pending_changes"):
        queues.answer(store, job, [{"id": waiting["id"], "choice": c.VENDOR_CARD, "reason": "r"}])

    written = write_changes(store, job, [{
        "id": waiting["id"], "target": c.VENDOR_CARD, "change": EXTEND,
        "text": "The outbound message is ALL_LoadVendors.",
        "reason": "the card is about this queue",
    }])
    assert written["written"] == 1
    assert written["outcomes"] == {EXTEND: 1}
    assert pending_changes(store, job)["count"] == 0
    placed = c.placements(store, job)[c.row(1)]
    assert (placed["status"], placed["target"], placed["actor"], placed["outcome"]) == (
        "decided", c.VENDOR_CARD, "claude", EXTEND)


def test_leaning_jev_and_empty_alone_defer_to_card_writer_in_one_pass(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR, c.GEAR)
    # Row 1 leans below act floor (0.85); row 2 gets 0.99 but alone=() forbids settling alone.
    jev = b.FakeJev(lambda s: (c.VENDOR_CARD, 0.85) if "VENDORS_IN_Q" in json.dumps(s["element"])
                    else (NEW, 0.99))
    place_record(
        store, job, str(root), "acme", [c.row(1), c.row(2)], jev,
        floors=Thresholds(act=0.93, lean=0.80, alone=()),
    )

    assert queues.pending(store, job)["decisions"] == []
    waiting = waiting_changes(store, job)
    assert len(waiting) == 2
    assert all(item["needs_target"] is True for item in waiting.values())
    placed = c.placements(store, job)
    assert placed[c.row(1)]["status"] == WAITING_CLAUDE
    assert placed[c.row(1)]["outcome"] == placement_state.FOR_WRITER

    written = write_changes(store, job, [
        {"id": waiting[c.row(1)]["id"], "target": c.VENDOR_CARD, "change": EXTEND,
         "text": "Adds ALL_LoadVendors.", "reason": "vendor queue belongs on vendor card"},
        {"id": waiting[c.row(2)]["id"], "target": NEW, "change": FILL,
         "text": "Gears use GEARS_IN_Q.", "reason": "no existing card covers gears"},
    ])
    assert written["written"] == 2
    assert written["person_queue"]["count"] == 0
    assert c.placements(store, job)[c.row(1)]["target"] == c.VENDOR_CARD
    assert c.placements(store, job)[c.row(2)]["target"] == NEW


def test_a_claude_answer_against_a_leaning_jev_goes_to_a_person(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(vendor=NEW, probability=0.85), c.row(1))
    (waiting,) = pending_changes(store, job)["changes"]

    written = write_changes(store, job, [{
        "id": waiting["id"], "target": c.VENDOR_CARD, "change": EXTEND,
        "text": "Adds ALL_LoadVendors.", "reason": "r",
    }])

    assert (written["written"], written["disputed"]) == (0, 1)
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement"
    held = c.placements(store, job)[c.row(1)]
    assert (held["target"], held["text"]) == (None, None)

    queues.settle(store, job, item["id"], c.VENDOR_CARD, "the vendor card")

    (again,) = pending_changes(store, job)["changes"]
    assert (again["needs_target"], again["target"], again["chosen_by"]) == (
        False, c.VENDOR_CARD, "person")


def test_the_draft_of_a_disputed_place_names_the_row_in_its_title(store, tmp_path, root):
    # A record gives many placements, so the file name alone does not tell them apart.
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(vendor=NEW, probability=0.99), c.row(1))
    (waiting,) = pending_changes(store, job)["changes"]
    write_changes(store, job, [{"id": waiting["id"], "dispute": c.VENDOR_CARD, "reason": "r"}])

    (item,) = queues.person_queue(store, job)["items"]

    anchor = c.row(1).rsplit("#", 1)[-1]
    assert f"title: Jev and Claude disagree on the place of {anchor} of " in Path(
        item["draft"]).read_text(encoding="utf-8")


def test_the_drafts_of_failed_checks_name_their_rows_in_their_titles(store, tmp_path, root):
    job = job_of(store, tmp_path, c.GEAR, c.GEAR)

    place(store, job, root, b.FakeJev(lambda s: (DUPLICATE, 0.99)))

    items = queues.person_queue(store, job)["items"]
    for item, number in zip(items, (1, 2), strict=True):
        anchor = c.row(number).rsplit("#", 1)[-1]
        assert f"title: A check failed for the place of {anchor} of " in Path(
            item["draft"]).read_text(encoding="utf-8")


def test_a_transient_jev_error_defers_to_card_writer(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)

    summary = place(store, job, root, b.FakeJev(lambda s: SystemOneTransient("429")), c.row(1))

    assert summary["run"] == {"jev_asked": 1, "jev_transient_errors": 1}
    assert summary["waiting_for_card_writer"] == 1
    assert summary["changes_waiting"] == 1
    assert queues.pending(store, job)["count"] == 0
    (waiting,) = pending_changes(store, job)["changes"]
    assert waiting["needs_target"] is True
    assert waiting["candidates"][0]["target"] == c.VENDOR_CARD


def test_a_permanent_jev_error_stops_the_run(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)

    with pytest.raises(LadderStopped):
        place(store, job, root, b.FakeJev(lambda s: SystemOnePermanent("401")), c.row(1))


@pytest.mark.parametrize("cells", [c.GEAR, c.VENDOR], ids=["no card holds it", "partly held"])
def test_a_duplicate_that_would_lose_an_identifier_is_a_failed_check(
        store, tmp_path, root, cells):
    job = job_of(store, tmp_path, cells)

    place(store, job, root, b.FakeJev(lambda s: (DUPLICATE, 0.99)), c.row(1))

    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check"
    assert "ALL_Load" in item["why"]
    assert c.placements(store, job)[c.row(1)]["target"] is None


def test_a_duplicate_of_what_the_cards_hold_is_skipped(store, tmp_path, root):
    job = job_of(store, tmp_path, FULL)

    summary = place(store, job, root, b.FakeJev(lambda s: (DUPLICATE, 0.99)), c.row(1))

    assert summary["outcomes"] == {DUPLICATE: 1}
    assert pending_changes(store, job)["count"] == 0


def test_a_writer_duplicate_is_checked_too(store, tmp_path, root):
    job = job_of(store, tmp_path, c.GEAR, FULL)
    place(store, job, root, b.FakeJev(lambda s: (NEW, 0.3)))
    waiting = waiting_changes(store, job)

    written = write_changes(store, job, [
        {"id": waiting[c.row(1)]["id"], "target": DUPLICATE, "reason": "already covered"},
        {"id": waiting[c.row(2)]["id"], "target": DUPLICATE, "reason": "all names held"},
    ])

    assert (written["written"], written["skipped"], written["disputed"]) == (0, 1, 1)
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check"
    assert c.placements(store, job)[c.row(1)]["target"] is None
    assert c.placements(store, job)[c.row(2)]["outcome"] == DUPLICATE


# -- secrets -------------------------------------------------------------------------------------

def test_a_row_that_names_a_credential_reaches_no_model(store, tmp_path, root):
    job = job_of(store, tmp_path, [*c.VENDOR[:4], "hunter2value9"],
                 columns=[*c.COLUMNS[:4], "Password"])

    place(store, job, root, b.no_jev, c.row(1))

    assert queues.pending(store, job)["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check"
    assert "hunter2value9" not in everything_written(store, job)


def test_a_secret_in_a_row_never_reaches_jev_or_claude(store, tmp_path, root):
    secret = "https://widget:Zq9secretZq9@acme.invalid/hook"
    job = job_of(store, tmp_path, [*c.VENDOR[:4], secret])
    jev = sure(probability=0.4)

    place(store, job, root, jev, c.row(1))

    seen = json.dumps([jev.asked, queues.pending(store, job)])
    assert "Zq9secretZq9" not in seen + everything_written(store, job)


def test_a_secret_in_a_card_description_does_not_reach_jev(store, tmp_path, root):
    c.memory(root, "clients/acme/memory/m03-hooks", "The vendor hook VENDORS_IN_Q.",
             title="Hooks", description="password: Zq9secretZq9")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure()

    place(store, job, root, jev, c.row(1))

    assert "Zq9secretZq9" not in json.dumps(jev.asked)


# -- Claude writes the change --------------------------------------------------------------------

def placed_job(store, tmp_path, root) -> str:
    job = job_of(store, tmp_path)
    place(store, job, root, sure())
    return job


def waiting_changes(store, job) -> dict[str, dict]:
    return {item["element"]: item for item in pending_changes(store, job)["changes"]}


def test_a_waiting_change_names_the_card_what_it_holds_and_the_changes_allowed(
        store, tmp_path, root):
    job = placed_job(store, tmp_path, root)

    waiting = waiting_changes(store, job)

    vendor, gear = waiting[c.row(1)], waiting[c.row(2)]
    assert vendor["card"] == str(root / f"{c.VENDOR_CARD}.md")
    assert (vendor["holds"], vendor["missing"]) == (["Topic", "Service"], ["Message"])
    assert vendor["allowed"] == [EXTEND, CORRECT]
    assert (gear["target"], gear["allowed"]) == (NEW, [FILL])


def test_claude_writes_each_change_and_the_corpus_stays_as_it_was(store, tmp_path, root):
    job = placed_job(store, tmp_path, root)
    before = c.snapshot(root)
    waiting = waiting_changes(store, job)

    written = write_changes(store, job, [
        {"id": waiting[c.row(1)]["id"], "change": EXTEND, "reason": "the message is missing",
         "text": "The outbound message is ALL_LoadVendors."},
        {"id": waiting[c.row(2)]["id"], "change": FILL, "reason": "no card holds gears",
         "text": "Gears go to GEARS_IN_Q."}])

    assert written["outcomes"] == {EXTEND: 1, FILL: 1}
    held = c.placements(store, job)
    assert held[c.row(1)]["outcome"] == EXTEND
    assert held[c.row(1)]["text"] == "The outbound message is ALL_LoadVendors."
    assert held[c.row(2)]["outcome"] == FILL
    assert pending_changes(store, job)["count"] == 0
    assert c.snapshot(root) == before
    assert coverage(store, job)["placements"]["outcomes"] == {EXTEND: 1, FILL: 1}


def test_a_gap_on_a_card_fills_it(store, tmp_path, root):
    job = job_of(store, tmp_path, c.GEAR)
    place(store, job, root, b.FakeJev(lambda s: (c.VENDOR_CARD, 0.99)), c.row(1))

    assert waiting_changes(store, job)[c.row(1)]["allowed"] == [FILL, CORRECT]


def test_a_card_with_an_open_question_can_have_it_filled(store, tmp_path, root):
    c.memory(root, c.VENDOR_CARD, "The queue is VENDORS_IN_Q. Open question: which message?")
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(), c.row(1))

    assert waiting_changes(store, job)[c.row(1)]["allowed"] == [FILL, EXTEND, CORRECT]


@pytest.mark.parametrize("bad", [
    {"change": EXTEND}, {"change": "rewrite"}, {"text": " "}, {"reason": ""}, {"id": "d-9999"}])
def test_one_bad_change_applies_none(store, tmp_path, root, bad):
    job = placed_job(store, tmp_path, root)
    waiting = waiting_changes(store, job)
    good = {"id": waiting[c.row(1)]["id"], "change": EXTEND, "text": "t", "reason": "r"}
    other = {"id": waiting[c.row(2)]["id"], "change": FILL, "text": "t", "reason": "r", **bad}

    with pytest.raises(LadderError):
        write_changes(store, job, [good, other])

    assert pending_changes(store, job)["count"] == 2


def test_a_correction_goes_to_a_person_in_the_correction_shape(store, tmp_path, root):
    updated_vendor = ["Create Vendor", "VENDORS_IN_Q", "ALL_LoadVendors", "StoreSupplierBatch", "None"]
    job = job_of(store, tmp_path, updated_vendor, c.GEAR)
    place(store, job, root, sure())
    before = c.snapshot(root)
    vendor = waiting_changes(store, job)[c.row(1)]

    written = write_changes(store, job, [
        {"id": vendor["id"], "change": CORRECT, "text": "The service is StoreSupplierBatch.",
         "reason": "the record names another service"}])

    assert written["person_queue"]["kinds"]["card-override"] == 1
    (item,) = queues.person_queue(store, job)["items"]
    draft = correction_to_record(Path(item["draft"]).read_text(encoding="utf-8"))
    assert draft["corrects"] == c.VENDOR_CARD
    assert (draft["product"], draft["status"]) == ("gear", "draft")
    assert "StoreSupplierBatch" in draft["correction"]
    assert c.row(1) in draft["rationale"]
    assert c.snapshot(root) == before

    queues.settle(store, job, item["id"], "accept", "the design is newer")

    placed = c.placements(store, job)[c.row(1)]
    assert (placed["outcome"], placed["person"]) == (CORRECT, "accept")


@pytest.mark.parametrize("cells", [FULL, ["Cycle count", "", "", "", ""], c.GEAR],
                         ids=["held", "unknown", "a gap"])
def test_a_new_concept_takes_only_fill_a_gap(store, tmp_path, root, cells):
    job = job_of(store, tmp_path, cells)
    place(store, job, root, b.FakeJev(lambda s: (NEW, 0.99)), c.row(1))
    (waiting,) = pending_changes(store, job)["changes"]
    change = {"id": waiting["id"], "text": "t", "reason": "r"}

    with pytest.raises(LadderError):
        write_changes(store, job, [{**change, "change": NEW}])
    written = write_changes(store, job, [{**change, "change": FILL}])

    assert waiting["allowed"] == [FILL]
    assert written["outcomes"] == {FILL: 1}


def test_claude_can_dispute_the_card_that_jev_chose(store, tmp_path, root):
    job = placed_job(store, tmp_path, root)
    vendor = waiting_changes(store, job)[c.row(1)]
    assert vendor["chosen_by"] == "jev"

    write_changes(store, job, [{"id": vendor["id"], "dispute": NEW, "reason": "another subject"}])

    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement"
    assert c.row(1) not in waiting_changes(store, job)


@pytest.mark.parametrize("chooser", ["person", "code"])
def test_a_place_that_jev_did_not_choose_cannot_be_disputed(store, tmp_path, root, chooser):
    if chooser == "person":
        job = job_of(store, tmp_path, c.VENDOR)
        place(store, job, root, sure(vendor=NEW, probability=0.99), c.row(1))
        (first,) = pending_changes(store, job)["changes"]
        write_changes(store, job, [{"id": first["id"], "dispute": c.VENDOR_CARD, "reason": "r"}])
        (item,) = queues.person_queue(store, job)["items"]
        queues.settle(store, job, item["id"], c.VENDOR_CARD, "vendor card stands")
    else:
        job = job_of(store, tmp_path, STRANGER)
        place(store, job, root, b.no_jev, c.row(1))
    (waiting,) = pending_changes(store, job)["changes"]

    with pytest.raises(LadderError, match="only a place that Jev chose"):
        write_changes(store, job, [
            {"id": waiting["id"], "dispute": DUPLICATE, "reason": "another view"}])

    assert waiting["chosen_by"] == chooser
    assert queues.person_queue(store, job)["items"] == []
    assert pending_changes(store, job)["count"] == 1


# -- refusals ------------------------------------------------------------------------------------

@pytest.mark.parametrize("corpus", ["", "  ", "no/such/folder"])
def test_a_corpus_that_is_not_a_directory_is_refused(store, tmp_path, root, corpus):
    job = job_of(store, tmp_path)

    with pytest.raises(PlacementError, match="corpus"):
        place_record(store, job, corpus, "acme", [c.row(1)], b.no_jev)


def test_a_corpus_without_cards_of_the_scope_is_refused(store, tmp_path, root):
    job = job_of(store, tmp_path)
    (tmp_path / "bare" / "clients" / "acme" / "memory").mkdir(parents=True)

    with pytest.raises(PlacementError, match="no card"):
        place_record(store, job, str(tmp_path / "bare"), "acme", [c.row(1)], b.no_jev)


@pytest.mark.parametrize("scope", ["", "nobody", "../acme"])
def test_an_unknown_scope_is_refused(store, tmp_path, root, scope):
    job = job_of(store, tmp_path)

    with pytest.raises(PlacementError, match="scope"):
        place_record(store, job, str(root), scope, [c.row(1)], b.no_jev)


@pytest.mark.parametrize("scope", ["other", "gear"])
def test_a_client_record_is_not_placed_outside_its_client(store, tmp_path, root, scope):
    c.memory(root, "clients/other/memory/m01-vendors", "VENDORS_IN_Q", client="other")
    job = job_of(store, tmp_path)

    with pytest.raises(PlacementError, match="acme"):
        place_record(store, job, str(root), scope, [c.row(1)], b.no_jev)


def test_one_job_places_against_one_corpus_and_scope(store, tmp_path, root):
    job = placed_job(store, tmp_path, root)
    other = c.corpus(tmp_path / "other-corpus")

    with pytest.raises(PlacementError, match="one"):
        place(store, job, other, b.no_jev)


@pytest.mark.parametrize("element", [f"{c.DOCUMENT}#t1.r9", c.DOCUMENT, "not an id"])
def test_an_element_that_cannot_be_placed_is_refused_before_any_question(
        store, tmp_path, root, element):
    job = job_of(store, tmp_path)

    with pytest.raises(PlacementError):
        place(store, job, root, b.no_jev, c.row(1), element)

    assert not store.load(job).decisions


# -- the two doors -------------------------------------------------------------------------------

def test_the_command_places_and_writes(store, tmp_path, root, capsys):
    job = job_of(store, tmp_path, STRANGER)
    jobs = ["--jobs-dir", str(store.directory)]

    assert main([*jobs, "place", job, "--corpus", str(root), "--scope", "acme", c.row(1)]) == 0
    assert main([*jobs, "changes", job]) == 0
    (waiting,) = pending_changes(store, job)["changes"]
    file = tmp_path / "changes.json"
    file.write_text(json.dumps([{"id": waiting["id"], "change": FILL, "text": "t",
                                 "reason": "r"}]))
    assert main([*jobs, "write", job, str(file)]) == 0

    assert c.placements(store, job)[c.row(1)]["outcome"] == FILL
    capsys.readouterr()
    assert main([*jobs, "place", job, "--corpus", "", "--scope", "acme", c.row(1)]) == 1
    assert "corpus" in capsys.readouterr().err


def test_the_tools_place_and_write_over_stdio(store, tmp_path, root):
    job = job_of(store, tmp_path, STRANGER)

    tools, (placed, waiting, written, relative) = drive(store.directory, [
        ("place_record", {"job": job, "corpus": str(root), "scope": "acme",
                          "elements": [c.row(1)]}),
        ("pending_changes", {"job": job}),
        ("write_changes", lambda done: {"job": job, "changes": [
            {"id": done[1]["changes"][0]["id"], "change": FILL, "text": "t", "reason": "r"}]}),
        ("place_record", {"job": job, "corpus": "corpus", "scope": "acme",
                          "elements": [c.row(1)]}),
    ])

    assert {"find_gaps", "place_record", "pending_changes", "write_changes"} <= set(tools)
    assert placed["outcomes"] == {"change waiting": 1}
    assert waiting["count"] == 1
    assert written["outcomes"] == {FILL: 1}
    assert "absolute" in relative


# -- improved candidate recall: generic document/component codes and close-score expansion -------

def test_generic_code_extraction_normalizes_codes_and_ignores_noise():
    extracted = candidates.codes("Designs/EX04 - Inbound (GAP-15, DC_01, MOD 07) v1.0 fig05")
    assert extracted == frozenset({"ex4", "gap15", "dc1", "mod7"})
    # Single-letter prefixes, years, stopwords, encodings and generic doc words do not match.
    noise = candidates.codes(
        "m01-card v2 t1.r12 mar2026 fy2026 sha256 utf8 http2 page12 rev03 Wave 2 ALL 99 ID 4"
    )
    assert noise == frozenset()


def test_component_code_match_prevents_generic_catalogue_cards_crowding_out_owner(
        store, tmp_path, root):
    # Twelve generic catalogue cards all share the common broker name `CommonBroker`,
    # while the owning EX04 card does not hold the new queue yet.
    for n in range(12):
        c.memory(
            root, f"clients/acme/memory/c{n:02d}-catalogue",
            f"Catalogue entry {n} routes messages through CommonBroker.",
            title=f"Interface Catalogue {n}",
        )
    owner = "clients/acme/memory/m04-ex04-inbound"
    c.memory(
        root, owner,
        "Inbound staging process for dock transfers.",
        title="EX04 Inbound Staging",
        tags=["ex04", "inbound"],
    )
    job = c.table_record(
        store, tmp_path / "ex04",
        [
            ["Inbound receipt", "STAGING_NEW_Q", "ALL_StageBatch", "CommonBroker", "None"],
            ["Inbound confirm", "CONFIRM_NEW_Q", "ALL_ConfirmBatch", "CommonBroker", "None"],
        ],
        name="EX04 Inbound Design v1.0.pdf",
    )
    jev = b.FakeJev(lambda s: (owner, 0.99))

    place_record(store, job, str(root), "acme", ["acme/doc/ex04-inbound-design@v1.0#t1.r1"], jev)

    ((sent_state, _),) = jev.asked
    assert sent_state["cards"][0]["card"] == owner
    assert sent_state["cards"][0]["codes"] == ["ex4"]


def test_component_code_in_row_values_matches_owning_card_tags_and_title(store, tmp_path, root):
    for n in range(12):
        c.memory(
            root, f"clients/acme/memory/c{n:02d}-generic",
            f"Generic workflow note {n} for CommonBroker.",
            title=f"Workflow Overview {n}",
        )
    owner = "clients/acme/memory/m15-putaway-rules"
    c.memory(root, owner, "Putaway zone rules.", title="GAP15 Putaway Rules", tags=["gap-15"])
    job = job_of(
        store, tmp_path,
        ["GAP 15 Putaway", "PUTAWAY_NEW_Q", "", "CommonBroker", "None"],
        ["Other row", "OTHER_NEW_Q", "", "CommonBroker", "None"],
    )
    jev = b.FakeJev(lambda s: (owner, 0.99))

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    assert sent_state["cards"][0]["card"] == owner
    assert "gap15" in sent_state["cards"][0]["codes"]


def test_candidate_limit_expands_from_ten_to_twelve_only_when_scores_are_close(
        store, tmp_path, root):
    # Fifteen equally matching cards -> expands from LIMIT (10) up to MAX_LIMIT (12).
    for n in range(15):
        c.memory(
            root, f"clients/acme/memory/p{n:02d}-pallet",
            "Pallet staging dock routing.", title=f"Pallet staging {n}",
        )
    job = job_of(store, tmp_path, ["Pallet staging", "", "", "", ""])
    jev = b.FakeJev(lambda s: (NEW, 0.99))

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    assert len(sent_state["cards"]) == candidates.MAX_LIMIT == 12

    # Ten strong matches plus five weak matches -> stays at LIMIT (10).
    root2 = c.corpus(tmp_path / "corpus2")
    for n in range(10):
        c.memory(
            root2, f"clients/acme/memory/s{n:02d}-strong",
            "Pallet staging dock transfer conveyor.", title=f"Pallet staging dock {n}",
        )
    for n in range(5):
        filler = " ".join(f"filler{n}w{k}" for k in range(250))
        c.memory(
            root2, f"clients/acme/memory/w{n:02d}-weak",
            f"{filler} pallet.", title=f"Unrelated note {n}",
        )
    job2 = c.table_record(
        store, tmp_path / "sharp", [["Pallet staging dock transfer conveyor", "", "", "", ""]],
    )
    jev2 = b.FakeJev(lambda s: (NEW, 0.99))

    place_record(store, job2, str(root2), "acme", [c.row(1)], jev2)

    ((sent_state2, _),) = jev2.asked
    assert len(sent_state2["cards"]) == candidates.LIMIT == 10


# -- bounded masked card body excerpts in placement questions ------------------------------------

def test_placement_question_includes_bounded_body_prioritizing_headings_and_names(
        store, tmp_path, root):
    long_middle = "\n".join(f"Routine paragraph {i} about staging buffers and bins."
                            for i in range(160))
    body = (
        "## Overview\n"
        "Top summary of vendor master imports.\n\n"
        "## Details\n"
        f"{long_middle}\n\n"
        "## Queues\n"
        "Inbound queue VENDORS_IN_Q hands payloads to StoreVendorBatch.\n"
    )
    c.memory(root, c.VENDOR_CARD, body, title="Vendor interfaces",
             description="Vendor master data flow.")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure()

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    vendor_entry = next(card for card in sent_state["cards"] if card["card"] == c.VENDOR_CARD)
    assert "body" in vendor_entry
    assert "## Overview" in vendor_entry["body"]
    assert "## Queues" in vendor_entry["body"]
    assert "VENDORS_IN_Q" in vendor_entry["body"]
    assert "Top summary of vendor master imports." in vendor_entry["body"]
    assert json_bytes(sent_state) <= PLACEMENT_STATE_BYTES


def test_placement_state_budget_trims_bodies_without_dropping_candidate_cards(
        store, tmp_path, root):
    for n in range(12):
        long_body = "\n".join(
            f"Paragraph {k} about pallet staging card {n} with extra operational detail."
            for k in range(120)
        ) + "\n## Queues\nInbound queue VENDORS_IN_Q holds the pallets."
        c.memory(root, f"clients/acme/memory/b{n:02d}-pallet", long_body,
                 title=f"Pallet staging {n}")
    job = job_of(store, tmp_path, ["Pallet staging", "VENDORS_IN_Q", "", "", ""])
    jev = b.FakeJev(lambda s: (NEW, 0.99))

    place(store, job, root, jev, c.row(1))

    ((sent_state, question),) = jev.asked
    assert json_bytes(sent_state) <= PLACEMENT_STATE_BYTES
    assert len(sent_state["cards"]) == 12
    assert {card["card"] for card in sent_state["cards"]} == (
        set(question["criteria"]) - {NEW, DUPLICATE}
    )
    assert all("VENDORS_IN_Q" in card["body"] for card in sent_state["cards"])
    assert all("## Queues" in card["body"]
               for card in sent_state["cards"] if card["card"].endswith("-pallet"))


def test_withheld_card_body_is_never_sent_and_maskable_body_secret_is_masked(
        store, tmp_path, root):
    withheld_id = "clients/acme/memory/m03-creds"
    c.memory(
        root, withheld_id,
        "Vendor queue VENDORS_IN_Q uses StoreVendorBatch.\n"
        "API_KEY=Sup3rS3cretToken9999\n"
        "Ordinary trailing note that must not leak.",
        title="Vendor credentials",
        description="Safe summary.",
    )
    maskable_id = "clients/acme/memory/m04-login"
    c.memory(
        root, maskable_id,
        "Vendor queue VENDORS_IN_Q.\n"
        "Operators log in with svcuser / PlainSecretPass88 on the portal.",
        title="Vendor login note",
        description="How operators reach the portal.",
    )
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure(probability=0.5)

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    by_id = {card["card"]: card for card in sent_state["cards"]}
    assert "body" not in by_id[withheld_id]
    assert "body" in by_id[maskable_id]
    assert "[masked]" in by_id[maskable_id]["body"]
    dumped = json.dumps([jev.asked, pending_changes(store, job)]) + everything_written(store, job)
    assert "Sup3rS3cretToken9999" not in dumped
    assert "Ordinary trailing note" not in json.dumps(jev.asked)
    assert "PlainSecretPass88" not in dumped

    # In pending_changes, the withheld card also carries card=None and card_withheld.
    (waiting,) = pending_changes(store, job)["changes"]
    cands = {cand["target"]: cand for cand in waiting["candidates"]}
    assert cands[withheld_id]["card"] is None
    assert "credential" in cands[withheld_id]["card_withheld"]


@pytest.mark.parametrize(("table", "secret"), [
    ("| User | Password |\n|---|---|\n| svc_widget | Zq9colPass |", "Zq9colPass"),
    ("| Setting | Value |\n|---|---|\n| **Password** | Zq9rowPass |", "Zq9rowPass"),
    ("| System | API key |\n|---|---|\n| widget | Zq9apiKeyValue123 |", "Zq9apiKeyValue123"),
    ("Client id | Client secret\n---|---\nabc | Zq9clientSecretValue", "Zq9clientSecretValue"),
    ("| System | First token |\n|---|---|\n| widget | Zq9firstTokenValue |", "Zq9firstTokenValue"),
    (("<table><tr><th>User</th><th>Password</th></tr><tr><td>svc</td><td>Zq9htmlPass</td></tr>"
      "</table>"), "Zq9htmlPass"),
    (('<table>\n  <tr>\n    <td class="k"><b>API key</b></td>\n    <td>Zq9htmlApiKey123</td>\n'
      "  </tr>\n</table>"), "Zq9htmlApiKey123"),
    ("```\nuser,password\nsvc,Zq9csvPass\n```", "Zq9csvPass"),
    ('~~~csv\n"system";"client secret"\n"widget";"Zq9csvClientSecret"\n~~~', "Zq9csvClientSecret"),
    ("```\npassword\tZq9tsvPass\n```", "Zq9tsvPass"),
    ('```csv\nsystem,user,password,note\nwms,svc,Zq9noteLeak,"loads vendors, nightly"\n```',
     "Zq9noteLeak"),
    ("```csv\nsystem,user,password\nwms,svc,Zq9trailLeak,\n```", "Zq9trailLeak"),
    ("```csv\nsystem,user,password,note\nwms,svc,Zq9shortLeak\n```", "Zq9shortLeak"),
    ("```csv\nsystem,user,password\n# production\nwms,svc,Zq9splitLeak\n```", "Zq9splitLeak"),
    ("- Logins\n    - Production:\n\n      ```\n      user,password\n      svc,Zq9listPass\n      ```",
     "Zq9listPass"),
    ("- ```\n  user,password\n  svc,Zq9bulletPass\n  ```", "Zq9bulletPass"),
    ("> ```\n> user,password\n> svc,Zq9quotePass\n> ```", "Zq9quotePass"),
    ("    user,password\n    svc,Zq9indentPass", "Zq9indentPass"),
    (">     user,password\n>\n>     svc,Zq9quotedIndentPass", "Zq9quotedIndentPass"),
])
def test_a_card_with_a_credential_in_a_table_is_withheld(store, tmp_path, root, table, secret):
    c.memory(root, c.VENDOR_CARD, f"Vendor queue VENDORS_IN_Q.\n\n## Logins\n\n{table}\n",
             title="Vendor interfaces")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure(probability=0.5)

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    by_id = {card["card"]: card for card in sent_state["cards"]}
    assert "body" not in by_id[c.VENDOR_CARD]
    dumped = json.dumps([jev.asked, pending_changes(store, job)]) + everything_written(store, job)
    assert secret not in dumped


@pytest.mark.parametrize("table", [
    "| First token | warehouse code |\n|---|---|\n| Second token | bin number |",
    "| Position | First token |\n|---|---|\n| 1 | warehouse |",
    "<table><tr><th>Next token</th><td>warehouse code</td></tr></table>",
    "```\nfirst token,warehouse\nsecond token,bin\n```",
    "```\nconnect(host, password, timeout)\n```",
    "```python\nfor line, number in rows:\n    handle(line, token, offset)\n    store(queue, batch)\n```",
    "```python\nsend(\n    parse(line, offset),\n    token,\n    queue,\n)\n```",
    "- Receiving\n    - Enter the user, password, and site\n    - Press F4, then Enter",
])
def test_a_card_with_an_ordinary_table_keeps_its_excerpt_and_its_path(
        store, tmp_path, root, table):
    c.memory(root, c.VENDOR_CARD, f"Vendor queue VENDORS_IN_Q.\n\n## Screen\n\n{table}\n",
             title="Vendor interfaces")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure(probability=0.5)

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    by_id = {card["card"]: card for card in sent_state["cards"]}
    assert "## Screen" in by_id[c.VENDOR_CARD]["body"]
    (waiting,) = pending_changes(store, job)["changes"]
    cands = {cand["target"]: cand for cand in waiting["candidates"]}
    assert cands[c.VENDOR_CARD]["card"]


@pytest.mark.parametrize("block", [
    "```sql\nINSERT INTO app_users(login, password) VALUES ('svc', 'Zq9codePw');\n```",
    "```sql\nINSERT INTO app_users(login, password)\nVALUES ('svc', 'Zq9codePw');\n```",
    "```\nuser        password\nsvc         Zq9codePw\n```",
    '~~~python\nconnect("db01", "svc", "Zq9codePw")\n~~~',
    '    connect("db01", "svc", "Zq9codePw")',
    "\tuser        password\n\tsvc         Zq9codePw",
    '- Logins\n    - Production:\n\n      ```\n      connect("db01", "svc", "Zq9codePw")\n      ```',
    "> ```\n> user        password\n> svc         Zq9codePw\n> ```",
    '<details>\n```\nconnect("db01", "svc", "Zq9codePw")\n```\n</details>',
    '```\r\nconnect("db01", "svc", "Zq9codePw")\r\n```',
    '```\nconnect("db01", "svc", "Zq9codePw")',
])
def test_a_code_block_of_a_card_is_left_out_of_its_excerpt(store, tmp_path, root, block):
    # A code block ends a Markdown list or quote, so the lines before it stand outside the block.
    c.memory(root, c.VENDOR_CARD,
             "## Queues\n\nInbound queue VENDORS_IN_Q is read nightly.\n\n"
             "| Queue | Reader |\n|---|---|\n| VENDORS_IN_Q | StoreVendorBatch |\n\n"
             "- Receiving\n\n    Confirm the site, then close.\n\n"
             f"## Logins\n\nThe login sample follows.\n\n{block}\n",
             title="Vendor interfaces")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure(probability=0.5)

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    entry = next(card for card in sent_state["cards"] if card["card"] == c.VENDOR_CARD)
    for kept in ("## Queues", "VENDORS_IN_Q is read nightly", "| VENDORS_IN_Q | StoreVendorBatch |",
                 "Confirm the site, then close.", "## Logins", "The login sample follows."):
        assert kept in entry["body"]
    assert "VENDORS_IN_Q" in entry["shares"]
    assert "Zq9codePw" not in json.dumps(jev.asked) + everything_written(store, job)


@pytest.mark.parametrize("name", ["VENDORS_IN_Q", r"VENDORS\_IN\_Q"])
def test_a_name_late_in_a_line_longer_than_the_card_limit_stays_in_the_excerpt(
        store, tmp_path, root, name):
    line = "Routine words about staging buffers and bins. " * 160 + f"Queue {name} is inbound."
    c.memory(root, c.VENDOR_CARD, line, title="Vendor interfaces")
    job = job_of(store, tmp_path, c.VENDOR)
    jev = sure()

    place(store, job, root, jev, c.row(1))

    ((sent_state, _),) = jev.asked
    by_id = {card["card"]: card for card in sent_state["cards"]}
    assert name in by_id[c.VENDOR_CARD]["body"]
    assert json_bytes(sent_state) <= PLACEMENT_STATE_BYTES


# -- deferred card-writer ranking, corrections, validation, replay and reuse ---------------------

def test_pending_changes_does_not_rank_candidates_by_what_jev_leaned_to(store, tmp_path, root):
    second = "clients/acme/memory/m03-alt-vendor"
    c.memory(root, second, "Alternative vendor notes with VENDORS_IN_Q.", title="Alt Vendor")
    job = job_of(store, tmp_path, c.VENDOR)

    class RankedJev:
        def __call__(self):
            return self

        def ask(self, sent_state, questions, *, model):
            opts = list(questions["choice"]["criteria"])
            probs = {o: 0.01 for o in opts}
            probs[second] = 0.72
            probs[c.VENDOR_CARD] = 0.20
            probs[NEW] = 1.0 - sum(v for k, v in probs.items() if k != NEW)
            return {
                "model": model,
                "answers": {
                    "choice": {
                        "type": "choice", "choice": second,
                        "probabilities": probs, "confidence": 0.72,
                    }
                },
            }

    place(store, job, root, RankedJev(), c.row(1))

    (waiting,) = pending_changes(store, job)["changes"]
    assert waiting["needs_target"] is True
    assert [cand["target"] for cand in waiting["candidates"][:2]] == [c.VENDOR_CARD, second]
    assert waiting["allowed_targets"][:2] == [c.VENDOR_CARD, second]


def test_deferred_correction_still_queues_card_override_for_person(store, tmp_path, root):
    updated_vendor = ["Create Vendor", "VENDORS_IN_Q", "ALL_LoadVendors", "StoreSupplierBatch", "None"]
    job = job_of(store, tmp_path, updated_vendor)
    before = c.snapshot(root)
    place(store, job, root, sure(probability=0.5), c.row(1))
    (waiting,) = pending_changes(store, job)["changes"]

    written = write_changes(store, job, [{
        "id": waiting["id"], "target": c.VENDOR_CARD, "change": CORRECT,
        "text": "The service is StoreSupplierBatch.",
        "reason": "record updates the service name",
    }])

    assert written["written"] == 1
    assert written["person_queue"]["kinds"]["card-override"] == 1
    (item,) = queues.person_queue(store, job)["items"]
    draft = correction_to_record(Path(item["draft"]).read_text(encoding="utf-8"))
    assert draft["corrects"] == c.VENDOR_CARD
    assert "StoreSupplierBatch" in draft["correction"]
    assert c.snapshot(root) == before


@pytest.mark.parametrize("bad", [
    {"change": EXTEND, "text": "t", "reason": "r"},
    {"target": "clients/acme/memory/no-such-card", "change": EXTEND, "text": "t", "reason": "r"},
    {"target": NEW, "change": EXTEND, "text": "t", "reason": "r"},
    {"target": DUPLICATE, "change": FILL, "reason": "r"},
    {"target": DUPLICATE, "text": "extra", "reason": "r"},
    {"dispute": NEW, "reason": "r"},
])
def test_bad_deferred_change_is_refused_and_applies_none(store, tmp_path, root, bad):
    job = job_of(store, tmp_path, c.VENDOR, c.GEAR)
    place(store, job, root, sure(probability=0.5))
    waiting = waiting_changes(store, job)
    good = {
        "id": waiting[c.row(1)]["id"], "target": c.VENDOR_CARD, "change": EXTEND,
        "text": "Adds ALL_LoadVendors.", "reason": "r",
    }
    invalid = {"id": waiting[c.row(2)]["id"], **bad}

    with pytest.raises(LadderError):
        write_changes(store, job, [good, invalid])

    assert pending_changes(store, job)["count"] == 2
    assert c.placements(store, job)[c.row(1)]["outcome"] == placement_state.FOR_WRITER


def test_settled_placement_refuses_target_override(store, tmp_path, root):
    job = placed_job(store, tmp_path, root)
    vendor = waiting_changes(store, job)[c.row(1)]

    with pytest.raises(LadderError, match="already settled"):
        write_changes(store, job, [{
            "id": vendor["id"], "target": NEW, "change": FILL, "text": "t", "reason": "r",
        }])


def test_deferred_writer_decision_is_compatible_with_replay_and_reference_reuse(
        store, tmp_path, root):
    job1 = c.table_record(store, tmp_path / "in1", [c.VENDOR], name="Widget Interfaces v1.0.pdf")
    place(store, job1, root, sure(probability=0.5), c.row(1))
    (waiting,) = pending_changes(store, job1)["changes"]
    write_changes(store, job1, [{
        "id": waiting["id"], "target": c.VENDOR_CARD, "change": EXTEND,
        "text": "The message is ALL_LoadVendors.", "reason": "vendor interface row",
    }])

    # Replay calibration reads the Claude-decided placement and replays its body-backed question.
    decisions_file = store.directory / job1 / "decisions.jsonl"
    replay_out = tmp_path / "replay.json"
    summary = replay_calibrate(decisions_file, "jev-1.14.0", replay_out, sure())
    assert summary["kinds"]["placement"]["selected"] == 1
    assert summary["kinds"]["placement"]["top1_rate"] == 1.0

    # Reference index reuses the card writer's chosen target on a re-versioned record without Jev.
    ref_path = tmp_path / "ref.json"
    build_reference([decisions_file], ref_path)
    job2 = c.table_record(store, tmp_path / "in2", [c.VENDOR], name="Widget Interfaces v2.0.pdf")
    reused = place_record(
        store, job2, str(root), "acme",
        ["acme/doc/widget-interfaces@v2.0#t1.r1"], b.no_jev, reference=ref_path,
    )
    assert reused["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 1}
    assert reused["waiting_for_card_writer"] == 0
    row2 = c.placements(store, job2)["acme/doc/widget-interfaces@v2.0#t1.r1"]
    assert (row2["target"], row2["actor"]) == (c.VENDOR_CARD, "claude")


def test_deferred_placement_over_stdio_picks_target_and_writes_in_one_call(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    # Seed a deferred placement via local call (no live Jev over stdio).
    place(store, job, root, sure(probability=0.5), c.row(1))

    _, (pending_dec, waiting, written) = drive(store.directory, [
        ("pending_decisions", {"job": job}),
        ("pending_changes", {"job": job}),
        ("write_changes", lambda done: {"job": job, "changes": [{
            "id": done[1]["changes"][0]["id"],
            "target": c.VENDOR_CARD,
            "change": EXTEND,
            "text": "The outbound message is ALL_LoadVendors.",
            "reason": "matches vendor interface card",
        }]}),
    ])

    assert pending_dec["count"] == 0
    assert waiting["count"] == 1
    assert waiting["changes"][0]["needs_target"] is True
    assert written["written"] == 1
    assert written["outcomes"] == {EXTEND: 1}
    assert written["changes_waiting"] == 0
    # The row has its change, but the section of the record has no placement yet.
    assert written["placement_complete"] is False
    assert written["unplaced_documents"] == {"count": 1, "listed": [c.DOCUMENT], "not_listed": 0}
    assert written["unplaced_records"] == {"count": 1, "listed": [c.DOCUMENT], "not_listed": 0}


SECTION = f"{c.DOCUMENT}#interface-configuration"
NONE = {"count": 0, "listed": [], "not_listed": 0}


def test_a_record_is_placed_only_when_every_element_that_holds_text_is_decided(
        store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    before = coverage(store, job)["placements"]
    assert before["extracted_records"] == 1
    assert before["placed_records"] == 0
    assert before["placement_complete"] is False
    assert before["unplaced_documents"] == {"count": 1, "listed": [c.DOCUMENT], "not_listed": 0}
    assert before["unplaced_records"] == {"count": 1, "listed": [c.DOCUMENT], "not_listed": 0}

    # One row of a record that also holds a section does not place the record.
    one = place(store, job, root, sure(), c.row(1))
    assert one["placed_records"] == 0
    assert one["placement_complete"] is False
    assert one["unplaced_documents"]["listed"] == [c.DOCUMENT]
    assert coverage(store, job)["placements"]["placement_complete"] is False

    both = place(store, job, root, sure(), SECTION)
    assert both["extracted_records"] == 1
    assert both["placed_records"] == 1
    assert both["placement_complete"] is True
    assert both["unplaced_documents"] == NONE
    assert both["unplaced_records"] == NONE
    covered = coverage(store, job)["placements"]
    assert covered["placement_complete"] is True
    assert covered["unplaced_documents"] == NONE
    assert covered["unplaced_records"] == NONE


def test_placements_that_still_wait_do_not_count_as_placed(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    waiting = place(store, job, root, sure(probability=0.5), c.row(1), SECTION)
    assert waiting["waiting_for_card_writer"] == 2
    assert waiting["placed_records"] == 0
    assert waiting["placement_complete"] is False
    assert waiting["unplaced_documents"]["listed"] == [c.DOCUMENT]

    asked = pending_changes(store, job)["changes"]
    assert len(asked) == 2
    written = write_changes(store, job, [
        {"id": each["id"], "target": c.VENDOR_CARD, "change": EXTEND,
         "text": "Adds ALL_LoadVendors.", "reason": "ok"}
        for each in asked])
    assert written["written"] == 2
    assert written["placement_complete"] is True
    assert written["unplaced_documents"] == NONE


def test_an_element_that_waits_for_a_person_does_not_count_as_placed(store, tmp_path, root):
    secret = ["Auth", "AUTH_Q", "AuthMsg", "AuthSvc", "Password: secret-value-99"]
    job = job_of(store, tmp_path, c.VENDOR, secret)
    waiting = place(store, job, root, sure(), c.row(1), c.row(2), SECTION)
    open_for_a_person = [d.ref for d in store.load(job).decisions if d.status != "decided"]
    assert c.row(2) in open_for_a_person
    assert waiting["placement_complete"] is False
    assert waiting["unplaced_documents"]["listed"] == [c.DOCUMENT]

    for each in store.load(job).decisions:
        if each.status != "decided":
            queues.settle(store, job, each.id, "exclude", "contains credential-like field")
    settled = coverage(store, job)["placements"]
    assert settled["placement_complete"] is True
    assert settled["unplaced_documents"] == NONE


def test_a_record_with_nothing_to_place_is_not_left_unplaced(store, tmp_path):
    from hiveingest.scan import scan_folder
    from hiveingest.sheets.extract import extract_sheets

    folder = tmp_path / "sheets"
    b.write(folder / "header-only.csv", "Code,Description\n")
    b.write(folder / "full.csv", "Code,Description\nA1,Hello\n")
    b.write(folder / "hive-ingest-routing.toml", '[[pin]]\npath = "*.csv"\nhandler = "table"\n')
    job = scan_folder(folder, store)["job"]
    extract_sheets(store, job, namespace="acme")

    held = coverage(store, job)["placements"]
    assert held["extracted_records"] == 2
    assert held["placed_records"] == 1
    assert held["placement_complete"] is False
    (unplaced,) = held["unplaced_records"]["listed"]
    assert unplaced.startswith("acme/table/full@")


def test_partial_placement_surfaces_unplaced_documents_and_records(
        store, tmp_path, root, capsys):
    from hiveingest.docling import DoclingReader, DoclingServe, LocalDocling
    from hiveingest.document.extract import extract_documents
    from hiveingest.scan import scan_folder
    from hiveingest.sheets.extract import extract_sheets
    from tests.doclingjson import Doc
    from tests.fake_docling import FakeServe, serving

    folder = tmp_path / "multi"
    folder.mkdir()
    doc_a = Doc()
    doc_a.page(1)
    doc_a.heading("Vendor queue", page=1)
    doc_a.table([c.COLUMNS, c.VENDOR], page=1)
    doc_b = Doc()
    doc_b.page(1)
    doc_b.heading("Duplicate topic", page=1)
    doc_b.table([c.COLUMNS, FULL], page=1)
    doc_c = Doc()
    doc_c.page(1)
    doc_c.heading("Sensitive export", page=1)
    doc_c.table([c.COLUMNS, ["Auth", "AUTH_Q", "AuthMsg", "AuthSvc", "Password: secret-value-99"]],
                page=1)

    pdf_a = b.titled_pdf(folder / "acme-doc-a v1.0.pdf", "Doc A").read_bytes()
    pdf_b = b.titled_pdf(folder / "acme-doc-b v1.0.pdf", "Doc B").read_bytes()
    pdf_c = b.titled_pdf(folder / "acme-doc-c v1.0.pdf", "Doc C").read_bytes()
    b.write(folder / "specs.csv", "Code,Description\nAPP::1010,Export retry limit\n")
    b.write(folder / "hive-ingest-routing.toml", '[[pin]]\npath = "specs.csv"\nhandler = "table"\n')

    by_bytes = {pdf_a: doc_a.json(), pdf_b: doc_b.json(), pdf_c: doc_c.json()}
    with serving(FakeServe(lambda data: by_bytes[data], pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        assert extract_documents(store, job, reader, namespace="acme")["extracted"] == 3
    sheets = extract_sheets(store, job, namespace="acme")
    assert sheets["extracted"] == 1
    table_cite = sheets["records"]["listed"][0]["record"]

    doc_a_id = "acme/doc/acme-doc-a@v1.0"
    doc_b_id = "acme/doc/acme-doc-b@v1.0"
    doc_c_id = "acme/doc/acme-doc-c@v1.0"

    # One row of doc-a does not place doc-a: its section is still open.
    partial = place(store, job, root, sure(), f"{doc_a_id}#t1.r1")
    assert partial["extracted_records"] == 4
    assert partial["placed_records"] == 0
    assert partial["placement_complete"] is False
    assert partial["unplaced_documents"] == {
        "count": 3, "listed": [doc_a_id, doc_b_id, doc_c_id], "not_listed": 0}
    assert partial["unplaced_records"] == {
        "count": 4, "listed": sorted([doc_a_id, doc_b_id, doc_c_id, table_cite]),
        "not_listed": 0}

    # Every element of doc-a is placed: doc-b, doc-c and specs.csv still surface as unplaced.
    placed = place(store, job, root, sure(), f"{doc_a_id}#vendor-queue")
    assert placed["placed_records"] == 1
    assert placed["placement_complete"] is False
    assert placed["unplaced_documents"] == {
        "count": 2, "listed": [doc_b_id, doc_c_id], "not_listed": 0}
    assert placed["unplaced_records"] == {
        "count": 3, "listed": sorted([doc_b_id, doc_c_id, table_cite]), "not_listed": 0}

    # Finishing the changes of doc-a does not make the job look complete.
    written = write_changes(store, job, [{
        "id": each["id"], "change": EXTEND, "text": "Adds ALL_LoadVendors.", "reason": "ok"}
        for each in pending_changes(store, job)["changes"]])
    assert written["changes_waiting"] == 0
    assert written["placement_complete"] is False
    assert written["unplaced_documents"]["count"] == 2
    assert written["unplaced_records"]["count"] == 3

    # CLI coverage output reports the exact same unplaced counts and IDs.
    assert main(["--jobs-dir", str(store.directory), "coverage", job]) == 0
    cli_summary = json.loads(capsys.readouterr().out)["placements"]
    assert cli_summary["placement_complete"] is False
    assert cli_summary["unplaced_documents"] == placed["unplaced_documents"]
    assert cli_summary["unplaced_records"] == placed["unplaced_records"]

    # Settle doc-b as duplicate, doc-c as excluded, and place the table record -> 0 unplaced.
    duplicate = b.FakeJev(lambda s: (DUPLICATE, 0.99))
    place(store, job, root, duplicate, f"{doc_b_id}#t1.r1", f"{doc_b_id}#duplicate-topic")
    place(store, job, root, b.no_jev, f"{doc_c_id}#t1.r1", f"{doc_c_id}#sensitive-export")
    for each in store.load(job).decisions:
        if each.ref.startswith(doc_c_id) and each.status != "decided":
            queues.settle(store, job, each.id, "exclude", "contains credential-like field")
    final = place(store, job, root, b.FakeJev(lambda s: (NEW, 0.99)), f"{table_cite}#csv.r2")
    assert final["extracted_records"] == 4
    assert final["placed_records"] == 4
    assert final["placement_complete"] is True
    assert final["unplaced_documents"] == NONE
    assert final["unplaced_records"] == NONE
    assert coverage(store, job)["placements"]["placement_complete"] is True
