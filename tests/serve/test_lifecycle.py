"""A replaced or retired shared card is not served as current, and a direct read names its successor.

Intent: a shared concept follows the rule project notes already follow in search, every retrieval
tool follows it too, and asking for such a card by id says which card to read instead.
"""
import json
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hive.serve.app import build_rest_router
from hive.serve.config import Settings
from hive.serve.index_build import build
from hive.serve.mcp_app import build_mcp

NOTE = "clients/ash/memory"


def write(root, cards):
    """`cards` maps a card id to its header lines; every card has the same words to search for."""
    (root / "concepts").mkdir(exist_ok=True)
    (root / "clients").mkdir(exist_ok=True)
    for card_id, header in cards.items():
        path = root / f"{card_id}.md" if card_id.startswith("clients/") else root / "concepts" / f"{card_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: Launch a kite\ndescription: kite launch steps\n{header}\n---\n\nTurn the reel.\n")


def settings(root, index=""):
    return Settings(_env_file=None, tool_profile="retrieval", typesafe_api_key="", index_path=str(index),
                    concepts_dir=str(root / "concepts"), clients_dir=str(root / "clients"))


def call(served, tool, **arguments):
    reply = anyio.run(lambda: build_mcp(served, None).call_tool(tool, arguments))
    if reply.structured_content is None:
        return json.loads(reply.content[0].text)
    return reply.structured_content["result"]


def next_day():
    return (datetime.now(UTC).date() + timedelta(days=1)).isoformat()


def ids(rows):
    return {row["id"] for row in rows}


@pytest.mark.parametrize("indexed", [False, True])
def test_no_tool_offers_an_ended_card_as_current(tmp_path, indexed):
    write(tmp_path, {
        "kite/launch": f"status: approved\nrelated: [kite/old, kite/gone, kite/reel, {NOTE}/old]",
        "kite/reel": "related: []",
        "kite/old": "status: superseded",
        "kite/gone": "status: retired\nuntil: 2026-01-01",
        f"{NOTE}/launch": "status: approved",
        f"{NOTE}/old": "status: superseded\nuntil: 2026-01-01",
    })
    index = tmp_path / "corpus.sqlite" if indexed else ""
    if indexed:
        build(index, concepts_dir=str(tmp_path / "concepts"), clients_dir=str(tmp_path / "clients"))
    served = settings(tmp_path, index)
    current = {"kite/launch", "kite/reel", f"{NOTE}/launch"}

    assert ids(call(served, "find_concepts", query="kite launch", client="ash")) == current
    assert ids(call(served, "list_concepts", client="ash")) == current
    bundle = call(served, "resolve", ids=["kite/launch"], client="ash")
    assert bundle["card_ids"] == ["kite/launch", "kite/reel"]


def test_a_shared_card_stays_current_until_its_end_date(tmp_path):
    tomorrow = next_day()
    write(tmp_path, {"kite/old": f"status: superseded\nuntil: {tomorrow}"})
    served = settings(tmp_path)

    [hit] = call(served, "find_concepts", query="kite")
    assert (hit["id"], hit["status"], hit["until"]) == ("kite/old", "superseded", tomorrow)
    assert call(served, "find_concepts", query="kite", as_of=tomorrow) == []
    assert "no longer current" not in call(served, "get_card", card_id="kite/old")


def test_a_live_shared_card_is_not_hidden_by_its_dates(tmp_path):
    # No check reads these dates on a shared card, so nobody would learn why it went missing.
    write(tmp_path, {"kite/launch": "status: approved\nsince: release 9"})

    assert ids(call(settings(tmp_path), "find_concepts", query="kite")) == {"kite/launch"}


@pytest.mark.parametrize(("card_id", "says"), [
    ("kite/second", "it was replaced. Read instead: `kite/third`."),
    # Its own successor was replaced too, so the reader is sent to the one that holds today.
    ("kite/first", "it was replaced. Read instead: `kite/third`."),
    ("kite/gone", "it was retired. No current shared card says that it replaces this one."),
    ("kite/loop-a", "it was replaced. No current shared card says that it replaces this one."),
    # A project's card replaces it there only, and this reader may not know the project exists.
    ("kite/local", "it was replaced. No current shared card says that it replaces this one."),
    (f"{NOTE}/gone", "it was retired. No current card says that it replaces this one."),
    (f"{NOTE}/old", f"it was replaced. Read instead: `{NOTE}/new`."),
    # Only an approved correction applies, so none of the others is the one to read.
    ("kite/fixes/old", "it was replaced. Read instead: `kite/fixes/new`."),
])
def test_a_direct_read_of_an_ended_card_names_the_current_one(tmp_path, card_id, says):
    tomorrow = next_day()
    write(tmp_path, {
        "kite/first": "status: superseded",
        "kite/second": "status: superseded\nsupersedes: [kite/first]",
        "kite/third": "status: approved\nsupersedes: kite/second",
        "kite/unreviewed": "type: correction\nstatus: draft\nsupersedes: [kite/first, kite/gone]",
        "kite/gone": "status: retired",
        "kite/loop-a": "status: superseded\nsupersedes: [kite/loop-b]",
        "kite/loop-b": "status: superseded\nsupersedes: [kite/loop-a]",
        "kite/local": "status: superseded",
        "kite/fixes/old": f"type: correction\ncorrects: kite/third\nstatus: superseded\nuntil: {tomorrow}",
        "kite/fixes/no-status": "type: correction\ncorrects: kite/third\nsupersedes: [kite/fixes/old]",
        "kite/fixes/declined": "type: correction\ncorrects: kite/third\nstatus: declined\nsupersedes: [kite/fixes/old]",
        "kite/fixes/later": (f"type: correction\ncorrects: kite/third\nstatus: superseded\nuntil: {tomorrow}\n"
                             "supersedes: [kite/fixes/old]"),
        "kite/fixes/new": "type: correction\ncorrects: kite/third\nstatus: approved\nsupersedes: [kite/fixes/old]",
        f"{NOTE}/gone": "status: retired",
        f"{NOTE}/old": "status: superseded",
        f"{NOTE}/new": f"status: approved\nsupersedes: [{NOTE}/old, kite/local]",
        "clients/oak/memory/new": f"status: approved\nsupersedes: [{NOTE}/old]",
    })
    served = settings(tmp_path)
    ending = f"Turn the reel.\n\nThis card is no longer current: {says}\n"

    assert call(served, "get_card", card_id=card_id).endswith(ending)
    bundle = call(served, "resolve", ids=[card_id], client="ash")
    assert bundle["card_ids"] == [card_id]
    assert bundle["bundle"].endswith(ending)
    if not card_id.startswith("clients/"):
        rest = FastAPI()
        rest.include_router(build_rest_router(served))
        assert TestClient(rest).get(f"/card/{card_id}").json()["markdown"].endswith(ending)
