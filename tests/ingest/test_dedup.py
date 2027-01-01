"""Offline tests for pure-stdlib 64-bit SimHash + exact Jaccard near-duplicate detection."""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from hive.ingest.cli import main
from hive.ingest.dedup import (
    DEFAULT_THRESHOLD,
    DocumentSignature,
    find_near_duplicates,
    hamming_distance,
    jaccard_similarity,
    shingle_tokens,
    signature,
    simhash64,
    tokenize,
)
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from hive.ingest.summary import LIST_LIMIT, coverage
from tests.ingest import builders as b
from tests.ingest import secrets as s


def _make_doc(seed_words: list[str], extra: list[str] | None = None) -> str:
    words = [*seed_words, *(extra or ())]
    return " ".join(words)


def test_simhash_and_jaccard_exact_duplicate_and_determinism():
    text = (
        "The dispatch queue SVC_EXPORT_PRINT validates outbound batch headers and verifies "
        "APP::1010 retry rules using service.param.depth before publishing messages to workers."
    )
    sig_a = signature("space-a/guide.md", text, sha256="a" * 64)
    sig_b = signature("space-b/guide.md", text, sha256="a" * 64)
    assert sig_a is not None and sig_b is not None
    assert sig_a.simhash == sig_b.simhash
    assert hamming_distance(sig_a.simhash, sig_b.simhash) == 0
    assert jaccard_similarity(sig_a.shingles, sig_b.shingles) == 1.0

    # Input order does not change deterministic pair ordering.
    forward = find_near_duplicates([sig_a, sig_b])
    reverse = find_near_duplicates([sig_b, sig_a])
    assert forward == reverse
    assert len(forward) == 1
    assert (forward[0].left, forward[0].right, forward[0].exact, forward[0].hamming) == (
        "space-a/guide.md", "space-b/guide.md", True, 0
    )


def test_near_duplicate_threshold_and_zero_false_positives_on_distinct_docs():
    base_words = [f"clause{i:03d}" for i in range(60)]
    doc_a = _make_doc(base_words)
    # Replace only 2 trailing words -> Jaccard well above 0.85 (~0.93).
    doc_b = _make_doc([*base_words[:-2], "revised_a", "revised_b"])
    # Completely distinct documents.
    doc_c = _make_doc([f"alpha{i:03d}" for i in range(60)])
    doc_d = _make_doc([f"omega{i:03d}" for i in range(60)])

    sigs = [
        sig
        for name, body in (
            ("space-a/doc.md", doc_a),
            ("space-b/doc.md", doc_b),
            ("space-c/other.md", doc_c),
            ("space-d/third.md", doc_d),
        )
        if (sig := signature(name, body)) is not None
    ]

    matches = find_near_duplicates(sigs, threshold=DEFAULT_THRESHOLD)
    assert len(matches) == 1
    pair = matches[0]
    assert (pair.left, pair.right) == ("space-a/doc.md", "space-b/doc.md")
    assert pair.exact is False
    assert 0.85 <= pair.jaccard < 1.0

    # Raising the threshold above the pair's Jaccard filters it out cleanly.
    assert find_near_duplicates(sigs, threshold=0.98) == []


def test_pairwise_scan_on_1000_synthetic_docs():
    rng = random.Random(2026)
    vocab = [f"term{i:04d}" for i in range(2_000)]
    signatures: list[DocumentSignature] = []
    for idx in range(998):
        tokens = rng.choices(vocab, k=80)
        sh = shingle_tokens(tokens)
        signatures.append(DocumentSignature(f"corpus/doc-{idx:04d}.md", simhash64(sh), sh))

    # Plant 1 exact duplicate and 1 near-duplicate (>= 0.90 Jaccard).
    exact_source = signatures[10]
    signatures.append(
        DocumentSignature("archive/doc-0010-copy.md", exact_source.simhash, exact_source.shingles)
    )
    base_tokens = [f"sharedword{i:03d}" for i in range(80)]
    near_a = signature("space-a/runbook.md", " ".join(base_tokens))
    near_b = signature(
        "space-b/runbook.md", " ".join([*base_tokens[:-2], "appendix_one", "appendix_two"])
    )
    assert near_a is not None and near_b is not None
    signatures[0] = near_a
    signatures.append(near_b)
    assert len(signatures) == 1_000

    pairs = find_near_duplicates(signatures, threshold=DEFAULT_THRESHOLD)

    found_pairs = {(p.left, p.right) for p in pairs}
    assert ("archive/doc-0010-copy.md", "corpus/doc-0010.md") in found_pairs
    assert ("space-a/runbook.md", "space-b/runbook.md") in found_pairs
    # Zero false positives among the remaining distinct synthetic documents.
    assert len(pairs) == 2


