"""Tests for typed `links:` handling, query-ranked resolution, and source-budget exclusion."""
from __future__ import annotations

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hiveserve import agent, tools
from hiveserve.app import build_rest_router
from hiveserve.candidates import build_union
from hiveserve.config import Settings
from hiveserve.index import render_crosslinks
from hiveserve.resolver import _target_tier_rank, load_index, resolve


def _write_card(base, card_id: str, fm: dict, body: str = "Card body.\n"):
    path = base / f"{card_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(fm, sort_keys=False)}---\n\n{body}")
    return path


def test_load_index_unions_links_and_related_for_candidate_expansion(tmp_path):
    _write_card(
        tmp_path,
        "widgets/hub",
        {
            "title": "Hub",
            "description": "throttle control hub",
            "product": "widgets",
            "concept_kind": "process",
            "links": [
                {"to": "widgets/schema-note", "kind": "stored_in", "source": "Stored in schema."},
                {"to": "widgets/config-note", "kind": "configured_by"},
            ],
            "related": ["widgets/config-note", "widgets/legacy-note"],
        },
    )
    _write_card(
        tmp_path,
        "widgets/schema-note",
        {"title": "Schema Note", "description": "unrelated wording", "product": "widgets"},
    )
    _write_card(
        tmp_path,
        "widgets/config-note",
        {"title": "Config Note", "description": "unrelated wording", "product": "widgets"},
    )
    _write_card(
        tmp_path,
        "widgets/legacy-note",
        {"title": "Legacy Note", "description": "unrelated wording", "product": "widgets"},
    )

    index = load_index(tmp_path)
    by_id = {c["id"]: c for c in index}
    assert by_id["widgets/hub"]["related"] == [
        "widgets/schema-note",
        "widgets/config-note",
        "widgets/legacy-note",
    ]
    # concept_kind stays authoring metadata only: never injected into selector index or search rows.
    assert "concept_kind" not in by_id["widgets/hub"]
    assert "[kind:" not in agent._index_text(index)
    hits = tools.find_concepts(tmp_path, "throttle control hub")
    assert hits and "concept_kind" not in hits[0]

    union_ids = {c["id"] for c in build_union(index, "throttle control hub", product="widgets")}
    assert {"widgets/hub", "widgets/schema-note", "widgets/config-note", "widgets/legacy-note"} <= union_ids


def test_render_crosslinks_uses_typed_links_and_preserves_idempotency():
    card = (
        "---\n"
        "title: Alpha\n"
        "description: alpha\n"
        "links:\n"
        "  - to: widgets/beta\n"
        "    kind: stored_in\n"
        "  - to: widgets/gamma\n"
        "    kind: needs\n"
        "related:\n"
        "  - widgets/beta\n"
        "  - widgets/delta\n"
        "---\n\n"
        "Alpha body.\n"
    )
    titles = {"widgets/beta": "Beta", "widgets/gamma": "Gamma", "widgets/delta": "Delta"}
    rendered = render_crosslinks(card, titles)
    assert "## Related\n\n- [Beta](./widgets/beta.md)\n- [Gamma](./widgets/gamma.md)\n- [Delta](./widgets/delta.md)\n" in rendered
    assert render_crosslinks(rendered, titles) == rendered


def test_resolve_emits_typed_markers_and_reasons_without_altering_legacy_related(tmp_path):
    _write_card(
        tmp_path,
        "widgets/hub",
        {
            "title": "Hub",
            "description": "hub",
            "links": [
                {"to": "widgets/schema", "kind": "stored_in", "source": "Stored in widgets/schema."},
            ],
            "related": ["widgets/legacy"],
        },
        "Hub body.\n",
    )
    _write_card(tmp_path, "widgets/schema", {"title": "Schema", "description": "s"}, "Schema body.\n")
    _write_card(tmp_path, "widgets/legacy", {"title": "Legacy", "description": "l"}, "Legacy body.\n")

    reasons: dict[str, dict] = {}
    out = resolve(tmp_path, ["widgets/hub"], depth=1, link_reasons=reasons)
    assert out["card_ids"] == ["widgets/hub", "widgets/schema", "widgets/legacy"]
    assert reasons == {
        "widgets/schema": {"from_id": "widgets/hub", "kind": "stored_in"},
        "widgets/legacy": {"from_id": "widgets/hub", "kind": "related"},
    }
    assert "<!-- linked from widgets/hub via stored_in -->\n" in out["bundle"]
    assert "<!-- linked from widgets/hub via related -->" not in out["bundle"]


