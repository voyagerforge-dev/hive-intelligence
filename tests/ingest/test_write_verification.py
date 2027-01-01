"""Offline tests for write-time card verification in `write_changes`, CLI `write`, and MCP.

All cards, records, identifiers, and verifiers here are synthetic and run 100% offline with zero
external model calls and zero weight downloads.
"""
from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hive.ingest import queues
from hive.ingest.cli import main
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import LadderError
from hive.ingest.local_ml import ResolvedVerifier
from hive.ingest.placement.changes import pending_changes, write_changes
from hive.ingest.placement.place import place_record
from hive.ingest.reader import NliScore
from hive.ingest.scan import scan_folder
from tests.ingest import builders as b
from tests.ingest import corpusbuild as c
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_server import drive

NEW, DUPLICATE = "new concept", "duplicate, skip"
FILL, EXTEND, CORRECT = "fill a gap", "extend", "correct"


class _FakeVerifier:
    """Deterministic offline NLI verifier."""

    def __init__(self, scorer: Callable[[str, str], NliScore], label: str = "fake:nli") -> None:
        self._scorer = scorer
        self.label = label
        self.calls: list[list[tuple[str, str]]] = []

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        batch = list(pairs)
        self.calls.append(batch)
        return [self._scorer(premise, hypothesis) for premise, hypothesis in batch]


@contextlib.contextmanager
def _fake_reader_verifier_server(scorer: Callable[[str, str], dict[str, float]]):
    """Minimal local HTTP server mimicking `hive-reader` `/capabilities` and `/v1/text/verify`."""
    received: list[list[dict[str, str]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/capabilities":
                self._send_json(
                    200,
                    {
                        "api_version": "1",
                        "features": {"verify": True},
                        "versions": {"verify": "fake-3class-nli"},
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/text/verify":
                pairs = payload["pairs"]
                received.append(pairs)
                scores = [scorer(p["premise"], p["hypothesis"]) for p in pairs]
                self._send_json(200, {"model": "fake-3class-nli", "scores": scores})
                return
            self._send_json(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", received
    finally:
        server.shutdown()
        server.server_close()


def _section_job(
    store: JobStore,
    folder: Path,
    heading: str,
    paragraphs: list[str],
    *,
    namespace: str = "acme",
    name: str = "Dispatch Guide v1.0.pdf",
) -> tuple[str, str]:
    """Create a job with a single document section containing `paragraphs`."""
    folder.mkdir(parents=True, exist_ok=True)
    doc = Doc()
    doc.page(1)
    doc.heading(heading, page=1)
    for para in paragraphs:
        doc.text(para, page=1)
    pdf_bytes = b.titled_pdf(folder / name, name).read_bytes()
    with serving(FakeServe(lambda data: {pdf_bytes: doc.json()}[data], pending_polls=0)) as srv:
        reader = DoclingReader(DoclingServe(srv.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        summary = extract_documents(store, job, reader, namespace=namespace)
    assert summary["failed"]["count"] == 0, summary["failed"]
    doc_cite = summary["documents"]["listed"][0]["document"]
    slug = heading.lower().replace(" ", "-")
    return job, f"{doc_cite}#{slug}"


def _job_snapshot(store: JobStore, job: str) -> dict[str, bytes]:
    job_dir = store.directory / job
    return {
        str(p.relative_to(job_dir)): p.read_bytes()
        for p in sorted(job_dir.rglob("*"))
        if p.is_file()
    }


DISPATCH_GUIDE = "acme/doc/dispatch-guide@v1.0"


def _corpus_citing(root: Path, cite: str) -> Path:
    """The synthetic corpus whose vendor card cites the record `cite`, as a written card does."""
    c.corpus(root)
    c.memory(
        root,
        c.VENDOR_CARD,
        "Vendor master data goes to the queue `VENDORS_IN_Q`. The import calls StoreVendorBatch.",
        title="Vendor interfaces",
        description="How vendor master data reaches the widget system.",
        sources=[cite],
    )
    return root


def _sure_vendor(vendor: str = c.VENDOR_CARD, other: str = NEW, probability: float = 0.99):
    def reply(state: dict[str, Any]) -> tuple[str, float]:
        named = "VENDORS_IN_Q" in json.dumps(state["element"])
        return (vendor if named else other), probability

    return b.FakeJev(reply)


def _waiting_by_element(store: JobStore, job: str) -> dict[str, dict[str, Any]]:
    return {item["element"]: item for item in pending_changes(store, job)["changes"]}


# -- Blocking Exact-ID Existence Gate ------------------------------------------------------------


def test_blocking_exact_id_missing_refuses_write_and_leaves_card_and_job_unchanged(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())

    corpus_before = c.snapshot(root)
    job_before = _job_snapshot(store, job)
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The outbound queue is PHANTOM_VENDORS_Q.",
            "reason": "records outbound queue",
        }],
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["blocking_count"] == 1
    assert result["counts_by_kind"]["exact_id_missing"] == 1
    (finding,) = result["findings"]
    assert finding["severity"] == "block"
    assert finding["kind"] == "exact_id_missing"
    assert finding["identifier"] == "PHANTOM_VENDORS_Q"
    assert finding["card_id"] == c.VENDOR_CARD
    assert finding["decision_id"] == waiting["id"]
    assert pending_changes(store, job)["count"] == 1
    assert c.snapshot(root) == corpus_before
    assert _job_snapshot(store, job) == job_before


def test_correction_naming_the_replaced_identifier_is_queued_not_blocked(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    updated = ["Create Vendor", "VENDORS_IN_Q", "ALL_LoadVendors", "StoreSupplierBatch", "None"]
    job = c.table_record(store, tmp_path / "in", [updated])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    corpus_before = c.snapshot(root)
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": CORRECT,
            "text": "Replace StoreVendorBatch with StoreSupplierBatch.",
            "reason": "the service was renamed",
        }],
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0
    assert result["person_queue"]["kinds"]["card-override"] == 1
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "card-override"
    assert item["files"] == [c.VENDOR_CARD]
    assert c.snapshot(root) == corpus_before


def test_extend_on_a_card_that_cites_no_source_is_not_blocked(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The import calls StoreVendorBatch after PHANTOM_VENDORS_Q.",
            "reason": "repeats identifiers of the card body",
        }],
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0


def test_proposed_frontmatter_cannot_downgrade_a_block_on_an_existing_card(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    job_before = _job_snapshot(store, job)
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": (
                "---\nsources:\n  - https://wiki.invalid/vendors\n---\n"
                "The outbound queue is PHANTOM_VENDORS_Q."
            ),
            "reason": "tries to mark the card hybrid",
        }],
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    (finding,) = result["findings"]
    assert finding["severity"] == "block"
    assert finding["identifier"] == "PHANTOM_VENDORS_Q"
    assert _job_snapshot(store, job) == job_before


def test_blocking_exact_id_missing_on_new_concept_refuses_write(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    job = c.table_record(store, tmp_path / "in", [c.GEAR])
    place_record(store, job, str(root), "acme", [c.row(1)], b.FakeJev(lambda _s: (NEW, 0.99)))

    job_before = _job_snapshot(store, job)
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": FILL,
            "text": "Gears use GEARS_IN_Q and InventedGearService.",
            "reason": "new concept for gears",
        }],
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["blocking_count"] == 1
    assert result["findings"][0]["identifier"] == "InventedGearService"
    assert result["findings"][0]["card_id"] == NEW
    assert _job_snapshot(store, job) == job_before


