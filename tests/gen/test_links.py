from hive.gen.links import (
    LINK_KIND_SET,
    LINK_KINDS,
    extract_link_targets,
    extract_typed_links,
    validate_link_entries,
)
from hive.gen.promote import validate_card


def test_closed_seven_kind_vocabulary():
    assert LINK_KINDS == (
        "stored_in",
        "exposed_by",
        "configured_by",
        "diagnosed_by",
        "contradicts",
        "part_of",
        "needs",
    )
    assert len(LINK_KINDS) == 7
    assert LINK_KIND_SET == frozenset(LINK_KINDS)
    for forbidden in ("creates", "precedes", "triggers"):
        assert forbidden not in LINK_KIND_SET


def test_extract_typed_links_supports_links_related_and_both():
    fm_typed = {
        "links": [
            {"to": "widgets/db/schemas/core/Order", "kind": "stored_in", "source": "Order table"},
            {"to": "widgets/setup", "kind": "configured_by"},
        ]
    }
    assert extract_typed_links(fm_typed) == [
        ("widgets/db/schemas/core/Order", "stored_in", "Order table"),
        ("widgets/setup", "configured_by", ""),
    ]
    assert extract_link_targets(fm_typed) == ["widgets/db/schemas/core/Order", "widgets/setup"]

    fm_legacy = {"related": ["widgets/a", "widgets/b"]}
    assert extract_typed_links(fm_legacy) == [
        ("widgets/a", "related", ""),
        ("widgets/b", "related", ""),
    ]
    assert extract_link_targets(fm_legacy) == ["widgets/a", "widgets/b"]

    fm_both = {
        "links": [{"to": "widgets/a", "kind": "needs", "source": "Needs A."}],
        "related": ["widgets/a", "widgets/b"],
    }
    assert extract_typed_links(fm_both) == [
        ("widgets/a", "needs", "Needs A."),
        ("widgets/b", "related", ""),
    ]
    assert extract_link_targets(fm_both) == ["widgets/a", "widgets/b"]


def test_validate_link_entries_accepts_valid_and_rejects_bad():
    valid, errors = validate_link_entries(
        [{"to": "widgets/a", "kind": "stored_in", "source": "Stored in A."}],
        label="widgets/hub",
    )
    assert errors == []
    assert valid == [("widgets/a", "stored_in", "Stored in A.")]

    valid_bad, errors_bad = validate_link_entries(
        [
            {"to": "widgets/a", "kind": "creates"},
            {"to": "", "kind": "needs"},
            {"to": "widgets/b", "kind": "part_of", "source": 123},
            "not-a-dict",
        ],
        label="widgets/hub",
    )
    assert valid_bad == []
    assert len(errors_bad) == 4
    assert any("creates" in e for e in errors_bad)
    assert any("non-empty string 'to'" in e for e in errors_bad)
    assert any("'source'" in e for e in errors_bad)
    assert any("mapping" in e for e in errors_bad)


def test_promote_validate_card_accepts_typed_links_without_related():
    card = (
        "---\ntype: concept\ntitle: Wave\ndescription: d\ntags: [w]\nresource: bench\n"
        "sources: []\nlinks:\n  - to: gadgets/replenishment\n    kind: needs\n"
        "distilled_at: 2026-06-29\nstatus: approved\n---\n\nBody\n"
    )
    assert validate_card(card, {"gadgets/replenishment"}) == []
    bad_kind = card.replace("kind: needs", "kind: triggers")
    errs = validate_card(bad_kind, {"gadgets/replenishment"})
    assert any("triggers" in e for e in errs)
