"""Unit tests for the shared deterministic exact-identifier extractor and inverted index."""
from __future__ import annotations

import pytest

from hivegen.exact_index import (
    ExactIdentifierIndex,
    extract_exact_identifiers,
    extract_table_row_identifiers,
    normalize_identifier,
    normalize_spaced_identifiers,
)

# ---------------------------------------------------------------------------
# Spaced-identifier normalization
# ---------------------------------------------------------------------------

def test_normalize_spaced_identifiers_repairs_pdf_artifacts_and_preserves_prose():
    assert normalize_spaced_identifiers("SVC _ EXPORT _ PRINT") == "SVC_EXPORT_PRINT"
    assert normalize_spaced_identifiers("BIN _OR _ CARTON") == "BIN_OR_CARTON"
    assert normalize_spaced_identifiers("ERR :: 1010 and pkg :: sub :: Item") == (
        "ERR::1010 and pkg::sub::Item"
    )
    # Markdown emphasis, horizontal rules, and ordinary prose must stay intact.
    assert normalize_spaced_identifiers("Use _italic text_ and __bold__.") == (
        "Use _italic text_ and __bold__."
    )
    assert normalize_spaced_identifiers("The _ is a wildcard.") == "The _ is a wildcard."
    assert normalize_spaced_identifiers("Note :: this matters.") == "Note :: this matters."
    assert normalize_spaced_identifiers("___") == "___"


# ---------------------------------------------------------------------------
# Domain-agnostic technical identifier extraction
# ---------------------------------------------------------------------------

def test_extracts_all_supported_technical_identifier_classes():
    text = (
        "Error codes ERR::1010 and SYS:50300 happen at /api/v1/params/save.\n"
        "Configure service.buffered.scan.depth and pkg.loopPublish with SVC_EXPORT_PRINT.\n"
        "Legacy queue CLEAROBSORTLOCATION invokes svc_export_print_v2 and "
        "OrderDocumentPreProcessor.\n"
        "Flags allowDuplicateScan and onError run hook ext:order:doc:OrderDocumentPreProcessor "
        "and A:B:C:Tail.\n"
        "URL endpoint https://api.example.invalid/api/v2/items/check returns status.\n"
    )
    found = extract_exact_identifiers(text)
    expected = {
        "err::1010",
        "sys:50300",
        "/api/v1/params/save",
        "/api/v2/items/check",
        "service.buffered.scan.depth",
        "pkg.looppublish",
        "svc_export_print",
        "clearobsortlocation",
        "svc_export_print_v2",
        "orderdocumentpreprocessor",
        "allowduplicatescan",
        "onerror",
        "ext:order:doc:orderdocumentpreprocessor",
        "a:b:c:tail",
        "tail",
    }
    assert expected <= found
    # Hostname from URL must not be extracted as a dotted config key.
    assert "api.example.invalid" not in found


def test_colon_hook_extracts_full_path_and_trailing_segment():
    found = extract_exact_identifiers("Hook A:B:C:Tail and svc:pipe:stage:OrderDocumentPreProcessor.")
    assert "a:b:c:tail" in found
    assert "tail" in found
    assert "svc:pipe:stage:orderdocumentpreprocessor" in found
    assert "orderdocumentpreprocessor" in found


def test_spaced_pdf_identifiers_are_extracted_cleanly():
    found = extract_exact_identifiers(
        "Use queue SVC _ EXPORT _ PRINT when code ERR :: 1010 is raised."
    )
    assert "svc_export_print" in found
    assert "err::1010" in found


def test_uppercase_heading_stopwords_and_file_extensions_are_excluded():
    text = (
        "CONFIGURATION PARAMETERS OVERVIEW TROUBLESHOOTING\n"
        "See guide.md, payload.json, spec.yaml, archive.tar.gz, example.com, and v1.2.3.\n"
        "Keep CLEAROBSORTLOCATION.\n"
    )
    found = extract_exact_identifiers(text)
    assert "clearobsortlocation" in found
    for noisy in (
        "configuration",
        "parameters",
        "overview",
        "troubleshooting",
        "guide.md",
        "payload.json",
        "spec.yaml",
        "archive.tar.gz",
        "example.com",
        "v1.2.3",
    ):
        assert noisy not in found