# -- Blocking 3-class NLI contradiction ----------------------------------------------------------


def test_blocking_three_class_nli_contradiction_refuses_write(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", DISPATCH_GUIDE)
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Vendor Sync",
        ["Inbound payloads arrive on VENDORS_IN_Q and run asynchronously in batch mode."],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))

    corpus_before = c.snapshot(root)
    job_before = _job_snapshot(store, job)
    (waiting,) = pending_changes(store, job)["changes"]

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(
            entailment=0.04, not_entailment=0.96, neutral=0.04, contradiction=0.92
        ),
        label="fake:3class",
    )
    resolved = ResolvedVerifier(verifier=fake, label=fake.label)

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "Inbound payloads on VENDORS_IN_Q run synchronously without batching.",
            "reason": "documents sync behavior",
        }],
        resolved_verifier=resolved,
        verifier_mode="reader",
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["blocking_count"] == 1
    assert result["counts_by_kind"]["nli_contradiction"] == 1
    assert result["verifier"] == "fake:3class"
    contradictions = [f for f in result["findings"] if f["kind"] == "nli_contradiction"]
    assert len(contradictions) == 1
    assert contradictions[0]["severity"] == "block"
    assert contradictions[0]["card_id"] == c.VENDOR_CARD
    assert contradictions[0]["decision_id"] == waiting["id"]
    assert "partial_sources" not in contradictions[0]
    assert pending_changes(store, job)["count"] == 1
    assert c.snapshot(root) == corpus_before
    assert _job_snapshot(store, job) == job_before


