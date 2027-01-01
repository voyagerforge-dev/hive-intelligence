"""`hive cards export-notes`: a corpus becomes plain linked notes that a map or progress tool reads.

The intent: only approved shared cards, `related` and `links` as [[links]], folders by taxonomy
area, one `index.md` section per area, the same notes every time, no link of the export's own that leads
nowhere, and a card's own text kept as written.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from hive.gen.scripts import export_notes

CARDS = {
    "concepts/widget/assembly-process.md": """\
---
type: concept
title: Widget Assembly Process
description: The ordered stages by which a widget is assembled from parts.
product: widget
tags: [assembly]
status: approved
related:
- widget/calibration-routine
---

A widget is assembled in three stages: framing, fitting and sealing.

## Related

- [Widget Calibration Routine](/widget/calibration-routine.md)

# Citations

1. `widget-assembly.md`
""",
    "concepts/widget/calibration-routine.md": """\
---
type: concept
title: Widget Calibration Routine
description: How a widget is calibrated after assembly.
product: widget
status: approved
links:
- to: widget/assembly-process
  kind: needs
- to: widget/db/tables/WIDGET_REGISTRY
  kind: stored_in
- to: widget/torque-settings
  kind: configured_by
---

Calibration runs after sealing. The default tolerance is 0.5 units.
""",
    "concepts/widget/corrections/tolerance-restated.md": """\
---
type: correction
title: Calibration tolerance is 0.25 units [bench standard]
description: The current bench standard is 0.25 units.
corrects: widget/calibration-routine
product: widget
status: approved
---

The default calibration tolerance is 0.25 units.
""",
    "concepts/gadget/routing-rules.md": """\
---
type: concept
title: Gadget Routing Rules
description: Which line a gadget takes.
product: gadget
status: approved
---

Heavy gadgets take the second line.
""",
    "concepts/widget/torque-settings.md": """\
---
type: concept
title: Unreviewed Torque Settings
product: widget
status: draft
---

Draft torque words.
""",
    "concepts/widget/packing.md": """\
---
type: concept
title: Card Without A Status
product: widget
---

Unstamped packing words.
""",
    "concepts/widget/db/tables/WIDGET_REGISTRY.md": """\
---
type: dbobject
title: WIDGET_REGISTRY
status: approved
---

| SERIAL_NO | varchar(32) |
""",
    "clients/northwind/memory/calibration-override.md": """\
---
type: memory
title: Northwind calibrates weekly
status: approved
related:
- widget/calibration-routine
---

Northwind recalibrates every 7 days.
""",
    "clients/northwind/issues/1001-drift.md": """\
---
type: issue
title: Northwind tolerance drift
status: approved
---

Northwind saw drift.
""",
    "taxonomy.widget.commissioning.yaml": """\
concepts:
- id: calibration-routine
  title: Widget Calibration Routine
""",
    "taxonomy.widget.line-work.yaml": """\
concepts:
- id: assembly-process
  title: Widget Assembly Process
""",
    "taxonomy.widget.guesses.draft.yaml": """\
concepts:
- id: assembly-process
  title: Widget Assembly Process
""",
}


def _corpus(root: Path, cards: dict[str, str] = CARDS) -> Path:
    for name, text in cards.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _files(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8")
            for p in folder.rglob("*") if p.is_file()}


def _export(tmp_path: Path, cards: dict[str, str] = CARDS) -> dict[str, str]:
    assert export_notes.main(
        [str(_corpus(tmp_path / "corpus", cards)), str(tmp_path / "notes")]) == 0
    return _files(tmp_path / "notes")


def test_only_approved_shared_cards_are_written_in_folders_by_area(tmp_path):
    notes = _export(tmp_path)

    assert sorted(notes) == [
        "concepts/gadget/routing-rules.md",
        "concepts/widget/commissioning/calibration-routine.md",
        "concepts/widget/commissioning/corrections/tolerance-restated.md",
        "concepts/widget/line-work/assembly-process.md",
        "index.md",
    ]
    everything = "".join(notes.values())
    for private in ("Northwind", "northwind", "Draft torque", "Unreviewed Torque",
                    "Unstamped packing", "WIDGET_REGISTRY"):
        assert private not in everything


def test_the_index_has_one_section_per_area(tmp_path):
    assert _export(tmp_path)["index.md"] == """\
# Index

## gadget

- [[concepts/gadget/routing-rules|Gadget Routing Rules]]

## widget / commissioning

- [[concepts/widget/commissioning/corrections/tolerance-restated|Calibration tolerance is 0.25 units (bench standard)]]
- [[concepts/widget/commissioning/calibration-routine|Widget Calibration Routine]]

## widget / line-work

- [[concepts/widget/line-work/assembly-process|Widget Assembly Process]]
"""


def test_related_links_and_corrections_become_wikilinks_between_notes(tmp_path):
    notes = _export(tmp_path)
    assembly = notes["concepts/widget/line-work/assembly-process.md"]
    calibration = notes["concepts/widget/commissioning/calibration-routine.md"]
    correction = notes["concepts/widget/commissioning/corrections/tolerance-restated.md"]

    assert assembly == """\
