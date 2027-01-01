"""The corrections and memory checks of Hive App, on links to cards it has no version of.

Hive App must run those checks before it publishes, and a reviewer reads what they find. So a
link is judged by the reviewing project's scope and the linked card's kind, and the answer never
says whether another project has a card.
"""

import pytest

from hive.app.corpus_checks import findings
from hive.gen.scripts import memory_lint
from hive.serve.retrieval import Corpus

PROJECT = "cobalt-kites"
OWN = "clients/cobalt-kites/memory"
OTHER = "clients/plum-robots/memory"


def card(kind, extra=""):
    client = "client: cobalt-kites\n" if kind == "memory" else ""
    return f"---\ntype: {kind}\nstatus: approved\n{client}{extra}---\n\nInvented.\n"


def served(tmp_path, cards):
    for name, text in cards.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (tmp_path / "clients").mkdir(exist_ok=True)
    return Corpus(concepts_dir=tmp_path / "concepts", clients_dir=str(tmp_path / "clients"),
                  records_dir="", assets_dir=None, prebuilt=None, max_cards=1, max_chars=1)


def test_a_link_to_a_served_card_must_fit_the_project_and_the_kind_of_card(tmp_path):
    corpus = served(tmp_path, {
        "concepts/paper/fold.md": card("concept"),
        "concepts/paper/corrections/old.md": card("correction", "corrects: paper/fold\n"),
        f"{OWN}/bin.md": card("memory"),
        f"{OTHER}/arm.md": card("memory"),
    })
    edits = {
        f"{OWN}/new": card("memory", f"related: [paper/fold, {OTHER}/arm, {OTHER}/none]\n"
                                     f"supersedes: [{OTHER}/arm]\n"),
        "paper/corrections/new": card("correction", f"corrects: {OWN}/bin\nsupersedes: [paper/fold]\n"),
        "paper/corrections/stacked": card("correction", "corrects: paper/corrections/old\n"),
        "paper/corrections/good": card("correction", "corrects: paper/fold\nsupersedes: [paper/corrections/old]\n"),
    }

    assert findings({}, edits, corpus, PROJECT)["errors"] == [
        f"{OWN}/new: dangling link target '{OTHER}/arm'",
        # The same words for a card that is there and one that is not.
        f"{OWN}/new: dangling link target '{OTHER}/none'",
        f"{OWN}/new: supersedes unknown memory '{OTHER}/arm'",
        f"paper/corrections/new: dangling corrects target '{OWN}/bin'",
        "paper/corrections/new: supersedes unknown correction 'paper/fold'",
        "paper/corrections/stacked: dangling corrects target 'paper/corrections/old'",
    ]


def test_an_export_holds_every_card_so_an_unrecorded_link_dangles():
    edits = {f"{OWN}/new": card("memory", "related: [paper/nowhere]\n")}

    # Publishing to an outbox or GitHub with no served corpus, nothing can tell.
    assert findings({}, edits, None, PROJECT)["errors"] == []
    assert findings({}, edits, None, PROJECT, complete=True)["errors"] == [
        f"{OWN}/new: dangling link target 'paper/nowhere'"]


def test_a_header_the_checks_cannot_use_is_reported_rather_than_stopping_them():
    edits = {f"{OWN}/new": card("memory", "related: [[paper/fold]]\n"),
             "paper/corrections/new": card("correction", "corrects: [paper/fold]\n")}

    assert findings({}, edits, None, PROJECT)["errors"] == [
        f"{OWN}/new: the checks cannot read its header",
        "paper/corrections/new: dangling corrects target '['paper/fold']'",
    ]


@pytest.mark.parametrize("line", [
    "related: false", "related: {}", "supersedes: 0", "tags: false", "tags: [[folding]]",
    "client: [cobalt-kites]", "product: [paper]",
])
def test_one_value_the_checks_cannot_use_does_not_stop_the_run(monkeypatch, line):
    # With a corpus profile the memory check looks each product up in a set.
    monkeypatch.setattr(memory_lint, "ALLOWED_PRODUCTS", {"paper"})
    # A second active memory, so the check also compares the two cards' tags.
    current = {f"{OWN}/bin": card("memory", "product: paper\ntags: [folding]\n")}
    edits = {f"{OWN}/new": card("memory", f"product: paper\n{line}\n")}

    assert findings(current, edits, None, PROJECT)["errors"] == [
        f"{OWN}/new: the checks cannot read its header"]


def test_a_link_to_a_card_with_a_broken_header_says_so_and_not_that_nothing_is_there():
    """A correction of a card whose header cannot be read was reported as pointing to nothing."""
    broken = "---\ntype: concept\ntitle: [\n---\n\nInvented.\n"
    current = {"paper/fold": broken, "paper/corrections/old": broken, f"{OWN}/bin": broken,
               "paper/corrections/before": card("correction", "corrects: paper/fold\n")}
    edits = {
        "paper/corrections/new": card("correction", "corrects: paper/fold\nsupersedes: [paper/corrections/old]\n"),
        "paper/corrections/none": card("correction", "corrects: paper/nowhere\n"),
        # A shared card's check does not tell that a project has a card.
        "paper/corrections/private": card("correction", f"corrects: {OWN}/bin\n"),
        f"{OWN}/new": card("memory", f"related: [paper/fold]\nsupersedes: [{OWN}/bin]\n"),
    }

    assert findings(current, edits, None, PROJECT, complete=True)["errors"] == [
        f"{OWN}/new: the header of link target 'paper/fold' cannot be read",
        f"{OWN}/new: the header of superseded card '{OWN}/bin' cannot be read",
        "paper/corrections/new: the header of corrects target 'paper/fold' cannot be read",
        "paper/corrections/new: the header of superseded card 'paper/corrections/old' cannot be read",
        "paper/corrections/none: dangling corrects target 'paper/nowhere'",
        f"paper/corrections/private: dangling corrects target '{OWN}/bin'",
    ]
    repaired = edits | {"paper/fold": card("concept")}
    assert "paper/corrections/new: the header of corrects target 'paper/fold' cannot be read" not in (
        findings(current, repaired, None, PROJECT, complete=True)["errors"])


def test_an_edit_that_breaks_a_header_is_not_checked_against_the_earlier_card():
    """The card's earlier file stayed in place, so a link to it looked good."""
    current = {"paper/fold": card("concept"), f"{OWN}/old": card("memory")}
    edits = {"paper/fold": "---\ntype: concept\ntitle: [\n---\n\nInvented.\n",
             f"{OWN}/new": card("memory", "related: [paper/fold]\n")}

    assert findings(current, edits, None, PROJECT, complete=True)["errors"] == [
        f"{OWN}/new: the header of link target 'paper/fold' cannot be read",
        "paper/fold: the checks cannot read its header"]


def test_an_unreadable_card_that_a_note_may_never_name_is_still_a_wrong_link():
    """Repairing its header would not make the link valid, so the finding must not ask for that."""
    broken = "---\ntype: concept\ntitle: [\n---\n\nInvented.\n"
    issue = f"clients/{PROJECT}/issues/jam"
    current = {"paper/fold": broken, f"{OWN}/bin": broken, issue: broken}
    edits = {f"{OWN}/new": card("memory", f"related: [{OWN}/bin]\nsupersedes: [paper/fold, {issue}]\n")}

    assert findings(current, edits, None, PROJECT, complete=True)["errors"] == [
        f"{OWN}/new: dangling link target '{OWN}/bin'",
        f"{OWN}/new: supersedes unknown memory '{issue}'",
        f"{OWN}/new: supersedes unknown memory 'paper/fold'"]
