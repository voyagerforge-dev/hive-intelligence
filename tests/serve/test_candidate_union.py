"""The deterministic candidate-union foundation: load_index caching + tags/facets recall +
build_union arms. This is the recall floor that is active by default (no Jev), and it is what
makes the right card *reachable* before any semantic judgment."""
from __future__ import annotations

import os
import time

import yaml

from hive.serve import tools
from hive.serve.candidates import _facets_overlap, build_union, in_search_scope
from hive.serve.resolver import _INDEX_CACHE, load_index


def _write(d, path, title, description, *, tags=None, facets=None, related=None,
           product=None, shareable=None, ctype=None, regime=None):
    fm: dict = {"title": title, "description": description}
    if ctype:
        fm["type"] = ctype
    if product:
        fm["product"] = product
    if regime is not None:
        fm["regime"] = regime
    if tags is not None:
        fm["tags"] = tags
    if facets is not None:
        fm["facets"] = facets
    if related is not None:
        fm["related"] = related
    if shareable is not None:
        fm["shareable"] = shareable
    p = d / f"{path}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nbody\n")
    return p


# --- load_index: new fields carried, and the cache -------------------------------------

def test_load_index_carries_tags_facets_related_shareable(tmp_path):
    _write(tmp_path, "widgets/throttle", "Throttle", "how throttling works",
           tags=["governor", "limiter"], facets={"topic": "rate-control"},
           related=["widgets/other"], shareable=True, product="widgets")
    row = next(c for c in load_index(tmp_path) if c["id"] == "widgets/throttle")
    assert row["tags"] == ["governor", "limiter"]
    assert row["facets"] == {"topic": "rate-control"}
    assert row["related"] == ["widgets/other"]
    assert row["shareable"] is True


def test_load_index_defaults_are_inert_when_fields_absent(tmp_path):
    _write(tmp_path, "a", "A", "desc")
    row = load_index(tmp_path)[0]
    assert row["tags"] == [] and row["facets"] == {} and row["related"] == []
    assert row["shareable"] is False


def test_load_index_caches_and_invalidates(tmp_path):
    _INDEX_CACHE.clear()
    _write(tmp_path, "a", "A", "first description")
    first = load_index(tmp_path)
    assert first[0]["description"] == "first description"
    assert (str(tmp_path), "None") in _INDEX_CACHE          # populated

    # Edit the file so both mtime and size change: the stat-only fingerprint must catch it.
    _write(tmp_path, "a", "A", "a completely different and longer description than before")
    assert load_index(tmp_path)[0]["description"].startswith("a completely different")

    # Adding a card changes the file count in the fingerprint.
    _write(tmp_path, "b", "B", "second card")
    assert len(load_index(tmp_path)) == 2


def test_load_index_reparses_after_same_size_edit_of_an_older_card(tmp_path):
    """Regression for the stale-index defect: a same-size, in-place edit of a card that is NOT
    the tree's newest must still invalidate the cache. The earlier (count, max-mtime, total-size)
    fingerprint missed exactly this - none of the three moved - and served the prior parse. The
    per-file digest catches it because that card's own mtime is part of the fingerprint."""
    _INDEX_CACHE.clear()
    old = _write(tmp_path, "old", "Old", "AAAA")
    time.sleep(0.05)
    new = _write(tmp_path, "new", "New", "BBBB")
    before = {c["id"]: c["description"] for c in load_index(tmp_path)}
    assert before["old"] == "AAAA"                     # first parse cached

    # Same byte size, different content, and pushed to an OLDER mtime than `new` - the exact case
    # the count/max-mtime/total-size fingerprint could not see.
    edited = old.read_text().replace("AAAA", "XXXX")
    assert len(edited) == len(old.read_text())         # truly same size
    old.write_text(edited)
    nt = new.stat().st_mtime_ns
    os.utime(old, ns=(nt - 2_000_000_000, nt - 2_000_000_000))

    after = {c["id"]: c["description"] for c in load_index(tmp_path)}
    assert after["old"] == "XXXX"                      # fresh content, not the cached "AAAA"


def test_load_index_rows_are_defensive_copies(tmp_path):
    _INDEX_CACHE.clear()
    _write(tmp_path, "a", "A", "desc")
    load_index(tmp_path)[0]["title"] = "MUTATED"     # caller reshapes its own row
    assert load_index(tmp_path)[0]["title"] == "A"    # cache is untouched


# --- recall: a paraphrase reaches its card via tags / facets, with no query-time model ---

def test_find_concepts_matches_via_tag(tmp_path):
    # The query word "governor" is only in the tags, never the title/description.
    _write(tmp_path, "widgets/throttle", "Throttle Policy", "how the throttle policy works",
           tags=["governor", "regulator"], product="widgets")
    _write(tmp_path, "widgets/other", "Label Printing", "carton label formats", product="widgets")
    hits = tools.find_concepts(tmp_path, "governor policy")
    assert hits and hits[0]["id"] == "widgets/throttle"


