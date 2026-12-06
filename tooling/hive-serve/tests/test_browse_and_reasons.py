import json

import anyio
import pytest
import yaml

from hiveserve import tools
from hiveserve.config import Settings
from hiveserve.mcp_app import build_mcp


def _card(base, card_id, **fm):
    path = base / f"{card_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(fm)}---\nInvented card.\n")
    return path


def test_browse_includes_history_and_pages_the_shared_db_tier(tmp_path):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    _card(concepts, "kit/a", title="Kite manual", client="ash",
          sources=[{"kind": "source-doc", "ref": "kite.md"}])
    _card(concepts, "kit/correction", type="correction", status="approved")
    _card(concepts, "kit/db/tables/A", type="dbobject", sources=["Product/KITE.sql"])
    # This deliberately invalid YAML must not be read until its page is selected.
    unparsed = _card(concepts, "kit/db/tables/B", type="dbobject", client="ash")
    unparsed.write_text("---\na: [\n---\n")
    _card(clients, "ash/memory/old", type="concept", client="oak", status="retired",
          since="2026-01-01", until="2026-02-01", timestamp="2026-01-02")
    _card(clients, "ash/issues/new", type="concept", client="oak", status="distilled")
    other = _card(clients, "oak/issues/hidden", status="approved")
    (clients / "ash/issues/alias.md").symlink_to(other)
    (concepts / "kit/alias.md").symlink_to(other)
    _card(concepts, "kit/index")

    shared = tools.list_cards(concepts, clients, limit=2)
    assert [c["type"] for c in shared["cards"]] == ["concept", "correction"]
    assert shared["cards"][0]["client"] is None
    assert shared["cards"][0]["sources"] == [{"kind": "source-doc", "ref": "kite.md"}]
    db = tools.list_cards(concepts, after=shared["next_after"], limit=1)
    assert db["cards"][0]["id"] == db["next_after"] == "kit/db/tables/A"
    assert db["cards"][0]["sources"] == ["Product/KITE.sql"]
    _card(concepts, "kit/db/tables/B", type="dbobject")
    last = tools.list_cards(concepts, kind="dbobject", after=db["next_after"], limit=1)
    assert [c["id"] for c in last["cards"]] == ["kit/db/tables/B"]
    assert last["next_after"] is None

    project = tools.list_cards(concepts, clients, client="ash")
    assert [c["id"] for c in project["cards"]] == ["clients/ash/issues/new", "clients/ash/memory/old"]
    assert [c["type"] for c in project["cards"]] == ["issue", "memory"]
    old = project["cards"][1]
    assert (old["status"], old["since"], old["until"], old["timestamp"], old["client"]) == (
        "retired", "2026-01-01", "2026-02-01", "2026-01-02", "ash")
    assert tools.list_cards(concepts, clients, client="../oak")["cards"] == []
    assert tools.list_cards(concepts, "", client="ash")["cards"] == []
    with pytest.raises(ValueError, match="CONCEPTS_DIR"):
        tools.list_cards("")