# -- Batch atomicity: one bad change applies none ------------------------------------------------


def test_one_bad_change_in_batch_applies_none(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR, c.GEAR])
    place_record(store, job, str(root), "acme", [c.row(1), c.row(2)], _sure_vendor())

    corpus_before = c.snapshot(root)
    job_before = _job_snapshot(store, job)
    waiting = _waiting_by_element(store, job)

    result = write_changes(
        store,
        job,
        [
            {
                "id": waiting[c.row(1)]["id"],
                "change": EXTEND,
                "text": "The outbound message is ALL_LoadVendors.",
                "reason": "valid identifier from source",
            },
            {
                "id": waiting[c.row(2)]["id"],
                "change": FILL,
                "text": "Gears call StoreMissingGearBatch on GEARS_IN_Q.",
                "reason": "contains missing identifier",
            },
        ],
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["skipped"] == 0
    assert result["disputed"] == 0
    assert result["blocking_count"] == 1
    assert result["findings"][0]["identifier"] == "StoreMissingGearBatch"
    assert result["findings"][0]["decision_id"] == waiting[c.row(2)]["id"]
    assert pending_changes(store, job)["count"] == 2
    assert c.snapshot(root) == corpus_before
    assert _job_snapshot(store, job) == job_before


def test_batch_with_dispute_and_contradiction_applies_none(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR, c.GEAR])
    place_record(store, job, str(root), "acme", [c.row(1), c.row(2)], _sure_vendor())

    job_before = _job_snapshot(store, job)
    waiting = _waiting_by_element(store, job)

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(
            entailment=0.05, not_entailment=0.95, neutral=0.05, contradiction=0.90
        ),
        label="fake:3class",
    )

    result = write_changes(
        store,
        job,
        [
            {
                "id": waiting[c.row(1)]["id"],
                "dispute": NEW,
                "reason": "belongs in a separate card",
            },
            {
                "id": waiting[c.row(2)]["id"],
                "change": FILL,
                "text": "The queue GEARS_IN_Q is disabled and never receives messages.",
                "reason": "contradicts source row",
            },
        ],
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["disputed"] == 0
    assert result["blocking_count"] == 1
    assert queues.person_queue(store, job)["items"] == []
    assert _job_snapshot(store, job) == job_before


def test_multiple_changes_targeting_same_card_do_not_collide(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    section = f"{c.DOCUMENT}#interface-configuration"
    place_record(store, job, str(root), "acme", [c.row(1), section], _sure_vendor())

    waiting = _waiting_by_element(store, job)
    first_id = waiting[c.row(1)]["id"]
    second_id = waiting[section]["id"]

    def scorer(_premise: str, hypothesis: str) -> NliScore:
        if "disabled" in hypothesis:
            return NliScore(entailment=0.03, not_entailment=0.97, neutral=0.05, contradiction=0.92)
        return NliScore(entailment=0.95, not_entailment=0.05, neutral=0.03, contradiction=0.02)

    fake = _FakeVerifier(scorer, label="fake:3class")
    result = write_changes(
        store,
        job,
        [
            {
                "id": first_id,
                "change": EXTEND,
                "text": "The outbound message is ALL_LoadVendors.",
                "reason": "supported by row",
            },
            {
                "id": second_id,
                "change": EXTEND,
                "text": "The outbound message ALL_LoadVendors is disabled in production.",
                "reason": "contradicted claim on same card",
            },
        ],
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    assert result["blocking_count"] == 1
    contradictions = [f for f in result["findings"] if f["kind"] == "nli_contradiction"]
    assert len(contradictions) == 1
    assert contradictions[0]["decision_id"] == second_id


# -- Non-blocking warnings: partial_sources, dropped_caveat, enum_default_check, binary NLI ------


def test_partial_sources_warnings_do_not_block_and_are_returned(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    # Make VENDOR_CARD a hybrid card by adding a non-record source in frontmatter.
    c.memory(
        root,
        c.VENDOR_CARD,
        "Vendor master data goes to VENDORS_IN_Q via StoreVendorBatch.",
        title="Vendor interfaces",
        sources=["https://wiki.invalid/vendor-notes"],
    )
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    (waiting,) = pending_changes(store, job)["changes"]

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(
            entailment=0.05, not_entailment=0.95, neutral=0.05, contradiction=0.90
        ),
        label="fake:3class",
    )

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The outbound queue is EXTERNAL_WIKI_Q and runs offline only.",
            "reason": "notes from wiki and record",
        }],
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0
    assert result["warning_count"] >= 2
    by_kind = {f["kind"]: f for f in result["findings"]}
    assert by_kind["exact_id_missing"]["severity"] == "warn"
    assert by_kind["exact_id_missing"]["partial_sources"] is True
    assert by_kind["nli_contradiction"]["severity"] == "warn"
    assert by_kind["nli_contradiction"]["partial_sources"] is True
    assert pending_changes(store, job)["count"] == 0


def _unverifiable_write(tmp_path, damage):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    (waiting,) = pending_changes(store, job)["changes"]
    damage(store, job, root)
    corpus_before = c.snapshot(root)
    job_before = _job_snapshot(store, job)
    with pytest.raises(LadderError, match="no card text is checked or written"):
        write_changes(
            store,
            job,
            [{
                "id": waiting["id"],
                "change": EXTEND,
                "text": "The outbound queue is PHANTOM_VENDORS_Q.",
                "reason": "records outbound queue",
            }],
        )
    assert c.snapshot(root) == corpus_before
    assert _job_snapshot(store, job) == job_before


def test_write_is_refused_when_the_saved_settings_are_unreadable(tmp_path):
    _unverifiable_write(tmp_path, lambda store, job, _root: (store.directory / job / "placement.json").unlink())


def test_write_is_refused_when_the_target_card_is_gone(tmp_path):
    _unverifiable_write(tmp_path, lambda _store, _job, root: (root / f"{c.VENDOR_CARD}.md").unlink())


def test_write_is_refused_when_the_target_card_cannot_be_read(tmp_path):
    _unverifiable_write(
        tmp_path,
        lambda _store, _job, root: (root / f"{c.VENDOR_CARD}.md").write_bytes(b"---\n\xff\xfe\n---\n"),
    )


def test_dropped_caveat_and_enum_default_check_warn_without_blocking(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", DISPATCH_GUIDE)
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Retry Modes",
        [
            "Vendor queue VENDORS_IN_Q supports MODE_STANDARD (default) and MODE_FAST.",
            "Warning: batches must not exceed 500 records per run or the worker rejects them.",
        ],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    def scorer(_premise: str, hypothesis: str) -> NliScore:
        # Caveat sentence is hypothesis in Direction B; mark it not entailed so dropped_caveat fires.
        if "must not exceed 500" in hypothesis:
            return NliScore(entailment=0.20, not_entailment=0.80, neutral=0.70, contradiction=0.10)
        # Direction A claim is neutral (below contradiction threshold) so enum_default_check runs.
        return NliScore(entailment=0.55, not_entailment=0.45, neutral=0.35, contradiction=0.10)

    fake = _FakeVerifier(scorer, label="fake:3class")

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The vendor queue uses MODE_FAST by default.",
            "reason": "documents default mode",
        }],
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0
    kinds = {f["kind"] for f in result["findings"]}
    assert "enum_default_check" in kinds
    assert "dropped_caveat" in kinds
    assert all(f["severity"] == "warn" for f in result["findings"])
    enum_findings = [f for f in result["findings"] if f["kind"] == "enum_default_check"]
    assert len(enum_findings) == 1
    assert enum_findings[0]["identifier"] == "MODE_FAST"
    caveats = [f for f in result["findings"] if f["kind"] == "dropped_caveat"]
    assert any("must not exceed 500" in f["caveat"] for f in caveats)
    assert pending_changes(store, job)["count"] == 0