---
id: widget/assembly-process
title: Widget Assembly Process
type: concept
description: The ordered stages by which a widget is assembled from parts.
product: widget
tags:
- assembly
---

# Widget Assembly Process

The ordered stages by which a widget is assembled from parts.

A widget is assembled in three stages: framing, fitting and sealing.

# Citations

1. `widget-assembly.md`

## Linked cards

- [[concepts/widget/commissioning/calibration-routine|Widget Calibration Routine]]
"""
    assert calibration.split("## Linked cards\n\n")[1] == (
        "- [[concepts/widget/line-work/assembly-process|Widget Assembly Process]] (needs)\n"
        "- [[concepts/widget/commissioning/corrections/tolerance-restated|"
        "Calibration tolerance is 0.25 units (bench standard)]] (corrected by)\n")
    assert correction.split("## Linked cards\n\n")[1] == (
        "- [[concepts/widget/commissioning/calibration-routine|Widget Calibration Routine]]"
        " (corrects)\n")
    for text in notes.values():
        for target in re.findall(r"\[\[([^\]|]+)", text):
            assert f"{target}.md" in notes


def test_what_was_left_out_is_counted(tmp_path, capsys):
    _export(tmp_path)

    # The draft and the card without a status; the database object and the draft as link targets.
    said = capsys.readouterr().out
    assert "wrote 4 notes in 3 areas" in said
    assert "left out 2 cards" in said
    assert "left out 2 links" in said


def test_a_cards_own_text_is_copied_as_written(tmp_path):
    cards = {"concepts/widget/screens.md": """\
---
type: concept
title: Widget Screens
status: approved
---

## Related

The bench screen opens from the order list. Its filter reads `[[status]]`.
"""}
    assert ("## Related\n\nThe bench screen opens from the order list. Its filter reads `[[status]]`.\n"
            in _export(tmp_path, cards)["concepts/widget/screens.md"])


def test_a_taxonomy_that_names_no_product_covers_every_product(tmp_path):
    cards = CARDS | {"taxonomy.dispatch.yaml": """\
concepts:
- id: routing-rules
  title: Gadget Routing Rules
"""}
    assert "concepts/gadget/dispatch/routing-rules.md" in _export(tmp_path, cards)


def test_the_order_the_file_system_lists_files_in_does_not_change_the_notes(tmp_path, monkeypatch):
    # Two corrections of one card: the corrected note lists them in the order they were read.
    cards = CARDS | {"concepts/widget/corrections/interval-restated.md": """\
---
type: correction
title: Recalibration is every 60 days
corrects: widget/calibration-routine
status: approved
---

The recalibration interval is 60 days.
"""}
    first = _export(tmp_path, cards)
    walk = os.walk

    def backwards(top, **kwargs):
        rows = [(folder, sorted(folders, reverse=True), sorted(names, reverse=True))
                for folder, folders, names in walk(top, **kwargs)]
        return reversed(rows)

    monkeypatch.setattr(export_notes.os, "walk", backwards)
    assert export_notes.main([str(tmp_path / "corpus"), str(tmp_path / "again")]) == 0

    assert _files(tmp_path / "again") == first


@pytest.mark.parametrize(("target", "why"), [
    ("widget/retired-jig", "is not in the corpus"),
    ("widget/db/tables/NO_SUCH_TABLE", "is not in the corpus"),
    ("clients/northwind/memory/calibration-override", "is a client card"),
])
def test_a_link_that_cannot_be_in_the_export_refuses_and_writes_nothing(tmp_path, target, why):
    cards = CARDS | {"concepts/widget/line-check.md": f"""\
---
type: concept
title: Widget Line Check
status: approved
related:
- {target}
---

Check the line.
"""}
    with pytest.raises(SystemExit) as refused:
        _export(tmp_path, cards)

    assert f"widget/line-check links to {target}, which {why}" in str(refused.value)
    assert not (tmp_path / "notes").exists()


def test_a_link_that_only_names_some_file_refuses(tmp_path):
    corpus = tmp_path / "corpus"
    (tmp_path / "elsewhere.md").write_text("Not part of the corpus.\n", encoding="utf-8")
    # Each of these opens a file when read as a path, and none is a card id.
    targets = (str(corpus / "clients/northwind/memory/calibration-override"),
               "./widget/assembly-process", "widget//assembly-process", "widget/log",
               "widget/manual/text", "widget/outside")
    cards = CARDS | {
        "concepts/widget/log.md": "Change log.\n",
        "concepts/widget/manual/record.yaml": "name: manual\n",
        "concepts/widget/manual/text.md": "The text of a record.\n",
        "concepts/widget/line-check.md": "---\ntype: concept\ntitle: Widget Line Check\n"
                                         "status: approved\nrelated:\n"
                                         + "".join(f"- {target}\n" for target in targets)
                                         + "---\n\nCheck the line.\n",
    }
    _corpus(corpus, cards)
    (corpus / "concepts/widget/outside.md").symlink_to(tmp_path / "elsewhere.md")

    with pytest.raises(SystemExit) as refused:
        export_notes.main([str(corpus), str(tmp_path / "notes")])

    for target in targets:
        assert f"widget/line-check links to {target}, which is not in the corpus" in str(
            refused.value)
    assert not (tmp_path / "notes").exists()


def test_a_correction_of_a_card_left_out_is_left_out_with_it(tmp_path, capsys):
    cards = CARDS | {
        "concepts/widget/corrections/torque-restated.md": """\