def test_frontmatter_tracked_changes_and_figure_ocr_stripping():
    doc = (
        "---\n"
        "id: widget/doc/spec\n"
        "converter:\n"
        "  endpoint: /v1/read/file\n"
        "  model: SyntheticReaderModel\n"
        "---\n\n"
        "## 1 Setup {#setup-anchor-id}\n\n"
        "Active key {++service.buffered.scan.depth++} replaces {--service.old.scan.depth--}.\n"
        "[[figure fig01]]\n"
        "Text in the picture: OCR_ONLY_TOKEN /ocr/only/path\n"
    )
    found = extract_exact_identifiers(doc, strip_front_matter=True, skip_figure_ocr=True)
    assert "service.buffered.scan.depth" in found
    for excluded in (
        "/v1/read/file",
        "syntheticreadermodel",
        "setup-anchor-id",
        "service.old.scan.depth",
        "ocr_only_token",
        "/ocr/only/path",
    ):
        assert excluded not in found


def test_table_row_identifiers_are_not_truncated_at_200_chars():
    padding = "description prose " * 20  # > 350 chars
    rows = [
        {
            "id": "widget/doc/spec@v1#t1.r1",
            "fields": {
                "Parameter": "service.buffered.scan.depth",
                "Details": f"{padding} raises ERR::1010 via SVC _ EXPORT _ PRINT and /api/v1/params/save.",
            },
        }
    ]
    found = extract_table_row_identifiers(rows)
    assert {
        "service.buffered.scan.depth",
        "err::1010",
        "svc_export_print",
        "/api/v1/params/save",
    } <= found


# ---------------------------------------------------------------------------
# Strict dotted-key boundary & 0% negative-control false positives
# ---------------------------------------------------------------------------

def test_strict_dotted_key_boundaries_and_zero_negative_control_false_positives():
    idx = ExactIdentifierIndex()
    idx.add_text("doc-a", "Configure pkg.loopPublish and svc.param for batching.")
    idx.add_text("doc-b", "Set service.buffered.scan.depth. Call /api/v1/params/save.")
    idx.add_text("doc-c", "Handle ERR::1010 and SVC_EXPORT_PRINT in OrderDocumentPreProcessor.")

    # Positive exact matches succeed (including sentence-ending period on dotted key).
    assert idx.lookup("pkg.loopPublish") == frozenset({"doc-a"})
    assert idx.lookup("svc.param") == frozenset({"doc-a"})
    assert idx.lookup("service.buffered.scan.depth") == frozenset({"doc-b"})
    assert idx.lookup("/api/v1/params/save") == frozenset({"doc-b"})
    assert idx.lookup("ERR::1010") == frozenset({"doc-c"})

    # Negative controls MUST yield 0% false positives.
    negatives = [
        "pkg.loop",
        "svc.param.nonexistent",
        "service.buffered.scan",
        "service.buffered.scan.nonexistentParam",
        "/api/v1/params",
        "/api/v1/params/save/extra",
        "ERR::99999",
        "SVC_EXPORT_MISSING",
        "NONEXISTENT_QUEUE_999",
        "org.example.MissingClass",
    ]
    for neg in negatives:
        assert idx.lookup(neg) == frozenset(), f"unexpected lookup match for {neg!r}"
        assert idx.query(f"How does {neg} work?") == {}, f"unexpected query match for {neg!r}"


def test_exact_identifier_index_metadata_and_query_mapping():
    idx = ExactIdentifierIndex()
    idx.add_text("card-1", "Calls /api/v1/params/save and handles ERR::1010.")
    idx.add_text("card-2", "Also mentions ERR::1010 and CLEAROBSORTLOCATION.")
    idx.add("card-3", [])

    assert idx.doc_count == 3
    assert idx.doc_freq("ERR::1010") == 2
    assert idx.doc_freq("CLEAROBSORTLOCATION") == 1
    assert idx.idf("CLEAROBSORTLOCATION") > idx.idf("ERR::1010")
    assert idx.identifiers_for("card-2") == frozenset({"err::1010", "clearobsortlocation"})

    hits = idx.query("Why does CLEAROBSORTLOCATION raise ERR::1010?")
    assert hits == {
        "card-1": frozenset({"err::1010"}),
        "card-2": frozenset({"err::1010", "clearobsortlocation"}),
    }


@pytest.mark.parametrize("raw, expected", [
    ("  ERR :: 1010. ", "err::1010"),
    ("SVC _ EXPORT _ PRINT,", "svc_export_print"),
    ("Service.Buffered.Scan.Depth", "service.buffered.scan.depth"),
])
def test_normalize_identifier(raw, expected):
    assert normalize_identifier(raw) == expected