def test_unresolved_citation_warns_on_missing_id_but_still_blocks_three_class_contradiction(
    tmp_path,
):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    c.memory(
        root,
        c.VENDOR_CARD,
        "Vendor master data goes to VENDORS_IN_Q via StoreVendorBatch.",
        title="Vendor interfaces",
        sources=[{"kind": "record", "ref": "acme/doc/missing-source@v1.0"}],
    )
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Vendor Sync",
        ["Inbound payloads arrive on VENDORS_IN_Q and run nightly."],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    # Contradiction against the resolved record STILL blocks even with an unresolved citation.
    contradict_verifier = _FakeVerifier(
        lambda _p, _h: NliScore(
            entailment=0.05, not_entailment=0.95, neutral=0.05, contradiction=0.90
        ),
        label="fake:3class",
    )
    blocked = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "Inbound payloads on VENDORS_IN_Q never run nightly and call UNSEEN_SERVICE_Q.",
            "reason": "contradicts resolved record",
        }],
        resolved_verifier=ResolvedVerifier(verifier=contradict_verifier, label=contradict_verifier.label),
        verifier_mode="reader",
    )
    assert blocked["blocked"] is True
    assert blocked["written"] == 0
    assert blocked["counts_by_kind"]["nli_contradiction"] == 1
    assert blocked["counts_by_kind"]["unresolved_citation"] == 1
    exact_findings = [f for f in blocked["findings"] if f["kind"] == "exact_id_missing"]
    assert len(exact_findings) == 1
    assert exact_findings[0]["severity"] == "warn"
    assert exact_findings[0]["partial_sources"] is True

    # Missing identifier alone downgrades to partial_sources warning and allows commit.
    allowed = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "Inbound payloads on VENDORS_IN_Q also reference UNSEEN_SERVICE_Q.",
            "reason": "unresolved source prevents hard exact-id block",
        }],
    )
    assert allowed["blocked"] is False
    assert allowed["written"] == 1
    assert allowed["blocking_count"] == 0
    by_kind = {f["kind"]: f for f in allowed["findings"]}
    assert by_kind["unresolved_citation"]["severity"] == "warn"
    assert by_kind["exact_id_missing"]["severity"] == "warn"
    assert by_kind["exact_id_missing"]["partial_sources"] is True


