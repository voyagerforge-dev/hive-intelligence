from hive.gen.scripts import corrections_lint as mod


def _w(p, **fm):
    import yaml
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump(fm) + "---\n\nbody\n")


def test_lint_flags_dangling_and_conflict(tmp_path):
    _w(tmp_path / "widgets" / "c.md", type="concept", title="C")
    _w(tmp_path / "widgets" / "corrections" / "a.md", type="correction", corrects="widgets/c", status="approved", title="A")
    _w(tmp_path / "widgets" / "corrections" / "b.md", type="correction", corrects="widgets/c", status="approved", title="B")
    _w(tmp_path / "widgets" / "corrections" / "d.md", type="correction", corrects="widgets/nope", status="approved", title="D")
    errors, warnings = mod.lint(tmp_path)
    assert any("widgets/nope" in e for e in errors)              # dangling target
    assert any("widgets/c" in w for w in warnings)               # >1 active on widgets/c


def test_lint_bad_supersede_and_status(tmp_path):
    _w(tmp_path / "widgets" / "c.md", type="concept", title="C")
    _w(tmp_path / "widgets" / "corrections" / "new.md", type="correction", corrects="widgets/c",
       status="approved", supersedes=["widgets/corrections/old"], title="New")
    _w(tmp_path / "widgets" / "corrections" / "old.md", type="correction", corrects="widgets/c",
       status="approved", title="Old")   # should be superseded, still approved -> error
    errors, _ = mod.lint(tmp_path)
    assert any("widgets/corrections/old" in e for e in errors)


def test_lint_flags_corrects_pointing_at_correction(tmp_path):
    _w(tmp_path / "widgets" / "c.md", type="concept", title="C")
    _w(tmp_path / "widgets" / "corrections" / "a.md", type="correction", corrects="widgets/c", status="approved", title="A")
    # b.corrects points at correction a.md, not a concept -> dangling
    _w(tmp_path / "widgets" / "corrections" / "b.md", type="correction", corrects="widgets/corrections/a", status="approved", title="B")
    errors, _ = mod.lint(tmp_path)
    assert any("widgets/corrections/b" in e and "widgets/corrections/a" in e for e in errors)


def test_lint_conflict_warning_excludes_superseded(tmp_path):
    _w(tmp_path / "widgets" / "c.md", type="concept", title="C")
    # 'new' supersedes 'old'; old is correctly flipped to superseded.
    _w(tmp_path / "widgets" / "corrections" / "new.md", type="correction", corrects="widgets/c",
       status="approved", supersedes=["widgets/corrections/old"], title="New")
    _w(tmp_path / "widgets" / "corrections" / "old.md", type="correction", corrects="widgets/c",
       status="superseded", title="Old")
    errors, warnings = mod.lint(tmp_path)
    # only ONE live active correction (new) on widgets/c -> no conflict warning, no errors
    assert errors == []
    assert not any("widgets/c" in w for w in warnings)


def test_lint_rejects_typed_links_outside_the_closed_vocabulary(tmp_path):
    _w(tmp_path / "widgets" / "c.md", type="concept", title="C")
    _w(tmp_path / "widgets" / "corrections" / "a.md", type="correction", corrects="widgets/c",
       status="approved", title="A", links=[{"to": "widgets/c", "kind": "triggers"}])
    errors, _ = mod.lint(tmp_path)
    assert len(errors) == 1
    assert errors[0].startswith("widgets/corrections/a: links[0] has invalid kind 'triggers'")


def test_lint_names_a_card_it_cannot_read_and_goes_on(tmp_path, capsys):
    """One broken header stopped the lint with a traceback, so no other card was checked."""
    (tmp_path / "widgets").mkdir()
    (tmp_path / "widgets" / "c.md").write_text("---\ntitle: Widget: the big one\n---\n\nbody\n")
    _w(tmp_path / "widgets" / "corrections" / "a.md", type="correction", corrects="widgets/c",
       status="approved", title="A")
    _w(tmp_path / "widgets" / "corrections" / "d.md", type="correction", corrects="widgets/nope",
       status="approved", title="D")
    assert mod.main([str(tmp_path)]) == 1
    assert set(capsys.readouterr().out.splitlines()) == {
        "ERROR widgets/c: its header cannot be read: mapping values are not allowed here (line 2)",
        "ERROR widgets/corrections/a: the header of corrects target 'widgets/c' cannot be read",
        "ERROR widgets/corrections/d: dangling corrects target 'widgets/nope'",
        "corrections_lint: 3 errors, 0 warnings"}


def test_lint_reads_a_header_as_the_server_does(tmp_path):
    """Three dashes inside a title do not end the header."""
    (tmp_path / "c.md").write_text('---\ntitle: "Inbound --- outbound"\n---\n\nbody\n')
    assert mod.lint(tmp_path) == ([], [])
