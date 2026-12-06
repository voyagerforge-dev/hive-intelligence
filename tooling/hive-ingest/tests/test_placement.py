"""Placement: where an element of a record belongs in the corpus. Code finds the candidate cards,
Jev picks, Claude writes the change, and a change that contradicts a card goes to a person. Every
card and row here is invented, and Jev is a fake: no test reaches a network."""
import json
import shutil
from pathlib import Path

import pytest
from hivegen.corrections import correction_to_record
from hivegen.systemone import SystemOnePermanent, SystemOneTransient

from hiveingest import queues
from hiveingest.cli import main
from hiveingest.jobs import JobStore
from hiveingest.ladder import LadderError, LadderStopped
from hiveingest.placement import identifiers
from hiveingest.placement.changes import pending_changes, write_changes
from hiveingest.placement.corpus import PlacementError
from hiveingest.placement.place import place_record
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

def test_claude_decides_what_jev_is_unsure_of_and_reads_the_cards(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(probability=0.5), c.row(1))

    (waiting,) = queues.pending(store, job)["decisions"]
    assert waiting["kind"] == "placement"
    assert waiting["cards"][c.VENDOR_CARD] == str(root / f"{c.VENDOR_CARD}.md")
    assert "probability" not in json.dumps(waiting)
    queues.answer(store, job, [{"id": waiting["id"], "choice": c.VENDOR_CARD,
                                "reason": "the card is about this queue"}])

    placed = c.placements(store, job)[c.row(1)]
    assert (placed["target"], placed["actor"]) == (c.VENDOR_CARD, "claude")


def test_a_claude_answer_against_a_leaning_jev_goes_to_a_person(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(vendor=NEW, probability=0.85), c.row(1))
    (waiting,) = queues.pending(store, job)["decisions"]
    queues.answer(store, job, [{"id": waiting["id"], "choice": c.VENDOR_CARD, "reason": "r"}])

    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement"
    queues.settle(store, job, item["id"], c.VENDOR_CARD, "the vendor card")

    placed = c.placements(store, job)[c.row(1)]
    assert (placed["target"], placed["actor"]) == (c.VENDOR_CARD, "person")


def test_the_draft_of_a_disputed_place_names_the_row_in_its_title(store, tmp_path, root):
    # A record gives many placements, so the file name alone does not tell them apart.
    job = job_of(store, tmp_path, c.VENDOR)
    place(store, job, root, sure(vendor=NEW, probability=0.85), c.row(1))
    (waiting,) = queues.pending(store, job)["decisions"]
    queues.answer(store, job, [{"id": waiting["id"], "choice": c.VENDOR_CARD, "reason": "r"}])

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


def test_a_transient_jev_error_goes_to_claude(store, tmp_path, root):
    job = job_of(store, tmp_path, c.VENDOR)

    summary = place(store, job, root, b.FakeJev(lambda s: SystemOneTransient("429")), c.row(1))

    assert summary["run"] == {"jev_asked": 1, "jev_transient_errors": 1}
    assert summary["waiting_for_claude"] == 1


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


def test_a_claude_duplicate_is_checked_too(store, tmp_path, root):
    job = job_of(store, tmp_path, c.GEAR)
    place(store, job, root, b.FakeJev(lambda s: (NEW, 0.3)), c.row(1))
    (waiting,) = queues.pending(store, job)["decisions"]

    queues.answer(store, job, [{"id": waiting["id"], "choice": DUPLICATE, "reason": "r"}])

    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check"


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
    job = placed_job(store, tmp_path, root)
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


@pytest.mark.parametrize("chooser", ["claude", "code"])
def test_a_place_that_jev_did_not_choose_cannot_be_disputed(store, tmp_path, root, chooser):
    if chooser == "claude":
        job = job_of(store, tmp_path, c.VENDOR)
        place(store, job, root, sure(probability=0.5), c.row(1))
        (asked,) = queues.pending(store, job)["decisions"]
        queues.answer(store, job, [{"id": asked["id"], "choice": c.VENDOR_CARD, "reason": "r"}])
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