def test_binary_verifier_not_entailed_warns_without_blocking(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", DISPATCH_GUIDE)
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Vendor Queue",
        ["The queue VENDORS_IN_Q delivers vendor updates nightly."],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.15, not_entailment=0.85),
        label="fake:binary",
    )

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The queue VENDORS_IN_Q runs every minute for live updates.",
            "reason": "binary NLI cannot block",
        }],
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="local-ml",
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0
    assert result["counts_by_kind"]["nli_not_entailed"] == 1
    assert result["counts_by_kind"]["nli_contradiction"] == 0
    assert result["findings"][0]["severity"] == "warn"


def test_frontmatter_shaped_preamble_on_an_existing_card_is_checked_as_body(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    job_before = _job_snapshot(store, job)
    (waiting,) = pending_changes(store, job)["changes"]

    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": EXTEND,
            "text": (
                "---\ntitle: PhantomVendorService\nqueue: PHANTOM_VENDORS_Q\n---\n"
                "The outbound queue is described in the record."
            ),
            "reason": "hides identifiers in a preamble",
        }],
    )

    assert result["blocked"] is True
    assert result["written"] == 0
    identifiers = {f["identifier"] for f in result["findings"] if f["kind"] == "exact_id_missing"}
    assert "PHANTOM_VENDORS_Q" in identifiers
    assert _job_snapshot(store, job) == job_before