def test_resolve_query_ranking_camelcase_priority_and_corpus_agnostic_tiers(tmp_path):
    _write_card(
        tmp_path,
        "acme/hub",
        {
            "title": "Order Hub",
            "description": "hub",
            "links": [
                {"to": "acme/db/modules/orders/OrderService", "kind": "exposed_by"},
                {"to": "acme/db/schemas/orders/OrderLineItem", "kind": "stored_in"},
                {
                    "to": "acme/db/howto/orders/ship-order--validate-carrier",
                    "kind": "exposed_by",
                    "source": "ValidateCarrierCode runs before label dispatch.",
                },
                {"to": "acme/db/howto/orders/ship-order", "kind": "exposed_by"},
                {"to": "acme/contra-note", "kind": "contradicts"},
            ],
        },
        "Hub body.\n",
    )
    _write_card(tmp_path, "acme/db/modules/orders/OrderService", {"title": "OrderService", "description": "large api"}, "mod\n")
    _write_card(tmp_path, "acme/db/schemas/orders/OrderLineItem", {"title": "OrderLineItem", "description": "line schema"}, "sch\n")
    _write_card(
        tmp_path,
        "acme/db/howto/orders/ship-order--validate-carrier",
        {"title": "Validate Carrier", "description": "step"},
        "step\n",
    )
    _write_card(tmp_path, "acme/db/howto/orders/ship-order", {"title": "Ship Order", "description": "parent howto"}, "howto\n")
    _write_card(tmp_path, "acme/contra-note", {"title": "Caveat", "description": "caveat"}, "caveat\n")

    # Query matching camelCase token inside link `source` promotes the child how-to card first.
    by_source = resolve(tmp_path, ["acme/hub"], depth=1, max_cards=2, query="carrier code dispatch")
    assert by_source["card_ids"] == ["acme/hub", "acme/db/howto/orders/ship-order--validate-carrier"]

    # Query matching camelCase schema name promotes OrderLineItem first.
    by_camel = resolve(tmp_path, ["acme/hub"], depth=1, max_cards=2, query="line item")
    assert by_camel["card_ids"] == ["acme/hub", "acme/db/schemas/orders/OrderLineItem"]

    # When overlap ties (no overlap), link-kind priority orders contradicts -> stored_in -> exposed_by,
    # and within exposed_by, generic path-segment tier prefers parent howto -> child howto -> module.
    by_tie = resolve(tmp_path, ["acme/hub"], depth=1, max_cards=6, query="zzzzunrelated")
    assert by_tie["card_ids"] == [
        "acme/hub",
        "acme/contra-note",
        "acme/db/schemas/orders/OrderLineItem",
        "acme/db/howto/orders/ship-order",
        "acme/db/howto/orders/ship-order--validate-carrier",
        "acme/db/modules/orders/OrderService",
    ]


def test_target_tier_rank_is_corpus_agnostic():
    assert _target_tier_rank("any-product/db/howto/area/slug") == 0
    assert _target_tier_rank("nested/api/db/howto/area/slug--step") == 1
    assert _target_tier_rank("other-product/db/schemas/core/Entity") == 1
    assert _target_tier_rank("other-product/regular-concept") == 2
    assert _target_tier_rank("other-product/db/modules/core/HugeApi") == 3


def test_max_chars_excludes_link_source_provenance_quotes(tmp_path):
    long_quote = "Verbatim source citation sentence. " * 200  # ~7,000 chars
    hub_path = _write_card(
        tmp_path,
        "widgets/hub",
        {
            "title": "Hub",
            "description": "hub",
            "links": [
                {"to": "widgets/neighbour", "kind": "stored_in", "source": long_quote},
            ],
        },
        "Compact hub body.\n",
    )
    nbr_path = _write_card(
        tmp_path,
        "widgets/neighbour",
        {"title": "Neighbour", "description": "neighbour"},
        "Compact neighbour body.\n",
    )

    budget = len(hub_path.read_text()) - len(long_quote) + len(nbr_path.read_text())
    out = resolve(tmp_path, ["widgets/hub"], depth=1, max_cards=4, max_chars=budget)
    assert out["card_ids"] == ["widgets/hub", "widgets/neighbour"]
    assert out["dropped"] == []


