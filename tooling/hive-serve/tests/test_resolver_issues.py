from datetime import date
from pathlib import Path

import pytest

from hiveserve.resolver import load_index

_HIVE_APP_DIR = Path(__file__).resolve().parents[3] / "tooling" / "hive-app"


def test_issue_cards_are_indexed_client_scoped(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    (concepts / "a.md").write_text("---\ntype: concept\ntitle: A\n---\n")

    issues = tmp_path / "clients" / "alpha" / "issues"
    issues.mkdir(parents=True)
    (issues / "14872-wave.md").write_text(
        "---\ntype: issue\ntitle: Wave stalls\nclient: alpha\nstatus: distilled\n---\n")

    memory = tmp_path / "clients" / "alpha" / "memory"
    memory.mkdir(parents=True)
    (memory / "m.md").write_text("---\ntype: memory\ntitle: M\n---\n")

    idx = load_index(concepts, tmp_path / "clients")
    by_id = {c["id"]: c for c in idx}

    issue = by_id["clients/alpha/issues/14872-wave"]
    assert issue["type"] == "issue"
    assert issue["client"] == "alpha"
    assert issue["title"] == "Wave stalls"
    assert issue["status"] == "distilled"
    assert by_id["clients/alpha/memory/m"]["type"] == "memory"


def test_other_client_subdirs_are_still_ignored(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    scratch = tmp_path / "clients" / "alpha" / "scratch"
    scratch.mkdir(parents=True)
    (scratch / "note.md").write_text("---\ntype: concept\ntitle: N\n---\n")

    idx = load_index(concepts, tmp_path / "clients")
    assert all("scratch" not in c["id"] for c in idx)


def _corpus(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    (concepts / "a.md").write_text("---\ntype: concept\ntitle: A\n---\n")
    issues = tmp_path / "clients" / "alpha" / "issues"
    issues.mkdir(parents=True)
    (issues / "14872-wave.md").write_text(
        "---\ntype: issue\ntitle: Wave stalls\nclient: alpha\n---\n")
    other = tmp_path / "clients" / "beta" / "issues"
    other.mkdir(parents=True)
    (other / "999-x.md").write_text("---\ntype: issue\ntitle: X\nclient: beta\n---\n")
    return concepts, tmp_path / "clients"


def test_issues_never_dilute_a_general_concept_listing(tmp_path):
    from hiveserve.tools import list_concepts
    concepts, clients = _corpus(tmp_path)
    ids = {c["id"] for c in list_concepts(concepts, clients, client=None)}
    assert ids == {"a"}


def test_issues_surface_only_for_their_own_client(tmp_path):
    from hiveserve.tools import list_concepts
    concepts, clients = _corpus(tmp_path)
    ids = {c["id"] for c in list_concepts(concepts, clients, client="alpha")}
    assert "clients/alpha/issues/14872-wave" in ids
    assert "clients/beta/issues/999-x" not in ids


def test_singular_issue_subdir_is_not_indexed(tmp_path):
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    singular = tmp_path / "clients" / "alpha" / "issue"
    singular.mkdir(parents=True)
    (singular / "note-legacy.md").write_text(
        "---\ntype: issue\ntitle: Legacy singular folder\nclient: alpha\nstatus: approved\n---\n"
    )
    idx = load_index(concepts, tmp_path / "clients")
    assert idx == []


@pytest.mark.skipif(not _HIVE_APP_DIR.is_dir(), reason="sibling tooling/hive-app checkout not present")
def test_hive_app_published_issue_and_memory_cards_are_indexed(tmp_path, monkeypatch):
    from hiveserve.tools import find_concepts, list_concepts

    monkeypatch.syspath_prepend(str(_HIVE_APP_DIR))
    from hiveapp.publication import corpus_id, corpus_path
    from hiveapp.review_checks import render_card

    concepts = tmp_path / "concepts"
    concepts.mkdir()
    (concepts / "guide.md").write_text("---\ntype: concept\ntitle: Guide\n---\nShared guide.\n")

    issue_row = {
        "id": "1" * 32,
        "project_slug": "cobalt-kites",
        "proposed_type": "issue",
        "published_id": None,
        "title": "Ribbon bonding workaround",
        "summary": "Tie ribbons in loops when bonding fails until the replacement kit arrives.",
        "topics": ["equipment", "bonding"],
        "related": [],
        "replaces": None,
        "since": date(2025, 1, 1),
        "until": None,
        "submitted_by": "fictional-person",
        "body": (
            "---\n"
            "type: issue\n"
            "title: Ribbon bonding workaround\n"
            "description: Tie ribbons in loops when bonding fails until the replacement kit arrives.\n"
            "client: cobalt-kites\n"
            "tags: [equipment, bonding]\n"
            "since: 2025-01-01\n"
            "status: draft\n"
            "---\n\n"
            "Ribbon bonding failed. Tie loops until the replacement kit arrives.\n"
        ),
    }
    memory_row = {
        **issue_row,
        "id": "2" * 32,
        "proposed_type": "memory",
        "title": "Spare wind ribbons drawer",
        "summary": "Keep spare wind ribbons in the blue drawer before practice.",
        "topics": ["equipment"],
        "body": (
            "---\n"
            "type: memory\n"
            "title: Spare wind ribbons drawer\n"
            "description: Keep spare wind ribbons in the blue drawer before practice.\n"
            "client: cobalt-kites\n"
            "tags: [equipment]\n"
            "since: 2025-01-01\n"
            "status: draft\n"
            "---\n\n"
            "Spare wind ribbons live in the blue drawer before practice.\n"
        ),
    }

    written_ids = {}
    for row in (issue_row, memory_row):
        card_id = corpus_id(row)
        rel_path = corpus_path(card_id)
        dest = tmp_path / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(render_card(row, status="approved"), encoding="utf-8")
        written_ids[row["proposed_type"]] = card_id

    clients_dir = tmp_path / "clients"
    by_id = {c["id"]: c for c in load_index(concepts, clients_dir)}

    issue_id = written_ids["issue"]
    memory_id = written_ids["memory"]
    assert issue_id == f"clients/cobalt-kites/issues/note-{'1' * 32}"
    assert memory_id == f"clients/cobalt-kites/memory/note-{'2' * 32}"
    assert by_id[issue_id]["type"] == "issue"
    assert by_id[issue_id]["client"] == "cobalt-kites"
    assert by_id[issue_id]["status"] == "approved"
    assert by_id[memory_id]["type"] == "memory"
    assert by_id[memory_id]["client"] == "cobalt-kites"
    assert by_id[memory_id]["status"] == "approved"

    scoped_listed = {c["id"] for c in list_concepts(concepts, clients_dir, client="cobalt-kites")}
    assert {issue_id, memory_id} <= scoped_listed
    assert issue_id not in {c["id"] for c in list_concepts(concepts, clients_dir, client=None)}
    assert issue_id not in {c["id"] for c in list_concepts(concepts, clients_dir, client="other-client")}

    hits = find_concepts(concepts, "ribbon bonding workaround", clients_dir=clients_dir, client="cobalt-kites")
    assert isinstance(hits, list)
    assert any(h["id"] == issue_id for h in hits)
    unscoped_hits = find_concepts(concepts, "ribbon bonding workaround", clients_dir=clients_dir, client=None)
    assert isinstance(unscoped_hits, list)
    assert all(h["id"] != issue_id for h in unscoped_hits)