def test_new_concept_frontmatter_with_a_non_record_source_downgrades_to_warning(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    job = c.table_record(store, tmp_path / "in", [c.GEAR])
    place_record(store, job, str(root), "acme", [c.row(1)], b.FakeJev(lambda _s: (NEW, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    proposed_card = (
        "---\n"
        "title: Gear import\n"
        "sources:\n"
        "  - https://wiki.invalid/gears\n"
        "---\n\n"
        "Gears use GEARS_IN_Q and ExternalWikiService.\n"
    )
    result = write_changes(
        store,
        job,
        [{
            "id": waiting["id"],
            "change": FILL,
            "text": proposed_card,
            "reason": "combines record and wiki source",
        }],
    )

    assert result["blocked"] is False
    assert result["written"] == 1
    assert result["blocking_count"] == 0
    assert result["counts_by_kind"]["exact_id_missing"] == 1
    assert result["findings"][0]["severity"] == "warn"
    assert result["findings"][0]["partial_sources"] is True


# -- CLI `hive ingest write` and MCP `write_changes` ----------------------------------------------


def test_cli_write_exits_nonzero_on_blocking_missing_id_and_zero_on_warning(tmp_path, capsys):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", c.DOCUMENT)
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], _sure_vendor())
    (waiting,) = pending_changes(store, job)["changes"]

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(
        json.dumps([{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The outbound queue is MISSING_FROM_SOURCE_Q.",
            "reason": "test missing id",
        }]),
        encoding="utf-8",
    )

    jobs_flag = ["--jobs-dir", str(store.directory)]
    rc = main([*jobs_flag, "write", job, str(bad_file), "--verifier", "none"])
    out = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert out["blocked"] is True
    assert out["written"] == 0
    assert out["counts_by_kind"]["exact_id_missing"] == 1
    assert pending_changes(store, job)["count"] == 1

    good_file = tmp_path / "good.json"
    good_file.write_text(
        json.dumps([{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "The outbound message is ALL_LoadVendors.",
            "reason": "exact id from source",
        }]),
        encoding="utf-8",
    )
    rc_ok = main([*jobs_flag, "write", job, str(good_file), "--verifier", "none"])
    out_ok = json.loads(capsys.readouterr().out)

    assert rc_ok == 0
    assert out_ok["blocked"] is False
    assert out_ok["written"] == 1
    assert out_ok["findings"] == []


def test_cli_write_blocks_on_fake_reader_three_class_contradiction(tmp_path, capsys):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", DISPATCH_GUIDE)
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Vendor Sync",
        ["Inbound queue VENDORS_IN_Q runs nightly in batch mode."],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    change_file = tmp_path / "contradict.json"
    change_file.write_text(
        json.dumps([{
            "id": waiting["id"],
            "change": EXTEND,
            "text": "Inbound queue VENDORS_IN_Q never runs in batch mode.",
            "reason": "contradicts source",
        }]),
        encoding="utf-8",
    )

    with _fake_reader_verifier_server(
        lambda _p, _h: {"entailment": 0.04, "neutral": 0.04, "contradiction": 0.92}
    ) as (url, received):
        rc = main([
            "--jobs-dir", str(store.directory),
            "--reader-url", url,
            "write", job, str(change_file), "--verifier", "reader",
        ])
    out = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert received
    assert out["blocked"] is True
    assert out["written"] == 0
    assert out["counts_by_kind"]["nli_contradiction"] == 1
    assert pending_changes(store, job)["count"] == 1


def test_mcp_write_changes_returns_findings_when_blocked_and_when_warning(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = _corpus_citing(tmp_path / "corpus", DISPATCH_GUIDE)
    job, sec_id = _section_job(
        store,
        tmp_path / "in",
        "Vendor Sync",
        [
            "Inbound queue VENDORS_IN_Q runs nightly in batch mode.",
            "Warning: batches must not exceed 500 records per run.",
        ],
    )
    place_record(store, job, str(root), "acme", [sec_id], b.FakeJev(lambda _s: (c.VENDOR_CARD, 0.99)))
    (waiting,) = pending_changes(store, job)["changes"]

    def scorer(_premise: str, hypothesis: str) -> dict[str, float]:
        if "must not exceed 500" in hypothesis:
            return {"entailment": 0.20, "neutral": 0.70, "contradiction": 0.10}
        if "never runs" in hypothesis:
            return {"entailment": 0.04, "neutral": 0.04, "contradiction": 0.92}
        return {"entailment": 0.92, "neutral": 0.05, "contradiction": 0.03}

    with _fake_reader_verifier_server(scorer) as (url, _received):
        _, (blocked_id, blocked_nli, allowed_warn) = drive(
            store.directory,
            [
                (
                    "write_changes",
                    {
                        "job": job,
                        "verifier": "reader",
                        "changes": [{
                            "id": waiting["id"],
                            "change": EXTEND,
                            "text": "Uses MISSING_QUEUE_99 for batch sync.",
                            "reason": "bad id",
                        }],
                    },
                ),
                (
                    "write_changes",
                    {
                        "job": job,
                        "verifier": "reader",
                        "changes": [{
                            "id": waiting["id"],
                            "change": EXTEND,
                            "text": "Inbound queue VENDORS_IN_Q never runs in batch mode.",
                            "reason": "contradiction",
                        }],
                    },
                ),
                (
                    "write_changes",
                    {
                        "job": job,
                        "verifier": "reader",
                        "changes": [{
                            "id": waiting["id"],
                            "change": EXTEND,
                            "text": "Inbound queue VENDORS_IN_Q runs nightly in batch mode.",
                            "reason": "valid claim omitting caveat",
                        }],
                    },
                ),
            ],
            "--reader-url",
            url,
        )

    assert blocked_id["blocked"] is True
    assert blocked_id["written"] == 0
    assert blocked_id["counts_by_kind"]["exact_id_missing"] == 1

    assert blocked_nli["blocked"] is True
    assert blocked_nli["written"] == 0
    assert blocked_nli["counts_by_kind"]["nli_contradiction"] == 1

    assert allowed_warn["blocked"] is False
    assert allowed_warn["written"] == 1
    assert allowed_warn["blocking_count"] == 0
    assert allowed_warn["counts_by_kind"]["dropped_caveat"] == 1
    assert pending_changes(store, job)["count"] == 0
