"""Offline unit tests for deterministic cross-tier link building and quote verification."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from hivegen.systemone import SystemOneTransient

from hiveingest.cli import main
from hiveingest.ladder import LadderError
from hiveingest.links import LinkBuildError, build_links, verify_proposed_link


def _write_card(root: Path, rel_id: str, fm: dict, body: str = "Body text.\n") -> Path:
    path = root / f"{rel_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(fm, sort_keys=False)}---\n\n{body}", encoding="utf-8")
    return path


def _read_fm(path: Path) -> dict:
    parts = path.read_text(encoding="utf-8").split("---", 2)
    return yaml.safe_load(parts[1]) or {}


def _build_synthetic_corpus(tmp_path: Path) -> Path:
    concepts = tmp_path / "concepts"
    # Concept card referencing a module, a parent how-to, and mentioning a camelCase schema name.
    _write_card(
        concepts,
        "acme/order-lifecycle",
        {
            "type": "concept",
            "title": "Order Lifecycle",
            "description": "How orders move from creation to dispatch.",
            "product": "acme",
            "regime": "ops",
            "related": [
                "acme/db/modules/orders/OrderApi",
                "acme/db/howto/orders/create-order",
            ],
            "links": [
                {
                    "to": "acme/manual-note",
                    "kind": "needs",
                    "source": "Manual verified citation kept verbatim.",
                }
            ],
        },
        "The lifecycle persists header rows in OrderHeader and line rows in `Order`.\n",
    )
    _write_card(
        concepts,
        "acme/manual-note",
        {"type": "concept", "title": "Manual Note", "product": "acme", "regime": "ops"},
    )
    # Sibling troubleshooting and configuration cards linking back to order-lifecycle.
    _write_card(
        concepts,
        "acme/order-troubleshooting",
        {
            "type": "concept",
            "doc_type": "troubleshooting",
            "title": "Order Troubleshooting",
            "product": "acme",
            "regime": "ops",
            "related": ["acme/order-lifecycle"],
        },
        "Diagnose stuck orders.\n",
    )
    _write_card(
        concepts,
        "acme/order-configuration",
        {
            "type": "concept",
            "concept_kind": "configuration",
            "title": "Order Configuration",
            "product": "acme",
            "regime": "ops",
            "related": ["acme/order-lifecycle"],
        },
        "Configure order release limits.\n",
    )
    # Cross-regime troubleshooting card: must NOT add a reverse link onto ops concept.
    _write_card(
        concepts,
        "acme/legacy-troubleshooting",
        {
            "type": "concept",
            "doc_type": "troubleshooting",
            "title": "Legacy Troubleshooting",
            "product": "acme",
            "regime": "traditional",
            "related": ["acme/order-lifecycle"],
        },
        "Traditional regime errors.\n",
    )
    # DB tier: module, compact schemas, a split schema part (must be ignored), and parent+child howto.
    _write_card(
        concepts,
        "acme/db/modules/orders/OrderApi",
        {
            "type": "dbobject",
            "kind": "module",
            "product": "acme",
            "related": ["acme/db/schemas/orders/Order"],
        },
    )
    _write_card(
        concepts,
        "acme/db/schemas/orders/Order",
        {"type": "dbobject", "kind": "schema", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/db/schemas/orders/OrderHeader~a1b2c3d4",
        {"type": "dbobject", "kind": "schema", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/db/schemas/orders/OrderHeader~part-001",
        {"type": "dbobject", "kind": "schema", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/db/howto/orders/create-order",
        {"type": "dbobject", "kind": "howto", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/db/howto/orders/create-order--validate",
        {"type": "dbobject", "kind": "howto", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/db/howto/orders/create-order--commit",
        {"type": "dbobject", "kind": "howto", "product": "acme"},
    )
    return tmp_path


def test_build_links_deterministic_cross_tier_reverse_and_idempotent(tmp_path):
    corpus = _build_synthetic_corpus(tmp_path)
    card_path = corpus / "concepts" / "acme" / "order-lifecycle.md"
    original_body = card_path.read_text(encoding="utf-8").split("---", 2)[2]

    # Dry run reports changes without modifying files on disk.
    dry = build_links(corpus, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["cards_updated"] == 1
    assert dry["links_added"] == 6
    assert len(_read_fm(card_path)["links"]) == 1

    # Real run writes deterministic typed links and preserves manual link + body verbatim.
    res = build_links(corpus)
    assert res["dry_run"] is False
    assert res["cards_updated"] == 1
    assert res["links_added"] == 6
    assert res["by_kind"] == {
        "configured_by": 1,
        "diagnosed_by": 1,
        "exposed_by": 2,
        "stored_in": 2,
    }

    fm = _read_fm(card_path)
    # Original manual link with source citation is preserved first.
    assert fm["links"][0] == {
        "to": "acme/manual-note",
        "kind": "needs",
        "source": "Manual verified citation kept verbatim.",
    }
    pairs = {(e["to"], e["kind"]) for e in fm["links"]}
    assert pairs == {
        ("acme/manual-note", "needs"),
        ("acme/db/schemas/orders/Order", "stored_in"),
        ("acme/db/schemas/orders/OrderHeader~a1b2c3d4", "stored_in"),
        ("acme/db/howto/orders/create-order--commit", "exposed_by"),
        ("acme/db/howto/orders/create-order--validate", "exposed_by"),
        ("acme/order-troubleshooting", "diagnosed_by"),
        ("acme/order-configuration", "configured_by"),
    }
    # Split part fragment and cross-regime troubleshooting card were excluded.
    assert not any("~part-" in e["to"] for e in fm["links"])
    assert not any(e["to"] == "acme/legacy-troubleshooting" for e in fm["links"])
    # Legacy related list and card body are preserved intact.
    assert fm["related"] == [
        "acme/db/modules/orders/OrderApi",
        "acme/db/howto/orders/create-order",
    ]
    assert card_path.read_text(encoding="utf-8").split("---", 2)[2] == original_body

    # Running a second time is a no-op (idempotent).
    again = build_links(corpus)
    assert again["cards_updated"] == 0
    assert again["links_added"] == 0


def test_build_links_refuses_empty_or_missing_corpus(tmp_path):
    with pytest.raises(LinkBuildError, match="empty"):
        build_links("")
    with pytest.raises(LinkBuildError, match="not an existing directory"):
        build_links(tmp_path / "does-not-exist")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(LinkBuildError, match="no cards found"):
        build_links(empty_dir)


def test_cli_build_links_runs_and_prints_json(tmp_path, capsys):
    corpus = _build_synthetic_corpus(tmp_path)
    rc = main(["build-links", str(corpus), "--dry-run", "--product", "acme"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["links_added"] == 6

    rc_bad = main(["build-links", str(tmp_path / "missing")])
    assert rc_bad == 1
    assert "error:" in capsys.readouterr().err


def test_verify_proposed_link_deterministic_quote_checks():
    source_text = (
        "When allocation runs, the batch job reads the\n"
        "tolerance threshold from the calibration profile before sealing."
    )
    exact = verify_proposed_link(
        "widgets/allocation",
        "widgets/calibration-profile",
        "needs",
        "tolerance threshold from the calibration profile",
        source_text,
    )
    assert exact.verified is True
    assert exact.actor == "code"
    assert exact.quote_matched is True
    assert exact.match_mode == "exact"

    normalized = verify_proposed_link(
        "widgets/allocation",
        "widgets/calibration-profile",
        "needs",
        "reads the   tolerance threshold",
        source_text,
    )
    assert normalized.verified is True
    assert normalized.match_mode == "normalized_whitespace"

    missing = verify_proposed_link(
        "widgets/allocation",
        "widgets/calibration-profile",
        "needs",
        "invented quote not in source",
        source_text,
    )
    assert missing.verified is False
    assert missing.quote_matched is False

    for bad_kind in ("creates", "precedes", "triggers", "unknown"):
        bad = verify_proposed_link(
            "widgets/allocation",
            "widgets/calibration-profile",
            bad_kind,
            "tolerance threshold",
            source_text,
        )
        assert bad.verified is False
        assert bad_kind in bad.reason


def test_verify_proposed_link_optional_jev_check_with_offline_fake():
    source_text = "Retry policy overrides the default timeout rule for wave sealing."

    class _FakeSystemOne:
        def __init__(self, reply=None, error=None):
            self.reply = reply
            self.error = error
            self.calls = []

        def ask(self, state, questions, *, model):
            self.calls.append((state, questions, model))
            if self.error is not None:
                raise self.error
            return self.reply

    # Quote not in source fails closed before calling Jev.
    unused = _FakeSystemOne(reply={"answers": {"link_supported": {"type": "noul", "noul": 0.99}}})
    no_quote = verify_proposed_link(
        "widgets/retry",
        "widgets/timeout",
        "contradicts",
        "not present in source",
        source_text,
        client=unused,
    )
    assert no_quote.verified is False
    assert unused.calls == []

    # High confidence (>= 0.93 calibrated floor) verifies the link.
    high = _FakeSystemOne(reply={"answers": {"link_supported": {"type": "noul", "noul": 0.97}}})
    ok = verify_proposed_link(
        "widgets/retry",
        "widgets/timeout",
        "contradicts",
        "Retry policy overrides the default timeout rule",
        source_text,
        target_title="Default Timeout Rule",
        client=high,
    )
    assert ok.verified is True
    assert ok.actor == "jev"
    assert ok.jev_verdict == "supported"
    assert ok.jev_probability == pytest.approx(0.97)
    assert len(high.calls) == 1

    # Low confidence (<= 0.07) rejects the link.
    low = _FakeSystemOne(reply={"answers": {"link_supported": {"type": "noul", "noul": 0.02}}})
    rej = verify_proposed_link(
        "widgets/retry",
        "widgets/timeout",
        "contradicts",
        "Retry policy overrides the default timeout rule",
        source_text,
        client=low,
    )
    assert rej.verified is False
    assert rej.jev_verdict == "unsupported"

    # Middle probability fails closed as uncertain.
    mid = _FakeSystemOne(reply={"answers": {"link_supported": {"type": "noul", "noul": 0.72}}})
    unc = verify_proposed_link(
        "widgets/retry",
        "widgets/timeout",
        "contradicts",
        "Retry policy overrides the default timeout rule",
        source_text,
        client=mid,
    )
    assert unc.verified is False
    assert unc.jev_verdict == "uncertain"

    # Transient Jev failure fails closed.
    err = _FakeSystemOne(error=SystemOneTransient("529 overloaded"))
    failed = verify_proposed_link(
        "widgets/retry",
        "widgets/timeout",
        "contradicts",
        "Retry policy overrides the default timeout rule",
        source_text,
        client=err,
    )
    assert failed.verified is False
    assert failed.jev_verdict == "failed"

    # Floating alias or uncalibrated model is refused by the calibrated ladder check.
    with pytest.raises(LadderError):
        verify_proposed_link(
            "widgets/retry",
            "widgets/timeout",
            "contradicts",
            "Retry policy overrides the default timeout rule",
            source_text,
            client=high,
            model="jev-latest",
        )
