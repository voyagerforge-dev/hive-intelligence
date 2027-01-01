"""The citation lint: every record id that a card cites resolves, and a changed source is flagged."""
from __future__ import annotations

import pytest
import yaml

from hive.gen.scripts import citation_lint
from tests.gen.recordbuild import document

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


def _long_body(topic: str) -> str:
    return (
        f"Detailed technical specification for {topic}. "
        "Every configuration threshold, retry policy, queue timeout, and operational caveat "
        "is recorded here so the document body exceeds four hundred UTF-8 bytes comfortably. "
    ) * 4


def _add_doc(root, name: str, body: str) -> str:
    rec = f"widgets/doc/{name}"
    document(root / "records" / "widgets", rec, "v1", [(1, "", f"Title {name}", "intro", [body])])
    return f"{rec}@v1#intro"


def test_concept_card_at_or_below_eight_substantive_docs_emits_no_warning(corpus, capsys):
    refs = [_add_doc(corpus, f"substantive-{i}", _long_body(f"sub-{i}")) for i in range(8)]
    # Add 4 tiny stub docs (< 400 frontmatter-stripped body bytes) that must be ignored.
    stubs = [_add_doc(corpus, f"stub-{i}", "Short TOC stub.") for i in range(4)]
    card(corpus, "concepts/widgets/within-cap", cites(*refs, *stubs), kind="concept")

    code, out = run(corpus, capsys)

    assert code == 0, out
    assert "WARNING " not in out
    assert "0 warnings" in out


def test_concept_card_over_eight_substantive_docs_warns_without_failing(corpus, capsys):
    refs = [_add_doc(corpus, f"substantive-{i}", _long_body(f"sub-{i}")) for i in range(9)]
    stubs = [_add_doc(corpus, f"stub-{i}", "Tiny index stub.") for i in range(2)]
    card(corpus, "concepts/widgets/mega-card", cites(*refs, *stubs), kind="concept")

    code, out = run(corpus, capsys)

    assert code == 0, out
    warnings = [line for line in out.splitlines() if line.startswith("WARNING ")]
    assert len(warnings) == 1
    assert "concepts/widgets/mega-card" in warnings[0]
    assert "9 substantive source documents" in warnings[0]
    assert "ignored 2 stub(s)" in warnings[0]
    assert "0 errors, 0 source changed, 1 warnings" in out


def test_multiple_anchors_in_same_document_count_once_for_fan_in(corpus, capsys):
    rec = "widgets/doc/multi-section"
    sections = [
        (1, str(i + 1), f"Section {i + 1}", f"sec-{i + 1}", [_long_body(f"sec-{i + 1}")])
        for i in range(12)
    ]
    document(corpus / "records" / "widgets", rec, "v1", sections)
    refs = [f"{rec}@v1#sec-{i + 1}" for i in range(12)]
    card(corpus, "concepts/widgets/single-doc", cites(*refs), kind="concept")

    code, out = run(corpus, capsys)

    assert code == 0, out
    assert "WARNING " not in out
    assert "0 warnings" in out


def test_fan_in_warning_ignores_non_concept_cards(corpus, capsys):
    refs = [_add_doc(corpus, f"mem-doc-{i}", _long_body(f"mem-{i}")) for i in range(10)]
    card(corpus, "clients/acme/memory/many-sources", cites(*refs), kind="memory")
    card(corpus, "concepts/widgets/db/schema-card", cites(*refs), kind="dbobject")

    code, out = run(corpus, capsys)

    assert code == 0, out
    assert "WARNING " not in out


def test_fan_in_warning_falls_back_to_doc_citation_count_when_records_absent(tmp_path):
    refs = [f"widgets/doc/unbacked-{i}@v1" for i in range(9)]
    card(tmp_path, "concepts/widgets/no-records", cites(*refs), kind="concept")
    card(tmp_path, "concepts/widgets/within-no-records", cites(*refs[:8]), kind="concept")

    report = citation_lint.lint(tmp_path / "concepts")

    assert len(report.warnings) == 1
    assert "concepts/widgets/no-records" in report.warnings[0]
    assert "9 substantive source documents" in report.warnings[0]
    assert not any("within-no-records" in w for w in report.warnings)
