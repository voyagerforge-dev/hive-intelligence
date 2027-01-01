"""Unit tests for the shared deterministic exact-identifier extractor and inverted index."""
from __future__ import annotations

import pytest

from hive.gen.exact_index import (
    ExactIdentifierIndex,
    extract_exact_identifiers,
    extract_table_row_identifiers,
    normalize_identifier,
)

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


def test_anchors_and_tracked_changes_are_not_identifiers():
    doc = (
        "## 1 Setup {#setup-anchor-id}\n\n"
        "Active key {++service.buffered.scan.depth++} replaces {--service.old.scan.depth--}.\n"
    )
    found = extract_exact_identifiers(doc)
    assert "service.buffered.scan.depth" in found
    for excluded in ("setup-anchor-id", "service.old.scan.depth"):
        assert excluded not in found


def test_table_row_identifiers_are_not_truncated_at_200_chars():
    padding = "description prose " * 20  # > 350 chars
    rows = [
        {
            "id": "widget/doc/spec@v1#t1.r1",
            "fields": {
                "Parameter": "service.buffered.scan.depth",
                "Details": f"{padding} raises ERR::1010 via SVC_EXPORT_PRINT and /api/v1/params/save.",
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

def _indexed(**docs: str) -> ExactIdentifierIndex:
    idx = ExactIdentifierIndex()
    for doc_id, text in docs.items():
        idx.add(doc_id, extract_exact_identifiers(text))
    return idx


def test_strict_dotted_key_boundaries_and_zero_negative_control_false_positives():
    idx = _indexed(
        **{
            "doc-a": "Configure pkg.loopPublish and svc.param for batching.",
            "doc-b": "Set service.buffered.scan.depth. Call /api/v1/params/save.",
            "doc-c": "Handle ERR::1010 and SVC_EXPORT_PRINT in OrderDocumentPreProcessor.",
        }
    )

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
        for token in extract_exact_identifiers(f"How does {neg} work?"):
            assert idx.lookup(token) == frozenset(), f"unexpected query match for {neg!r}"


def test_exact_identifier_index_counts_and_idf():
    idx = _indexed(**{
        "card-1": "Calls /api/v1/params/save and handles ERR::1010.",
        "card-2": "Also mentions ERR::1010 and CLEAROBSORTLOCATION.",
    })
    idx.add("card-3", [])

    assert idx.doc_count == 3
    assert idx.doc_freq("ERR::1010") == 2
    assert idx.doc_freq("CLEAROBSORTLOCATION") == 1
    assert idx.idf("CLEAROBSORTLOCATION") > idx.idf("ERR::1010")
    assert idx.lookup("ERR::1010") == frozenset({"card-1", "card-2"})
    assert idx.lookup("clearobsortlocation") == frozenset({"card-2"})


@pytest.mark.parametrize("raw, expected", [
    ("  ERR::1010. ", "err::1010"),
    ("SVC_EXPORT_PRINT,", "svc_export_print"),
    ("Service.Buffered.Scan.Depth", "service.buffered.scan.depth"),
])
def test_normalize_identifier(raw, expected):
    assert normalize_identifier(raw) == expected


def test_rest_path_rejects_unbalanced_braces_and_keeps_balanced_templates():
    text = (
        "Broken fragments /config/screen/{component name}, /config/screen/item}, "
        "and /config/screen/}bad{ are ignored.\n"
        "Valid routes /api/v1/orders/{orderId} and /api/v1/orders/save stay indexed.\n"
    )
    found = extract_exact_identifiers(text)
    assert "/api/v1/orders/{orderid}" in found
    assert "/api/v1/orders/save" in found
    for broken in (
        "/config/screen/{component",
        "/config/screen/item}",
        "/config/screen/}bad{",
    ):
        assert broken not in found
