from hive.gen.scripts import memory_lint as mod

lint = mod.lint


def _concept(d, cid):
    p = d / f"{cid}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\ntitle: {cid}\ntype: concept\n---\n\nbody\n")


def _mem(d, client, slug, **fm):
    p = d / client / "memory" / f"{slug}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = "\n".join(f"{k}: {v}" for k, v in fm.items())
    p.write_text(f"---\ntype: memory\nclient: {client}\n{lines}\n---\n\n## Memory\n\nx\n")
    return f"clients/{client}/memory/{slug}"


def test_lint_clean(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _concept(concepts, "widgets/alloc")
    _mem(clients, "alpha", "m1", product="widgets", status="approved", related="[widgets/alloc]", tags="[a]")
    errors, candidates = lint(clients, concepts)
    assert errors == [] and candidates == []


def test_lint_accepts_open_and_closed_optional_date_ranges(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _mem(clients, "kite-club", "older", product="widgets", status="retired",
         since="2026-10-09", until="'2026-11-03'")
    _mem(clients, "kite-club", "newer", product="widgets", status="approved",
         since="'2026-11-03'", until='""')
    assert lint(clients, concepts) == ([], [])
    _mem(clients, "kite-club", "bad-date", product="widgets", status="draft", since="'2026-02-30'")
    errors, _ = lint(clients, concepts)
    assert errors == ["clients/kite-club/memory/bad-date: since must be empty or a valid YYYY-MM-DD date"]


def test_lint_reports_an_unquoted_invalid_date_and_continues(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _mem(clients, "kite-club", "bad-date", product="widgets", status="draft", since="2026-02-30")
    _mem(clients, "kite-club", "bad-until", product="widgets", status="draft", until="2026-13-01")
    _mem(clients, "kite-club", "good", product="widgets", status="draft", since="2026-10-09")
    errors, _ = lint(clients, concepts)
    assert sorted(errors) == [
        "clients/kite-club/memory/bad-date: since must be empty or a valid YYYY-MM-DD date",
        "clients/kite-club/memory/bad-until: until must be empty or a valid YYYY-MM-DD date"]


def test_lint_names_a_memory_it_cannot_read_and_goes_on(tmp_path):
    """One broken header stopped the lint with a traceback, so no other memory was checked."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    broken = _mem(clients, "kite-club", "broken", title="Winch: the big one")
    newer = _mem(clients, "kite-club", "newer", product="widgets", status="approved",
                 supersedes=f"[{broken}]", related="[widgets/nope]")
    errors, _ = lint(clients, concepts)
    assert sorted(errors) == [
        f"{broken}: its header cannot be read: mapping values are not allowed here (line 4)",
        f"{newer}: dangling link target 'widgets/nope'",
        f"{newer}: the header of superseded card '{broken}' cannot be read"]


def test_lint_dangling_related_and_bad_product(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "ALLOWED_PRODUCTS", {"widgets"})
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    concepts.mkdir()
    _mem(clients, "alpha", "m1", product="evil", status="approved",
         related="[widgets/missing]")
    errors, _ = lint(clients, concepts)
    assert any("product" in e for e in errors)
    assert any("widgets/missing" in e for e in errors)


def test_lint_skips_the_product_check_when_the_profile_declares_none(tmp_path, monkeypatch):
    """Empty means "not configured". Rejecting every product would make the linter
    unusable against any corpus whose vocabulary is not baked into the product."""
    monkeypatch.setattr(mod, "ALLOWED_PRODUCTS", set())
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    concepts.mkdir()
    _mem(clients, "alpha", "m1", product="anything", status="approved", related="[]")
    errors, _ = lint(clients, concepts)
    assert not any("product" in e for e in errors)


def test_lint_conflict_candidate_same_client_shared_related(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _concept(concepts, "widgets/alloc")
    a = _mem(clients, "alpha", "m1", product="widgets", status="approved", related="[widgets/alloc]")
    b = _mem(clients, "alpha", "m2", product="widgets", status="approved", related="[widgets/alloc]")
    _mem(clients, "acme", "m3", product="widgets", status="approved", related="[widgets/alloc]")  # other client
    _, candidates = lint(clients, concepts)
    assert {frozenset(c) for c in candidates} == {frozenset((a, b))}   # same client only


def test_lint_follows_typed_links_for_dangling_targets_and_candidates(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _concept(concepts, "widgets/alloc")
    shared = "[{to: widgets/alloc, kind: needs}]"
    a = _mem(clients, "alpha", "m1", product="widgets", status="approved", links=shared)
    b = _mem(clients, "alpha", "m2", product="widgets", status="approved",
             related="[widgets/alloc]")
    broken = _mem(clients, "alpha", "m3", product="widgets", status="draft",
                  links="[{to: widgets/missing, kind: needs}]")

    errors, candidates = lint(clients, concepts)

    assert errors == [f"{broken}: dangling link target 'widgets/missing'"]
    assert [sorted(pair) for pair in candidates] == [[a, b]]


def test_lint_rejects_typed_links_outside_the_closed_vocabulary(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _concept(concepts, "widgets/alloc")
    card = _mem(clients, "alpha", "m1", product="widgets", status="approved",
                links="[{to: widgets/alloc, kind: triggers}, {kind: needs}]")

    errors, _ = lint(clients, concepts)

    assert len(errors) == 2
    assert errors[0].startswith(f"{card}: links[0] has invalid kind 'triggers'")
    assert errors[1] == f"{card}: links[1] must have a non-empty string 'to'"