def test_scan_folder_flags_cross_folder_near_duplicates_without_deleting_files(tmp_path, capsys):
    folder = tmp_path / "ingest"
    base_tokens = [f"procedure{i:02d}" for i in range(50)]
    body_a = "# Export Guide\n\n" + " ".join(base_tokens) + "\n"
    body_b = "# Export Guide\n\n" + " ".join([*base_tokens[:-2], "footer_note", "v2"]) + "\n"
    body_c = "# Unrelated Runbook\n\n" + " ".join(f"storage{i:02d}" for i in range(50)) + "\n"

    b.write(folder / "space-a" / "export-guide.md", body_a)
    b.write(folder / "space-b" / "export-guide.md", body_b)
    b.write(folder / "space-c" / "storage.md", body_c)
    # Credential files are excluded and never included in near-duplicate checks.
    b.write(folder / "space-a" / "creds.json", s.service_account())
    b.write(folder / "space-b" / "creds-copy.json", s.service_account())

    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)

    # Every file stays accounted for in the ledger; nothing is deleted or excluded by dedup.
    assert summary["files"] == 5
    assert summary["states"]["claimed"] == 3
    assert summary["states"]["excluded"] == 2

    nd = summary["near_duplicates"]
    assert nd["threshold"] == DEFAULT_THRESHOLD
    assert nd["checked"] == 3
    assert nd["count"] == 1
    assert nd["not_listed"] == 0
    (pair,) = nd["pairs"]
    assert (pair["left"], pair["right"]) == ("space-a/export-guide.md", "space-b/export-guide.md")
    assert pair["exact"] is False
    assert pair["jaccard"] >= DEFAULT_THRESHOLD

    # Coverage returns the exact same summary as scan_folder.
    assert coverage(store, summary["job"]) == summary

    # The CLI scan reports the same pair under the one threshold of the detector.
    jobs = str(tmp_path / "jobs-cli")
    assert main(["--jobs-dir", jobs, "scan", str(folder)]) == 0
    printed = json.loads(capsys.readouterr().out)["near_duplicates"]
    assert printed["threshold"] == DEFAULT_THRESHOLD
    assert printed["count"] == 1


def test_scan_folder_flags_cross_folder_pdf_near_duplicates(tmp_path):
    fixture = Path(__file__).parent / "fixtures" / "browser-gutter.pdf"
    pdf_bytes = fixture.read_bytes()
    folder = tmp_path / "pdfs"
    b.write(folder / "space-a" / "acme-doc-a.pdf", pdf_bytes)
    b.write(folder / "space-b" / "acme-doc-b.pdf", pdf_bytes)

    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)
    nd = summary["near_duplicates"]
    assert nd["checked"] == 2
    assert nd["count"] == 1
    assert nd["pairs"][0]["left"] == "space-a/acme-doc-a.pdf"
    assert nd["pairs"][0]["right"] == "space-b/acme-doc-b.pdf"
    assert nd["pairs"][0]["exact"] is True
    assert nd["pairs"][0]["jaccard"] == 1.0


@pytest.mark.parametrize("bad", [0.0, -0.5, 1.5])
def test_invalid_near_duplicate_threshold_is_refused(bad):
    with pytest.raises(ValueError, match="threshold"):
        find_near_duplicates([], threshold=bad)


def test_tokenize_handles_empty_and_short_text():
    assert tokenize("") == []
    assert signature("short.md", "only three words") is None


def test_tokenize_keeps_accented_and_non_latin_words_whole():
    assert tokenize("Café Ünïcode") == ["café", "ünïcode"]
    assert tokenize("Резервное копирование данных, 2026") == [
        "резервное", "копирование", "данных", "2026"]
    assert tokenize("日本語 テキスト") == ["日本語", "テキスト"]