def test_max_chars_discounts_exactly_the_source_quotes_of_hand_written_frontmatter(tmp_path):
    quote = "Stored there."
    hub = (
        "---\n"
        "# a comment that counts\n"
        "title: Hub\n"
        "tags: [a, b, c, d, e, f, g, h]\n"
        f'links: [{{to: widgets/neighbour, kind: stored_in, source: "{quote}"}}]\n'
        "---\n\n"
        "Hub body.\n"
    )
    (tmp_path / "widgets").mkdir()
    (tmp_path / "widgets" / "hub.md").write_text(hub)
    nbr = _write_card(tmp_path, "widgets/neighbour", {"title": "Neighbour"}).read_text()
    limit = len(hub) - len(quote) + len(nbr)

    fits = resolve(tmp_path, ["widgets/hub"], depth=1, max_chars=limit)
    assert fits["card_ids"] == ["widgets/hub", "widgets/neighbour"]
    short = resolve(tmp_path, ["widgets/hub"], depth=1, max_chars=limit - 1)
    assert short["dropped"] == ["widgets/neighbour"]


def test_typed_links_still_enforce_cross_regime_and_cross_client_guards(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _write_card(
        concepts,
        "widgets/hub",
        {
            "title": "Hub",
            "description": "hub",
            "regime": "ops",
            "links": [
                {"to": "widgets/other-regime", "kind": "needs"},
                {"to": "clients/alpha/memory/secret", "kind": "configured_by"},
                {"to": "widgets/same-regime", "kind": "stored_in"},
            ],
        },
    )
    _write_card(concepts, "widgets/other-regime", {"title": "Other", "regime": "traditional"})
    _write_card(concepts, "widgets/same-regime", {"title": "Same", "regime": "ops"})
    _write_card(clients, "alpha/memory/secret", {"title": "Alpha Mem", "type": "memory"})

    out_unscoped = resolve(concepts, ["widgets/hub"], depth=1, clients_dir=clients, client=None)
    assert out_unscoped["card_ids"] == ["widgets/hub", "widgets/same-regime"]

    out_alpha = resolve(concepts, ["widgets/hub"], depth=1, clients_dir=clients, client="alpha")
    assert set(out_alpha["card_ids"]) == {
        "widgets/hub",
        "widgets/same-regime",
        "clients/alpha/memory/secret",
    }


def test_agent_tools_and_rest_pass_query_to_resolve(tmp_path):
    _write_card(
        tmp_path,
        "widgets/hub",
        {
            "title": "Hub",
            "description": "hub",
            "links": [
                {"to": "widgets/alpha-target", "kind": "needs", "source": "Alpha quota rules."},
                {"to": "widgets/beta-target", "kind": "needs", "source": "Beta retry backoff."},
            ],
        },
        "Hub body.\n",
    )
    _write_card(tmp_path, "widgets/alpha-target", {"title": "Alpha Target", "description": "alpha"}, "Alpha.\n")
    _write_card(tmp_path, "widgets/beta-target", {"title": "Beta Target", "description": "beta"}, "Beta.\n")

    # tools.resolve_cards with query + include_reasons
    res = tools.resolve_cards(
        tmp_path,
        ["widgets/hub"],
        depth=1,
        max_cards=2,
        include_reasons=True,
        query="retry backoff",
    )
    assert res["card_ids"] == ["widgets/hub", "widgets/beta-target"]
    assert res["links"] == {"widgets/beta-target": {"from_id": "widgets/hub", "kind": "needs"}}

    # agent.answer_question forwards query=question into resolve
    class _Sel:
        def complete(self, system, user):
            return '{"card_ids": ["widgets/hub"]}'

    class _Ans:
        def complete(self, system, user):
            return "answered"

    ans = agent.answer_question(
        tmp_path,
        "How does retry backoff work?",
        select_llm=_Sel(),
        answer_llm=_Ans(),
        depth=1,
        max_cards=2,
    )
    assert ans["bundle_ids"] == ["widgets/hub", "widgets/beta-target"]

    # REST /resolve accepts optional query and still rejects unknown fields like client
    s = Settings(concepts_dir=str(tmp_path), max_cards=2)
    app = FastAPI()
    app.include_router(build_rest_router(s))
    client = TestClient(app)
    r = client.post("/resolve", json={"ids": ["widgets/hub"], "depth": 1, "query": "retry backoff"})
    assert r.status_code == 200
    assert r.json()["card_ids"] == ["widgets/hub", "widgets/beta-target"]
    assert client.post("/resolve", json={"ids": ["widgets/hub"], "client": "alpha"}).status_code == 422
