"""The citation lint: every record id that a card cites resolves, and a changed source is flagged."""
from __future__ import annotations

import pytest
import yaml

from hivegen.scripts import citation_lint
from tests.recordbuild import document

DESIGN = "acme/doc/widget-design"
ROW = f"{DESIGN}@v1.2#t1.r1"
SHARED = "widgets/doc/handbook@v1#start"


def design(corpus, version, topic):
    document(corpus / "clients" / "acme", DESIGN, version, [
        (1, "4", "List of widgets", "list-of-widgets",
         [("table", ["Component", "Topic"], [["sprocket", topic], ["gear", "WID_GEAR"]])])])


def card(corpus, path, sources, kind="memory"):
    file = corpus / f"{path}.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    front = yaml.safe_dump({"type": kind, "title": "A card", "sources": sources})
    file.write_text(f"---\n{front}---\nBody.\n", encoding="utf-8")


def cites(*refs):
    return [{"kind": "record", "ref": ref} for ref in refs]


@pytest.fixture
def corpus(tmp_path):
    design(tmp_path, "v1.2", "WID_SPROCKET")
    document(tmp_path / "records" / "widgets", "widgets/doc/handbook", "v1",
             [(1, "", "Start", "start", ["Shared words."])])
    card(tmp_path, "concepts/widgets/sprockets", ["docs/widgets.md", SHARED], kind="concept")
    card(tmp_path, "clients/acme/memory/sprockets",
         [*cites(ROW, SHARED), {"kind": "client-document", "ref": "Widget design, sections 2 and 3",
                                "version": "V1.2"}])
    return tmp_path


def run(corpus, capsys, *extra):
    code = citation_lint.main([str(corpus / "concepts"), "--clients", str(corpus / "clients"),
                               "--records", str(corpus / "records"), *extra])
    return code, capsys.readouterr().out


def test_cards_whose_citations_resolve_pass(corpus, capsys):
    code, out = run(corpus, capsys)
    assert code == 0, out
    assert "2 cards, 3 record citations in 2 cards: 0 errors, 0 source changed" in out


@pytest.mark.parametrize("ref, said", [
    ("acme/doc/made-up@v1#t1.r1", "there is no record acme/doc/made-up"),
    (f"{DESIGN}@v1.2#t9.r9", "has no element #t9.r9"),
    (f"{DESIGN}@v3.0#t1.r1", "has no version v3.0"),
    (f"{DESIGN}#t1.r1", "names no version"),
    (DESIGN, "names no version"),
    (f"{ROW} (sprocket row)", "its id alone"),
])
def test_a_citation_that_does_not_resolve_fails_the_lint(corpus, capsys, ref, said):
    card(corpus, "clients/acme/memory/bad", cites(ref))
    code, out = run(corpus, capsys)
    assert code == 1
    [error] = [line for line in out.splitlines() if line.startswith("ERROR")]
    assert "clients/acme/memory/bad" in error and said in error and ref.split()[0] in error


def test_a_made_up_id_as_a_plain_string_source_fails_too(corpus, capsys):
    card(corpus, "concepts/widgets/bad", ["widgets/doc/made-up@v1"], kind="concept")
    code, out = run(corpus, capsys)
    assert code == 1 and "there is no record" in out


@pytest.mark.parametrize("path", ["concepts/widgets/leak", "clients/beta/memory/leak"])
def test_a_client_record_resolves_only_from_cards_of_that_client(corpus, capsys, path):
    card(corpus, path, cites(ROW))
    code, out = run(corpus, capsys)
    assert code == 1 and f"ERROR {path}: {ROW}: there is no record" in out


def test_a_changed_cited_row_is_flagged_and_does_not_fail(corpus, capsys):
    design(corpus, "v1.3", "WID_SPROCKET_V2")
    code, out = run(corpus, capsys)
    assert code == 0, out
    assert (f"SOURCE CHANGED clients/acme/memory/sprockets: {ROW}: "
            "the cited row changed or is gone in v1.3") in out
    assert "0 errors, 1 source changed" in out


def test_a_newer_version_that_leaves_the_row_alone_flags_nothing(corpus, capsys):
    design(corpus, "v1.3", "WID_SPROCKET")
    assert "0 source changed" in run(corpus, capsys)[1]


def test_a_record_that_cannot_be_read_fails_the_lint(corpus, capsys):
    record = corpus / "clients/acme/documents/widget-design/v1.2/rows.jsonl"
    record.write_text("not json\n")
    code, out = run(corpus, capsys)
    assert code == 1 and "cannot be read as a record" in out


def test_front_matter_that_cannot_be_read_fails_the_lint(corpus, capsys):
    (corpus / "concepts/widgets/broken.md").write_text("---\nsources: [\n---\nBody.\n")
    code, out = run(corpus, capsys)
    assert code == 1 and "ERROR concepts/widgets/broken: front matter" in out


def test_the_text_of_a_record_is_not_a_card(corpus, capsys):
    """A client folder holds records beside its cards."""
    assert "2 cards," in run(corpus, capsys)[1]
    assert (corpus / "clients/acme/documents/widget-design/v1.2/text.md").is_file()


def test_a_run_over_no_cards_does_not_pass(tmp_path, capsys):
    (tmp_path / "concepts").mkdir()
    assert citation_lint.main([str(tmp_path / "concepts")]) == 1
    assert "no card" in capsys.readouterr().out


@pytest.mark.parametrize("arguments, setting", [
    ([""], "concepts_dir"), (["concepts", "--clients", ""], "--clients"),
    (["concepts", "--records", "nowhere"], "--records"),
    (["concepts", "--records", "records/widgets"], "--records"),
])
def test_a_directory_that_is_not_there_is_refused_naming_the_setting(
        corpus, monkeypatch, arguments, setting):
    monkeypatch.chdir(corpus)
    with pytest.raises(SystemExit, match=setting):
        citation_lint.main(arguments)
