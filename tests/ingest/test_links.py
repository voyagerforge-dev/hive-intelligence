"""Offline unit tests for deterministic cross-tier link building and quote verification."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hive.ingest.cli import main
from hive.ingest.links import LinkBuildError, build_links, verify_proposed_link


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

    # The default run proposes links without modifying files on disk.
    proposed = build_links(corpus)
    assert proposed["applied"] is False
    assert proposed["cards_proposed"] == 1
    assert proposed["links_proposed"] == 6
    assert len(_read_fm(card_path)["links"]) == 1

    # Applying writes the proposed links and preserves manual link + body verbatim.
    res = build_links(corpus, apply=True)
    assert res["applied"] is True
    assert res["proposals"] == proposed["proposals"]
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
    assert build_links(corpus, apply=True)["proposals"] == []


def test_build_links_never_treats_its_own_links_as_evidence(tmp_path):
    concepts = tmp_path / "concepts"
    _write_card(
        concepts,
        "acme/order-troubleshooting",
        {"type": "concept", "doc_type": "troubleshooting", "product": "acme",
         "related": ["acme/order-configuration"]},
    )
    _write_card(
        concepts,
        "acme/order-configuration",
        {"type": "concept", "concept_kind": "configuration", "product": "acme"},
    )
    _write_card(
        concepts,
        "acme/order-entry",
        {"type": "concept", "product": "acme"},
        "Rows live in OrderHeader for each Customer.\n",
    )
    for name in ("OrderHeader", "Customer"):
        _write_card(
            concepts,
            f"acme/db/schemas/orders/{name}",
            {"type": "dbobject", "kind": "schema", "product": "acme"},
        )

    first = build_links(tmp_path, apply=True)
    assert first["by_kind"] == {"diagnosed_by": 1, "stored_in": 1}
    assert build_links(tmp_path)["proposals"] == []


def test_build_links_reads_reverse_role_from_the_leaf_slug_only(tmp_path):
    concepts = tmp_path / "concepts"
    for source in ("acme/setup/overview", "acme/diagnostics/glossary"):
        _write_card(
            concepts,
            source,
            {"type": "concept", "product": "acme", "related": ["acme/order-lifecycle"]},
        )
    _write_card(concepts, "acme/order-lifecycle", {"type": "concept", "product": "acme"})

    assert build_links(tmp_path)["proposals"] == []


_SCHEMA_ID = "acme/db/schemas/orders/Order"
_ADDED = f"- to: {_SCHEMA_ID}\n  kind: stored_in\n"
_HEAD = (
    "---\n"
    "# owner: orders team\n"
    "type: concept\n"
    "product: acme\n"
    "tags: [alpha, beta]\n"
    "description: 'A long description that a re-serialised frontmatter block would fold onto "
    "several lines because it is wider than one hundred columns.'\n"
    f"related: [{_SCHEMA_ID}]\n"
)
_TAIL = "---\n\nBody stays.\n"
_MANUAL = (
    "links:\n"
    "  # verified by hand\n"
    '  - to: acme/manual\n'
    "    kind: needs\n"
    '    source: "Kept quote."\n'
    "  - acme/bare-entry\n"
)
_INDENTED = f"  - to: {_SCHEMA_ID}\n    kind: stored_in\n"
_AFTER = "\n# about the title\ntitle: Orders\n"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (_HEAD + _TAIL, _HEAD + "links:\n" + _ADDED + _TAIL),
        (_HEAD + _MANUAL + _AFTER + _TAIL, _HEAD + _MANUAL + _INDENTED + _AFTER + _TAIL),
        (_HEAD + "links: []\n" + _AFTER + _TAIL, _HEAD + "links:\n" + _ADDED + _AFTER + _TAIL),
        (_HEAD + "links:\n" + _AFTER + _TAIL, _HEAD + "links:\n" + _ADDED + _AFTER + _TAIL),
    ],
    ids=["no-links", "block-list", "empty-flow-list", "null"],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_build_links_changes_only_the_links_block(tmp_path, before, after, newline):
    concepts = tmp_path / "concepts"
    _write_card(concepts, _SCHEMA_ID, {"type": "dbobject", "kind": "schema", "product": "acme"})
    card = concepts / "acme" / "orders.md"
    card.write_bytes(before.replace("\n", newline).encode())
    card.chmod(0o640)

    assert build_links(tmp_path, apply=True)["links_proposed"] == 1
    assert card.read_bytes() == after.replace("\n", newline).encode()
    assert card.stat().st_mode & 0o777 == 0o640


def test_build_links_apply_leaves_every_card_whole_when_a_write_fails(tmp_path, monkeypatch):
    concepts = tmp_path / "concepts"
    _write_card(concepts, _SCHEMA_ID, {"type": "dbobject", "kind": "schema", "product": "acme"})
    for name in ("a-first", "b-second"):
        _write_card(
            concepts, f"acme/{name}", {"type": "concept", "product": "acme", "related": [_SCHEMA_ID]}
        )

    def snapshot() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    originals = snapshot()
    write_bytes = Path.write_bytes
    written: list[Path] = []

    def disk_fills_on_second_write(path: Path, data: bytes) -> int:
        written.append(path)
        if len(written) == 2:
            write_bytes(path, data[:10])
            raise OSError("No space left on device")
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", disk_fills_on_second_write)
    with pytest.raises(OSError, match="No space left"):
        build_links(tmp_path, apply=True)
    assert snapshot() == originals


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "front",
    [
        "type: concept\nproduct: acme\nrelated: [acme/db/schemas/orders/Order]\nlinks: acme/manual\n",
        "{type: concept, product: acme, related: [acme/db/schemas/orders/Order]}\n",
    ],
    ids=["links-not-a-list", "flow-mapping-frontmatter"],
)
def test_build_links_refuses_unwritable_card_before_writing_any(tmp_path, front, apply):
    concepts = tmp_path / "concepts"
    _write_card(concepts, _SCHEMA_ID, {"type": "dbobject", "kind": "schema", "product": "acme"})
    good = _write_card(
        concepts, "acme/a-good", {"type": "concept", "product": "acme", "related": [_SCHEMA_ID]}
    )
    bad = concepts / "acme" / "z-bad.md"
    bad.write_text(f"---\n{front}---\n", encoding="utf-8")
    originals = (good.read_bytes(), bad.read_bytes())

    with pytest.raises(LinkBuildError, match="z-bad"):
        build_links(tmp_path, apply=apply)
    assert (good.read_bytes(), bad.read_bytes()) == originals


def test_build_links_refuses_empty_or_missing_corpus(tmp_path):
    with pytest.raises(LinkBuildError, match="empty"):
        build_links("")
    with pytest.raises(LinkBuildError, match="no concepts/ directory"):
        build_links(tmp_path / "does-not-exist")
    (tmp_path / "empty" / "concepts").mkdir(parents=True)
    with pytest.raises(LinkBuildError, match="no cards found"):
        build_links(tmp_path / "empty")


@pytest.mark.parametrize("given", [".", "concepts"], ids=["parent-folder", "concepts-folder"])
def test_build_links_refuses_a_directory_without_concepts(tmp_path, given):
    corpus = _build_synthetic_corpus(tmp_path / "corpus")
    path = tmp_path if given == "." else corpus / given
    originals = {card: card.read_bytes() for card in corpus.rglob("*.md")}

    with pytest.raises(LinkBuildError, match="no concepts/ directory"):
        build_links(path, apply=True)
    assert {card: card.read_bytes() for card in corpus.rglob("*.md")} == originals


def test_cli_build_links_writes_only_with_apply(tmp_path, capsys):
    corpus = _build_synthetic_corpus(tmp_path)
    changed = corpus / "concepts" / "acme" / "order-lifecycle.md"

    def snapshot() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in corpus.rglob("*.md")}

    def run(*flags: str) -> dict:
        assert main(["build-links", str(corpus), *flags]) == 0
        return json.loads(capsys.readouterr().out)

    original = snapshot()
    proposed = run()
    assert proposed["applied"] is False
    assert proposed["links_proposed"] == 6
    assert [p["card_id"] for p in proposed["proposals"]] == ["acme/order-lifecycle"]
    assert snapshot() == original

    assert run("--apply")["applied"] is True
    applied = snapshot()
    assert {path for path in applied if applied[path] != original[path]} == {changed}

    assert run("--apply")["proposals"] == []
    assert snapshot() == applied

    assert main(["build-links", str(tmp_path / "missing")]) == 1
    assert "error:" in capsys.readouterr().err


def test_verify_proposed_link_deterministic_quote_checks():
    source_text = (
        "When allocation runs, the batch job reads the\n"
        "tolerance threshold from the calibration profile before sealing."
    )
    target = "widgets/calibration-profile"

    exact = verify_proposed_link(
        target, "needs", "tolerance threshold from the calibration profile", source_text
    )
    assert exact.verified is True

    rewrapped = verify_proposed_link(target, "needs", "reads the tolerance threshold", source_text)
    assert rewrapped.verified is False

    missing = verify_proposed_link(target, "needs", "invented quote not in source", source_text)
    assert missing.verified is False

    for bad_kind in ("creates", "precedes", "triggers", "unknown"):
        bad = verify_proposed_link(target, bad_kind, "tolerance threshold", source_text)
        assert bad.verified is False
        assert bad_kind in bad.reason

    assert verify_proposed_link(" ", "needs", "tolerance threshold", source_text).verified is False
    assert verify_proposed_link(target, "needs", "  ", source_text).verified is False