def test_scan_flags_identical_non_latin_documents(tmp_path):
    folder = tmp_path / "ingest"
    body = "# Руководство\n\n" + " ".join(f"процедура{i:02d} резервного копирования" for i in range(20))
    b.write(folder / "space-a" / "guide.md", body)
    b.write(folder / "space-b" / "guide.md", body)

    store = JobStore(tmp_path / "jobs")
    nd = scan_folder(folder, store)["near_duplicates"]

    assert nd["checked"] == 2
    assert nd["count"] == 1
    (pair,) = nd["pairs"]
    assert (pair["left"], pair["right"]) == ("space-a/guide.md", "space-b/guide.md")
    assert pair["jaccard"] == 1.0
    assert pair["exact"] is True


def test_byte_identical_documents_with_too_little_text_are_still_exact_duplicates(tmp_path):
    folder = tmp_path / "ingest"
    for space in ("space-a", "space-b", "space-c"):
        b.write(folder / space / "note.md", "Short note.\n")
    b.write(folder / "space-a" / "other.md", "Another short note.\n")

    store = JobStore(tmp_path / "jobs")
    nd = scan_folder(folder, store)["near_duplicates"]

    assert nd["count"] == 3
    assert {(p["left"], p["right"]) for p in nd["pairs"]} == {
        ("space-a/note.md", "space-b/note.md"),
        ("space-a/note.md", "space-c/note.md"),
        ("space-b/note.md", "space-c/note.md"),
    }
    assert all(p["exact"] is True and p["jaccard"] == 1.0 for p in nd["pairs"])


def test_a_document_that_the_reader_cannot_parse_does_not_abort_the_scan(tmp_path, monkeypatch):
    from hive.ingest import dedup

    def refuse(self, data):
        raise AssertionError("malformed marked section")

    monkeypatch.setattr(dedup._HtmlText, "feed", refuse)
    folder = tmp_path / "ingest"
    b.write(folder / "space-a" / "page.html", "<html><body><p>" + "word " * 20 + "</p></body></html>")
    b.write(folder / "space-b" / "guide.md", "# Guide\n\n" + "step " * 20 + "\n")

    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)

    assert summary["files"] == 2
    assert summary["near_duplicates"]["count"] == 0
    assert summary["near_duplicates"]["checked"] == 1


def _shingle_set(prefix: str) -> frozenset[str]:
    return frozenset(f"{prefix}{i:03d} word" for i in range(60))


def test_near_duplicates_are_found_in_a_large_collection_beyond_simhash_banding_reach():
    rng = random.Random(7)
    shingles = _shingle_set("shared")
    # Identical shingles (Jaccard 1.0) whose fingerprints differ by one bit in each of 8 bytes,
    # so no 8-bit band of the two fingerprints is identical.
    base = rng.getrandbits(64)
    flipped = base ^ sum(1 << (8 * byte) for byte in range(8))
    assert hamming_distance(base, flipped) == 8
    signatures = [
        DocumentSignature("space-a/doc.md", base, shingles),
        DocumentSignature("space-b/doc.md", flipped, shingles),
    ]
    for idx in range(2_100):
        filler = _shingle_set(f"filler{idx:04d}x")
        signatures.append(DocumentSignature(f"fill/{idx:04d}.md", rng.getrandbits(64), filler))

    pairs = find_near_duplicates(signatures, threshold=DEFAULT_THRESHOLD)

    assert [(p.left, p.right, p.jaccard) for p in pairs] == [
        ("space-a/doc.md", "space-b/doc.md", 1.0)
    ]


def test_scan_stores_the_count_of_pairs_but_only_a_bounded_list(tmp_path):
    folder = tmp_path / "ingest"
    body = "# Template\n\n" + " ".join(f"step{i:02d}" for i in range(40)) + "\n"
    copies = 8
    for idx in range(copies):
        b.write(folder / f"space-{idx}" / "template.md", body)

    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)

    pairs_total = copies * (copies - 1) // 2
    held = store.load(summary["job"]).record["near_duplicates"]
    assert held["count"] == pairs_total
    assert len(held["pairs"]) == LIST_LIMIT
    nd = summary["near_duplicates"]
    assert nd["count"] == pairs_total
    assert len(nd["pairs"]) == LIST_LIMIT
    assert nd["not_listed"] == pairs_total - LIST_LIMIT


def test_exact_means_identical_bytes_not_identical_token_shingles():
    text = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
    recased = text.upper().replace(" ", ",  ")
    same = signature("a/one.md", text, sha256="1" * 64)
    shouting = signature("b/two.md", recased, sha256="2" * 64)
    assert same is not None and shouting is not None

    (pair,) = find_near_duplicates([same, shouting])

    assert pair.jaccard == 1.0
    assert pair.exact is False
