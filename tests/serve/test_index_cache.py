"""Index-cache regression for the serving path.

The fingerprinted load_index cache is what stops find_concepts and resolve from
YAML-parsing every card on every call. 0.7.0 paid heavy CPU per question on a
large corpus; main keeps the parse behind a per-file stat fingerprint. These tests
lock freshness (edit, delete, tenant tree switch), concurrent readers, defensive
copies, and a cold-vs-warm user-path timing gap on a disposable fixture. Timing
assertions print aggregates only - no card text, no corpus identifiers.
"""

from __future__ import annotations

import os
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import yaml

from hive.serve import tools
from hive.serve.resolver import (
    _INDEX_CACHE,
    _load_index_uncached,
    _tree_fingerprint,
    load_index,
)


def _write(d, path, title, description, **extra):
    fm = {"title": title, "description": description, **extra}
    p = d / f"{path}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nbody\n")
    return p


def _write_client_memory(clients, client, slug, title, description, **extra):
    return _write(
        clients / client / "memory",
        slug,
        title,
        description,
        type="memory",
        **extra,
    )


def _corpus(tmp_path, n_concepts=80, n_clients=2, mem_per_client=3):
    """Disposable multi-card tree large enough for cold parse to dominate warm hits."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    for i in range(n_concepts):
        product = f"prod{i % 4}"
        _write(
            concepts,
            f"{product}/card-{i:04d}",
            f"Title for card {i}",
            f"description keywords topic-{i % 17} widget calibration replen wave {i}",
            product=product,
            type="concept",
            tags=[f"tag-{i % 11}", "shared-synonym"],
        )
    for c in range(n_clients):
        name = f"tenant{c}"
        for m in range(mem_per_client):
            _write_client_memory(
                clients,
                name,
                f"note-{m}",
                f"{name} note {m}",
                f"private memory for {name} item {m}",
                product="prod0",
                status="approved",
            )
    return concepts, clients


# --- freshness -----------------------------------------------------------------------


def test_load_index_invalidates_on_deletion(tmp_path):
    _INDEX_CACHE.clear()
    concepts, _ = _corpus(tmp_path, n_concepts=5, n_clients=0)
    assert len(load_index(concepts)) == 5
    target = next(concepts.rglob("card-0000.md"))
    target.unlink()
    ids = {c["id"] for c in load_index(concepts)}
    assert len(ids) == 4
    assert not any(i.endswith("card-0000") for i in ids)


def test_db_tier_is_outside_cache_freshness(tmp_path):
    """concepts/<product>/db/** is the on-demand db-object tier; load_index never parses
    it, so adding, editing or deleting db objects must neither invalidate a warm index
    nor grow the stat digest a cache-hit turn pays for."""
    _INDEX_CACHE.clear()
    concepts, _ = _corpus(tmp_path, n_concepts=6, n_clients=0)
    fp1 = _tree_fingerprint(concepts, None)
    rows1 = {c["id"]: c["description"] for c in load_index(concepts)}

    for i in range(60):
        _write(
            concepts,
            f"prod{i % 4}/db/obj-{i:04d}",
            f"DB object {i}",
            f"db object body {i}",
            product=f"prod{i % 4}",
        )
    assert _tree_fingerprint(concepts, None) == fp1
    assert {c["id"]: c["description"] for c in load_index(concepts)} == rows1

    db_file = next(concepts.rglob("db/obj-0000.md"))
    db_file.write_text(db_file.read_text() + "\nanother body line\n")
    assert _tree_fingerprint(concepts, None) == fp1

    db_file.unlink()
    assert _tree_fingerprint(concepts, None) == fp1
    assert {c["id"]: c["description"] for c in load_index(concepts)} == rows1


def _median_ms(fn, repeats: int) -> float:
    samples = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples)


def test_fingerprint_prunes_concepts_db_tier_keeps_client_db(tmp_path, monkeypatch):
    """Prune ``concepts/<product>/db/**`` at walk time: a large db tier must not grow the
    per-cache-hit fingerprint. Client trees walk in full - ``clients/<client>/memory/db`` is
    still reachable through ``load_index`` - so that tier keeps changing the digest.
    Deterministic scan and digest invariants replace a wall-clock ratio, which CI jitter
    would flake. Aggregate ms reported only."""
    concepts, clients = _corpus(tmp_path, n_concepts=80, n_clients=1, mem_per_client=1)
    baseline_ms = _median_ms(lambda: _tree_fingerprint(concepts, clients), repeats=20)
    fp_without_db_tiers = _tree_fingerprint(concepts, clients)

    _write(
        clients / "tenant0" / "memory" / "db",
        "shared-obj",
        "Client DB object",
        "client-memory db object body",
        product="prod0",
    )
    assert _tree_fingerprint(concepts, clients) != fp_without_db_tiers
    fp_client_db = _tree_fingerprint(concepts, clients)

    db_count = 2000
    for i in range(db_count):
        _write(
            concepts,
            f"prod{i % 4}/db/obj-{i:05d}",
            f"DB object {i}",
            f"db object body {i}",
            product=f"prod{i % 4}",
        )
    assert _tree_fingerprint(concepts, clients) == fp_client_db
    with_db_ms = _median_ms(lambda: _tree_fingerprint(concepts, clients), repeats=20)
    print(
        "fingerprint_db_prune_ms "
        f"baseline={baseline_ms:.2f} with_db={with_db_ms:.2f} db_objects={db_count}"
    )

    scanned: list[str] = []
    real_scandir = os.scandir

    def recording_scandir(path="."):
        scanned.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", recording_scandir)
    _tree_fingerprint(concepts, clients)

    concepts_root = os.fspath(concepts)
    entered_concepts_db = [
        p for p in scanned if p.startswith(concepts_root) and os.path.basename(p) == "db"
    ]
    assert not entered_concepts_db, f"walk descended into concepts db dirs: {entered_concepts_db}"
    assert os.fspath(clients / "tenant0" / "memory" / "db") in scanned, (
        "client memory/db stays in the walk because load_index can still serve it"
    )


def test_load_index_invalidates_on_rename(tmp_path):
    _INDEX_CACHE.clear()
    concepts, _ = _corpus(tmp_path, n_concepts=3, n_clients=0)
    before = {c["id"] for c in load_index(concepts)}
    old = next(concepts.rglob("card-0001.md"))
    new = old.with_name("card-renamed.md")
    old.rename(new)
    after = {c["id"] for c in load_index(concepts)}
    assert before != after
    assert any("card-renamed" in i for i in after)
    assert not any(i.endswith("card-0001") for i in after)


def test_load_index_separate_keys_for_different_client_trees(tmp_path):
    """Tenant tree switches must not share one cache entry across clients_dir paths."""
    _INDEX_CACHE.clear()
    concepts = tmp_path / "concepts"
    tree_a = tmp_path / "clients-a"
    tree_b = tmp_path / "clients-b"
    _write(concepts, "shared/a", "Shared", "shared concept", type="concept", product="p")
    _write_client_memory(tree_a, "alpha", "m", "Alpha", "alpha only", product="p")
    _write_client_memory(tree_b, "beta", "m", "Beta", "beta only", product="p")

    idx_a = {c["id"]: c for c in load_index(concepts, tree_a)}
    idx_b = {c["id"]: c for c in load_index(concepts, tree_b)}
    assert "clients/alpha/memory/m" in idx_a
    assert "clients/beta/memory/m" not in idx_a
    assert "clients/beta/memory/m" in idx_b
    assert "clients/alpha/memory/m" not in idx_b
    # Two live entries, one per clients_dir key.
    assert (str(concepts), str(tree_a)) in _INDEX_CACHE
    assert (str(concepts), str(tree_b)) in _INDEX_CACHE


def test_find_concepts_client_scope_switch_does_not_leak_memory(tmp_path):
    """Caller-selected client filters the shared index; it is not identity authorization,
    but a scope switch must still hide the other tenant's memory hits."""
    _INDEX_CACHE.clear()
    concepts, clients = _corpus(tmp_path, n_concepts=8, n_clients=2, mem_per_client=2)
    # Warm the shared index once.
    load_index(concepts, clients)

    alpha_hits = tools.find_concepts(
        concepts, "private memory tenant0", clients_dir=clients, client="tenant0", limit=20
    )
    beta_hits = tools.find_concepts(
        concepts, "private memory tenant1", clients_dir=clients, client="tenant1", limit=20
    )
    alpha_ids = {h["id"] for h in alpha_hits}
    beta_ids = {h["id"] for h in beta_hits}
    assert any(i.startswith("clients/tenant0/") for i in alpha_ids)
    assert not any(i.startswith("clients/tenant1/") for i in alpha_ids)
    assert any(i.startswith("clients/tenant1/") for i in beta_ids)
    assert not any(i.startswith("clients/tenant0/") for i in beta_ids)


def test_resolve_corrections_see_fresh_index_after_edit(tmp_path):
    """resolve attaches corrections via load_index; a new approved correction must appear
    on the next call without restarting the process."""
    _INDEX_CACHE.clear()
    concepts = tmp_path / "concepts"
    _write(
        concepts,
        "widgets/seed",
        "Seed",
        "seed card about widgets",
        type="concept",
        product="widgets",
        related=[],
    )
    first = tools.resolve_cards(concepts, ["widgets/seed"], depth=1)
    assert first["corrections"] == []

    _write(
        concepts,
        "widgets/fix-seed",
        "Fix Seed",
        "correction body",
        type="correction",
        status="approved",
        corrects="widgets/seed",
        product="widgets",
    )
    second = tools.resolve_cards(concepts, ["widgets/seed"], depth=1)
    # resolve returns the attached correction ids; they come from load_index.
    assert "widgets/fix-seed" in second["corrections"]
    assert "widgets/fix-seed" in second["card_ids"]


# --- concurrency ---------------------------------------------------------------------


def test_load_index_concurrent_readers_agree(tmp_path):
    _INDEX_CACHE.clear()
    concepts, clients = _corpus(tmp_path, n_concepts=40, n_clients=1)
    expected = {c["id"] for c in _load_index_uncached(concepts, clients)}

    def one(_):
        return {c["id"] for c in load_index(concepts, clients)}

    with ThreadPoolExecutor(max_workers=16) as pool:
        got = list(pool.map(one, range(64)))
    assert all(g == expected for g in got)


def test_load_index_concurrent_invalidation_converges(tmp_path):
    """Under concurrent read+edit, every returned index must match a real tree snapshot
    (no torn rows); after the dust settles the cache matches the final tree."""
    _INDEX_CACHE.clear()
    concepts, _ = _corpus(tmp_path, n_concepts=20, n_clients=0)
    stop = threading.Event()
    errors: list[str] = []

    def readers():
        while not stop.is_set():
            rows = load_index(concepts)
            ids = [c["id"] for c in rows]
            if len(ids) != len(set(ids)):
                errors.append("duplicate ids")
            if not ids:
                errors.append("empty index")

    def writer():
        for i in range(30):
            p = concepts / "prod0" / f"card-{i:04d}.md"
            if p.exists():
                text = p.read_text().replace("description keywords", f"description edited-{i}")
                p.write_text(text)
            time.sleep(0.002)

    threads = [threading.Thread(target=readers) for _ in range(8)]
    for t in threads:
        t.start()
    writer()
    stop.set()
    for t in threads:
        t.join(timeout=5)
    assert not errors

    final = {c["id"]: c["description"] for c in load_index(concepts)}
    disk = {c["id"]: c["description"] for c in _load_index_uncached(concepts)}
    assert final == disk
    # At least one writer edit must be visible; otherwise the warm path never re-parsed.
    assert any(d.startswith("description edited-") for d in final.values())


# --- cold vs warm user path ----------------------------------------------------------


def test_find_concepts_and_resolve_cold_vs_warm(tmp_path):
    """User-facing door: first call pays the parse; warm find_concepts and resolve stay
    far below cold, with a substantial db-object tier present (the part of a real corpus
    load_index never reads and a warm turn must not grow with). Compares against the
    uncached builder as a stand-in for the 0.7.0 per-call reparse. Prints aggregate ms
    only."""
    _INDEX_CACHE.clear()
    concepts, clients = _corpus(tmp_path, n_concepts=120, n_clients=2, mem_per_client=2)
    db_count = 400
    for i in range(db_count):
        _write(
            concepts,
            f"prod{i % 4}/db/obj-{i:05d}",
            f"DB object {i}",
            f"db object body {i}",
            product=f"prod{i % 4}",
        )
    query = "widget calibration replen wave topic-3"

    # Cold find_concepts (empty cache).
    _INDEX_CACHE.clear()
    t0 = time.perf_counter()
    hits = tools.find_concepts(concepts, query, clients_dir=clients, limit=10)
    cold_find_ms = (time.perf_counter() - t0) * 1000.0
    assert hits  # fixture is searchable
    seed_ids = [h["id"] for h in hits[:3]]

    warm_find_ms = _median_ms(
        lambda: tools.find_concepts(concepts, query, clients_dir=clients, limit=10),
        repeats=15,
    )
    warm_resolve_ms = _median_ms(
        lambda: tools.resolve_cards(concepts, seed_ids, depth=1, clients_dir=clients),
        repeats=15,
    )

    # Uncached stand-in for deployed 0.7.0 index build cost on the same fixture.
    uncached_ms = _median_ms(
        lambda: _load_index_uncached(concepts, clients),
        repeats=5,
    )
    # Fingerprint alone must stay cheap relative to a full reparse.
    fp_ms = _median_ms(
        lambda: _tree_fingerprint(concepts, clients),
        repeats=15,
    )

    # Aggregate-only report for operators reading the test log.
    print(
        "index_cache_latency_ms "
        f"cold_find={cold_find_ms:.1f} "
        f"warm_find={warm_find_ms:.1f} "
        f"warm_resolve={warm_resolve_ms:.1f} "
        f"uncached_build={uncached_ms:.1f} "
        f"fingerprint={fp_ms:.1f} "
        f"cards={len(_load_index_uncached(concepts, clients))} "
        f"db_objects={db_count}"
    )

    # Warm search must beat cold on this fixture; allow noise but require a real gap.
    assert warm_find_ms < cold_find_ms, (
        f"warm find_concepts ({warm_find_ms:.1f}ms) should be below cold ({cold_find_ms:.1f}ms)"
    )
    # Warm path stays well under a full uncached rebuild (the 0.7.0 tax every call paid).
    assert warm_find_ms < uncached_ms * 0.75, (
        f"warm find ({warm_find_ms:.1f}ms) should undercut uncached build ({uncached_ms:.1f}ms)"
    )
    assert warm_resolve_ms < uncached_ms * 0.75, (
        f"warm resolve ({warm_resolve_ms:.1f}ms) should undercut uncached build ({uncached_ms:.1f}ms)"
    )
    # Fingerprint check is the warm-path tax; it must not approach a full parse.
    assert fp_ms < uncached_ms * 0.5, (
        f"fingerprint ({fp_ms:.1f}ms) should be cheaper than uncached build ({uncached_ms:.1f}ms)"
    )


def test_load_index_warm_returns_defensive_copies_under_load(tmp_path):
    _INDEX_CACHE.clear()
    concepts, _ = _corpus(tmp_path, n_concepts=10, n_clients=0)
    load_index(concepts)

    def mutate(_):
        rows = load_index(concepts)
        rows[0]["title"] = "MUTATED"
        rows[0]["tags"] = ["x"]
        return rows[0]["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(mutate, range(32)))
    assert load_index(concepts)[0]["title"].startswith("Title for card")


def test_fingerprint_changes_when_clients_dir_gains_a_card(tmp_path):
    """A new client-memory card must invalidate a warm cache without process restart."""
    _INDEX_CACHE.clear()
    concepts, clients = _corpus(tmp_path, n_concepts=3, n_clients=1, mem_per_client=1)
    before = {c["id"]: c["title"] for c in load_index(concepts, clients)}
    fp1 = _tree_fingerprint(concepts, clients)
    assert "clients/tenant0/memory/extra" not in before

    time.sleep(0.01)  # before write so the new file's mtime can differ on coarse FS
    _write_client_memory(clients, "tenant0", "extra", "Extra", "new memory", product="prod0")
    fp2 = _tree_fingerprint(concepts, clients)
    assert fp1 != fp2
    after = {c["id"]: c["title"] for c in load_index(concepts, clients)}
    assert after["clients/tenant0/memory/extra"] == "Extra"
    assert len(after) == len(before) + 1
    assert after == {c["id"]: c["title"] for c in _load_index_uncached(concepts, clients)}