def test_find_concepts_matches_via_facet_synonym(tmp_path):
    _write(tmp_path, "widgets/throttle", "Throttle Policy", "how the throttle policy works",
           facets={"synonyms": ["governor", "limiter"], "topic": "rate-control"},
           product="widgets")
    _write(tmp_path, "widgets/other", "Label Printing", "carton label formats", product="widgets")
    hits = tools.find_concepts(tmp_path, "limiter configuration")
    assert hits and hits[0]["id"] == "widgets/throttle"


# --- build_union: the arms -------------------------------------------------------------

def test_build_union_keyword_related_and_facet_bucket(tmp_path):
    _write(tmp_path, "widgets/throttle", "Throttle", "throttle policy",
           facets={"topic": "rate-control"}, related=["widgets/linked"], product="widgets")
    _write(tmp_path, "widgets/linked", "Linked", "a linked neighbour", product="widgets")
    _write(tmp_path, "widgets/bucket", "Governor", "unrelated wording",
           facets={"topic": "rate-control"}, product="widgets")
    index = load_index(tmp_path)

    # keyword arm finds throttle; related arm pulls linked; facet-bucket arm pulls bucket.
    union = build_union(index, "throttle", product="widgets",
                        query_facets={"topic": "rate-control"})
    ids = {c["id"] for c in union}
    assert "widgets/throttle" in ids       # keyword
    assert "widgets/linked" in ids         # related-graph neighbour of the keyword hit
    assert "widgets/bucket" in ids         # facet-bucket (same taxonomy bucket, no shared word)

    # Without query facets, the facet-bucket arm is skipped.
    union_no_facets = build_union(index, "throttle", product="widgets")
    assert "widgets/bucket" not in {c["id"] for c in union_no_facets}


def test_build_union_related_arm_skips_cross_regime_neighbours(tmp_path):
    """The related-graph arm honours resolve's cross-regime auto-expansion guard: a related id in
    a different regime is not pulled into the union, so Jev can never promote a neighbour the
    bundle assembler would then refuse to auto-follow. Only an explicit resolve crosses regimes."""
    _write(tmp_path, "widgets/a", "A", "throttle policy", regime="cloud",
           related=["widgets/same", "widgets/other"], product="widgets")
    _write(tmp_path, "widgets/same", "Same", "neighbour wording", regime="cloud", product="widgets")
    _write(tmp_path, "widgets/other", "Other", "neighbour wording", regime="onprem",
           product="widgets")
    index = load_index(tmp_path)
    ids = {c["id"] for c in build_union(index, "throttle", product="widgets")}
    assert "widgets/a" in ids            # keyword hit
    assert "widgets/same" in ids         # same-regime neighbour is pulled
    assert "widgets/other" not in ids    # cross-regime neighbour is skipped, as in resolve


def test_build_union_related_arm_pulls_neighbour_when_a_regime_is_absent(tmp_path):
    """The guard applies only when BOTH sides declare a regime; absent on either side is allowed,
    matching resolve (a falsy parent or child regime never triggers the skip)."""
    _write(tmp_path, "widgets/a", "A", "throttle policy", related=["widgets/n"], product="widgets")
    _write(tmp_path, "widgets/n", "N", "neighbour", regime="onprem", product="widgets")
    index = load_index(tmp_path)
    assert "widgets/n" in {c["id"] for c in build_union(index, "throttle", product="widgets")}


def test_build_union_respects_scope_and_cap(tmp_path):
    for i in range(10):
        _write(tmp_path, f"widgets/c{i}", f"Card {i}", "shared throttle wording", product="widgets")
    _write(tmp_path, "gadgets/x", "Gadget", "throttle wording", product="gadgets")
    index = load_index(tmp_path)
    union = build_union(index, "throttle wording", product="widgets", max_candidates=3)
    assert len(union) == 3                                  # cap honoured
    assert all(c["product"] == "widgets" for c in union)   # product scope honoured


def test_facets_overlap_is_a_plain_set_intersection():
    assert _facets_overlap({"topic": "rate-control"}, {"topic": "rate-control"})
    assert _facets_overlap({"topic": ["rate-control", "x"]}, {"topic": "rate-control"})
    assert not _facets_overlap({"topic": "allocation"}, {"topic": "rate-control"})
    assert not _facets_overlap({}, {"topic": "rate-control"})


def test_in_search_scope_excludes_other_clients_and_corrections(tmp_path):
    assert in_search_scope({"type": "concept"})
    assert not in_search_scope({"type": "correction"})
    assert not in_search_scope({"type": "issue", "client": "alpha"})
    assert in_search_scope({"type": "issue", "client": "alpha"}, client="alpha")
    assert not in_search_scope({"type": "issue", "client": "alpha"}, client="acme")
    assert in_search_scope({"type": "memory", "client": "alpha"}, client="alpha")
    assert not in_search_scope({"type": "memory", "client": "alpha"}, client="acme")
