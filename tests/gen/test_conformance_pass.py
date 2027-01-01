"""Conformance must leave unchanged cards untouched, not merely byte-identical.

The regression is an unconditional write that changes modification times on every
pass. These local cards use the public widget fixture's content and card shape;
no private corpus or model is needed to exercise the filesystem boundary.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hive.gen.scripts import conformance_pass

PLAIN_CARD = """---
type: concept
title: Widget Assembly Process
resource: /card/widget/assembly-process
---

A widget is assembled in three stages: framing, fitting and sealing.
"""
UNCONFORMED_CARD = """---
type: concept
title: Widget Calibration Routine
resource: ''
distilled_at: '2026-07-09'
related:
- widget/assembly-process
sources:
- kind: fixture-doc
  ref: widget-calibration.md
---

Calibration runs after sealing. The default tolerance is 0.5 units.
"""
CONFORMED_CARD = """---
type: concept
title: Widget Calibration Routine
resource: /card/widget/calibration-routine
distilled_at: '2026-07-09'
timestamp: '2026-07-09'
related:
- widget/assembly-process
sources:
- kind: fixture-doc
  ref: widget-calibration.md
---

Calibration runs after sealing. The default tolerance is 0.5 units.

## Related

- [Widget Assembly Process](/widget/assembly-process.md)

# Citations

1. `widget-calibration.md`
"""


def _write_card(path: Path, text: str) -> tuple[bytes, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    stat = path.stat()
    # Backdate instead of sleeping so even a coarse filesystem detects a rewrite.
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns - 60_000_000_000))
    return path.read_bytes(), path.stat().st_mtime_ns


@pytest.mark.parametrize("generated_sections", [False, True], ids=["plain", "related-citations"])
def test_unchanged_cards_keep_content_and_mtime(tmp_path, monkeypatch, generated_sections):
    """Owns the no-write regression for cards with and without generated sections."""
    monkeypatch.setattr(conformance_pass, "BASE_URL", "/card")
    cards = {tmp_path / "widget/assembly-process.md": PLAIN_CARD}
    if generated_sections:
        cards[tmp_path / "widget/calibration-routine.md"] = CONFORMED_CARD
    before = {path: _write_card(path, text) for path, text in cards.items()}

    for _ in range(2):
        assert conformance_pass.main([str(tmp_path)]) == 0
        for path, (content, mtime_ns) in before.items():
            assert path.read_bytes() == content
            assert path.stat().st_mtime_ns == mtime_ns, f"unchanged card was rewritten: {path}"


def test_changed_card_is_normalized_once_in_a_mixed_corpus(tmp_path, monkeypatch, capsys):
    """Owns required normalization and processed counts when unchanged cards are skipped."""
    monkeypatch.setattr(conformance_pass, "BASE_URL", "/card")
    neighbor = tmp_path / "widget/assembly-process.md"
    neighbor_content, neighbor_mtime = _write_card(neighbor, PLAIN_CARD)
    card = tmp_path / "widget/calibration-routine.md"
    _, original_mtime = _write_card(card, UNCONFORMED_CARD)

    assert conformance_pass.main([str(tmp_path)]) == 0
    assert card.read_bytes() == CONFORMED_CARD.encode()
    assert card.stat().st_mtime_ns != original_mtime
    assert neighbor.read_bytes() == neighbor_content
    assert neighbor.stat().st_mtime_ns == neighbor_mtime
    assert capsys.readouterr().out == (
        "processed 2 cards | Related sections 1 | Citations sections 1\n")

    # A coarse clock must not hide a second write immediately after normalization.
    stat = card.stat()
    os.utime(card, ns=(stat.st_atime_ns, original_mtime))
    normalized_mtime = card.stat().st_mtime_ns
    assert conformance_pass.main([str(tmp_path)]) == 0
    assert card.read_bytes() == CONFORMED_CARD.encode()
    assert card.stat().st_mtime_ns == normalized_mtime
    assert capsys.readouterr().out == (
        "processed 2 cards | Related sections 1 | Citations sections 1\n")


@pytest.mark.parametrize(
    "link_keys",
    [
        "links:\n- to: widget/assembly-process\n  kind: configured_by\n",
        (
            "links:\n- to: widget/assembly-process\n  kind: configured_by\n"
            "related:\n- widget/framing\n"
        ),
    ],
    ids=["typed-only", "typed-and-related"],
)
def test_related_section_renders_typed_and_legacy_targets(tmp_path, link_keys):
    _write_card(tmp_path / "widget/assembly-process.md", PLAIN_CARD)
    _write_card(tmp_path / "widget/framing.md", "---\ntype: concept\ntitle: Framing\n---\n\nx\n")
    card = tmp_path / "widget/calibration-routine.md"
    _write_card(card, f"---\ntype: concept\ntitle: Calibration\n{link_keys}---\n\nBody.\n")

    assert conformance_pass.main([str(tmp_path)]) == 0

    expected = "## Related\n\n- [Widget Assembly Process](/widget/assembly-process.md)\n"
    if "related:" in link_keys:
        expected += "- [Framing](/widget/framing.md)\n"
    assert card.read_text().split("Body.\n\n", 1)[1] == expected