---
type: correction
title: Torque is 4 units
corrects: widget/torque-settings
status: approved
---

Torque is 4 units.
""",
        "concepts/widget/corrections/torque-restated-again.md": """\
---
type: correction
title: Torque is 5 units
corrects: widget/corrections/torque-restated
status: approved
---

Torque is 5 units.
"""}

    notes = _export(tmp_path, cards)

    assert not [name for name in notes if "torque" in name]
    assert "left out 4 cards" in capsys.readouterr().out


def test_only_taxonomy_files_of_the_corpus_that_name_an_area_place_cards(tmp_path):
    listed = "concepts:\n- id: routing-rules\n"
    corpus = _corpus(tmp_path / "corpus", CARDS | {"taxonomy....yaml": listed})
    (tmp_path / "outside.yaml").write_text(listed, encoding="utf-8")
    (corpus / "taxonomy.gadget.borrowed.yaml").symlink_to(tmp_path / "outside.yaml")
    (corpus / "taxonomy.gadget.folder.yaml").mkdir()

    assert export_notes.main([str(corpus), str(tmp_path / "notes")]) == 0

    assert "concepts/gadget/routing-rules.md" in _files(tmp_path / "notes")


def test_a_card_that_cannot_be_opened_is_refused_by_name(tmp_path):
    corpus = _corpus(tmp_path / "corpus")
    (corpus / "concepts/widget/gone.md").symlink_to(corpus / "concepts/widget/moved-away.md")

    with pytest.raises(SystemExit) as refused:
        export_notes.main([str(corpus), str(tmp_path / "notes")])

    assert "concepts/widget/gone.md cannot be read" in str(refused.value)
    assert not (tmp_path / "notes").exists()


def test_a_card_with_a_date_that_does_not_exist_is_refused_by_name(tmp_path):
    corpus = _corpus(tmp_path / "corpus")
    (corpus / "concepts/widget/late.md").write_text(
        "---\ntype: concept\ntitle: Late\nsince: 2026-02-30\n---\n\nText.\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="concepts/widget/late.md cannot be read"):
        export_notes.main([str(corpus), str(tmp_path / "notes")])


@pytest.mark.parametrize(("name", "why"), [
    ("concepts/widget/Assembly-Process.md",
     "widget/Assembly-Process and widget/assembly-process would be the same note"),
    ("concepts/widget/part#2.md", "widget/part#2 has a name that a [[link]] cannot hold"),
])
def test_a_card_name_that_no_link_could_reach_is_refused(tmp_path, name, why):
    cards = CARDS | {"taxonomy.widget.line-work.yaml": """\
concepts:
- id: assembly-process
- id: Assembly-Process
""", name: """\
---
type: concept
title: Second Card
status: approved
---

Second.
"""}
    with pytest.raises(SystemExit) as refused:
        _export(tmp_path, cards)

    assert why in str(refused.value)
    assert not (tmp_path / "notes").exists()


def test_a_corpus_with_nothing_approved_is_refused_by_name(tmp_path):
    cards = {name: CARDS[name] for name in
             ("concepts/widget/torque-settings.md", "concepts/widget/packing.md")}
    with pytest.raises(SystemExit) as refused:
        _export(tmp_path, cards)

    assert "corpus_dir=" in str(refused.value)
    assert not (tmp_path / "notes").exists()


def test_an_empty_corpus_dir_does_not_mean_the_corpus_you_stand_in(tmp_path, monkeypatch):
    monkeypatch.chdir(_corpus(tmp_path / "corpus"))

    with pytest.raises(SystemExit) as refused:
        export_notes.main(["", str(tmp_path / "notes")])

    assert "corpus_dir is not set" in str(refused.value)
    assert not (tmp_path / "notes").exists()


@pytest.mark.parametrize("notes_dir", ["", "../used", "../corpus/notes"])
def test_notes_are_only_written_to_a_new_folder_outside_the_corpus(tmp_path, monkeypatch, notes_dir):
    corpus = _corpus(tmp_path / "corpus")
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "mine.md").write_text("keep this\n", encoding="utf-8")
    # An empty folder to stand in, where an empty notes_dir read as "." would look writable.
    (tmp_path / "here").mkdir()
    monkeypatch.chdir(tmp_path / "here")
    before = _files(tmp_path)

    with pytest.raises(SystemExit) as refused:
        export_notes.main([str(corpus), notes_dir])

    assert "notes_dir" in str(refused.value)
    assert _files(tmp_path) == before