def test_reasons_follow_keyless_connector_order_and_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "")
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    _card(concepts, "kit/a", title="Manual", tags=["kite"], product="kit",
          related=["kit/anchor", "kit/cross", "clients/oak/issues/hidden"], regime="A")
    _card(concepts, "kit/anchor", title="Fastener", product="kit", regime="A")
    _card(concepts, "kit/cross", title="Bridle", product="kit", regime="B")
    _card(concepts, "kit/fix", title="Correct kite", type="correction", status="approved",
          corrects="kit/a")
    old = "clients/ash/memory/old"
    new = "clients/ash/issues/new"
    _card(clients, "ash/memory/old", title="Kite", status="superseded", until="2026-02-01",
          since="2026-01-01", product="kit")
    _card(clients, "ash/issues/new", title="Manual", facets={"gear": ["kite"]},
          since="2026-02-01", status="approved", product="kit", supersedes=[old])
    _card(clients, "ash/memory/draft", title="Kite", status="draft", product="kit")
    _card(clients, "ash/memory/bad-date", title="Kite", since="typo", product="kit")
    _card(clients, "ash/issues/retired", title="Kite", status="retired", product="kit")
    _card(clients, "ash/memory/empty", title="Unrelated", status="draft", product="kit")
    _card(clients, "oak/issues/hidden", title="Kite", client="ash", status="retired", product="kit")
    _card(clients, "ash/memory/other-product", title="Kite", status="draft", product="other")

    settings = Settings(concepts_dir=str(concepts), clients_dir=str(clients), tool_profile="retrieval")
    mcp = build_mcp(settings, None)
    kwargs = {"query": "The KITE?", "client": "ash", "product": "kit", "as_of": "2026-02-01"}
    for day in ("2026-01-31", "2026-02-01", None):
        for limit in (1, 20):
            args = {**kwargs, "as_of": day, "limit": limit}
            # Take the actual connector's text JSON reply, not a second test ranker.
            reply = anyio.run(mcp.call_tool, "find_concepts", args)
            blocks = reply[0] if isinstance(reply, tuple) else reply
            wire_hits = [json.loads(block.text) for block in blocks]
            explanation = tools.find_concepts_with_reasons(concepts, clients_dir=clients, **args)
            assert explanation["hits"] == wire_hits
            assert list(explanation["reasons"]) == [hit["id"] for hit in wire_hits]
    current = tools.find_concepts_with_reasons(concepts, clients_dir=clients, **kwargs)
    assert current["hits"][0]["id"] == new
    assert current["reasons"][new]["matched_words"] == ["kite"]
    assert set(current["reasons"][new]) == {"matched_words", "client"}
    excluded = {c["id"]: c for c in current["excluded"]}
    assert {cid.rsplit("/", 1)[-1]: c["reason"] for cid, c in excluded.items()} == {
        "old": "ended", "draft": "not_approved", "bad-date": "invalid_date",
        "retired": "missing_end_date",
    }
    assert excluded[old]["superseded_by"] == [new]
    previous = tools.find_concepts_with_reasons(concepts, clients_dir=clients,
                                               **{**kwargs, "as_of": "2026-01-31"})
    assert previous["hits"][0]["id"] == old
    assert next(c for c in previous["excluded"] if c["id"] == new)["reason"] == "not_yet_effective"
    shared = tools.find_concepts_with_reasons(concepts, clients_dir=clients,
                                             **{**kwargs, "client": None})
    assert shared["excluded"] == []

    bundle = tools.resolve_cards(concepts, ["kit/a"], clients_dir=clients, client="ash")
    explained = tools.resolve_cards(concepts, ["kit/a"], clients_dir=clients, client="ash",
                                    include_reasons=True)
    assert explained.pop("links") == {
        "kit/anchor": {"from_id": "kit/a", "kind": "related"},
        "kit/fix": {"from_id": "kit/a", "kind": "corrects"},
    }
    assert bundle == explained


def test_live_connector_still_serves_aliases_and_shared_clients_namespace(tmp_path):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    real = _card(concepts, "kit/real", title="Kite manual", product="kit")
    (concepts / "kit/alias.md").symlink_to(real)
    _card(concepts, "clients/ash/issues/shared", title="Kite ticket", type="issue", product="kit")
    outside = _card(tmp_path / "elsewhere", "secret", title="Secret")
    (concepts / "kit/escape.md").symlink_to(outside)

    assert "Kite manual" in tools.get_card_text(concepts, "kit/alias")
    assert "Kite ticket" in tools.get_card_text(concepts, "clients/ash/issues/shared")
    assert {h["id"] for h in tools.find_concepts(concepts, "kite")} >= {"kit/real", "kit/alias"}
    assert tools.resolve_cards(concepts, ["kit/alias"])["card_ids"] == ["kit/alias"]
    assert "kit/escape" not in {h["id"] for h in tools.find_concepts(concepts, "secret")}
    assert "kit/escape" not in {h["id"] for h in tools.list_concepts(concepts)}
    for hidden in ("kit/escape", "kit/../../elsewhere/secret", "../elsewhere/secret"):
        assert tools.get_card_text(concepts, hidden).startswith("No card found")
        assert tools.resolve_cards(concepts, [hidden])["card_ids"] == []

    browsed = [c["id"] for c in tools.list_cards(concepts, clients)["cards"]]
    assert browsed == ["kit/real"]
