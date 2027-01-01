"""Tests for Gap 2: published corpus decision record reuse, durable content fingerprints,
authority ranking, provenance, cancellation, safety guards, CLI and MCP integration.

All fixtures are synthetic and offline. No live Jev call is ever made.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image, ImageDraw

from hive.ingest import fingerprints as fp
from hive.ingest import queues
from hive.ingest.bloat.restore import restore
from hive.ingest.cli import main as cli_main
from hive.ingest.diagram.extract import extract_diagrams
from hive.ingest.diagram.resolve import CONTENT_CHOICE, DECORATION_CHOICE, TRANSCRIPT
from hive.ingest.diagram.state import DiagramState, Register
from hive.ingest.diagram.transcribe import pending_pictures, transcribe_pictures
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    BLOAT,
    CLAUDE,
    CODE,
    DECIDED,
    EDGE,
    HANDLER,
    HEADER_ROW,
    HOLDS,
    JEV,
    KEEP,
    MODEL,
    PERSON,
    PICTURE,
    REMOVE,
    TEXT,
    TITLE_ROW,
    WRONG,
    Decision,
)
from hive.ingest.placement.place import place_record
from hive.ingest.records import Records
from hive.ingest.reference import (
    INDEX_FORMAT,
    MATCH_EXACT,
    MATCH_NEAR,
    MATCH_PERCEPTUAL,
    ReferenceEntry,
    ReferenceError,
    ReferenceIndex,
    build_reference,
    load_reference,
)
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.sheets.extract import extract_sheets
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import corpusbuild as cb
from tests.ingest import xlsxbuild as x
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving

LEGAL_V1 = (
    "Copyright 2024 Acme Systems Ltd. All rights reserved. This document is confidential "
    "and proprietary and may not be reproduced or distributed without prior written consent."
)
LEGAL_V2_NEAR = (
    "Copyright 2025 Acme Systems Ltd. All rights reserved. This document is confidential "
    "and proprietary and may not be reproduced or distributed without prior written consent."
)
TECH_PROSE_A = (
    "The order service publishes payment events to the ledger queue using JSON payloads "
    "with retry backoff and idempotency keys for downstream consumers."
)
TECH_PROSE_B = (
    "The inventory service reads shipment events from the warehouse topic using binary frames "
    "with batch commits and sequence checkpoints for warehouse scanners."
)


class FakeJev:
    """Offline Jev double supporting both Choice and Noul questions."""

    def __init__(self, handler_fn, *, model: str = MODEL):
        self.handler_fn = handler_fn
        self.model = model
        self.asked: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def ask(self, state: dict[str, Any], questions: dict[str, Any], *, model: str = MODEL) -> dict:
        self.asked.append((state, questions))
        answers = {}
        for qid, question in questions.items():
            answers[qid] = self.handler_fn(state, question, qid)
        return {"model": self.model, "answers": answers}


def _choice_answer(choice: str, options: list[str], prob: float = 0.96) -> dict[str, Any]:
    others = [o for o in options if o != choice]
    rest = round((1.0 - prob) / len(others), 6) if others else 0.0
    probs = {o: rest for o in others}
    probs[choice] = round(1.0 - sum(probs.values()), 6)
    return {"type": "choice", "choice": choice, "probabilities": probs, "confidence": prob}


def _never_jev() -> FakeJev:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Jev must not be called when reference reuse settles the decision")
    return FakeJev(boom)


def _patterned_image(
    size: tuple[int, int] = (240, 160),
    *,
    fmt: str = "PNG",
    variant: str = "diagram_a",
    quality: int = 88,
) -> bytes:
    """Synthetic high-contrast image with distinct horizontal and vertical gradients."""
    img = Image.new("RGB", size, (245, 245, 245))
    draw = ImageDraw.Draw(img)
    w, h = size
    if variant == "diagram_a":
        draw.rectangle((int(w * 0.08), int(h * 0.12), int(w * 0.42), int(h * 0.48)),
                       fill=(30, 60, 140), outline=(10, 20, 60), width=4)
        draw.rectangle((int(w * 0.56), int(h * 0.52), int(w * 0.92), int(h * 0.88)),
                       fill=(180, 50, 40), outline=(90, 15, 10), width=4)
        draw.line((int(w * 0.42), int(h * 0.30), int(w * 0.56), int(h * 0.70)),
                  fill=(20, 20, 20), width=5)
    elif variant == "diagram_b":
        draw.ellipse((int(w * 0.55), int(h * 0.08), int(w * 0.92), int(h * 0.45)),
                     fill=(20, 140, 60), outline=(10, 60, 20), width=4)
        draw.polygon([(int(w * 0.10), int(h * 0.90)),
                      (int(w * 0.30), int(h * 0.45)),
                      (int(w * 0.50), int(h * 0.90))],
                     fill=(220, 170, 20), outline=(80, 50, 10))
    else:
        # Solid blank color
        img = Image.new("RGB", size, (128, 128, 128))
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=quality)
    else:
        img.save(buf, format=fmt)
    return buf.getvalue()


def _extract_doc_with_passage(
    store: JobStore,
    folder: Path,
    filename: str,
    passage: str,
    *,
    section: str = "Legal Notice",
    namespace: str = "acme",
) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    doc = Doc()
    doc.page(1)
    doc.heading(section, page=1)
    doc.text(passage, page=1)
    doc.text("Core widget architecture handles asynchronous order placement.", page=1)
    pdf_bytes = b.titled_pdf(folder / filename, filename).read_bytes()
    with serving(FakeServe(lambda data: {pdf_bytes: doc.json()}[data], pending_polls=0)) as srv:
        reader = DoclingReader(DoclingServe(srv.url), LocalDocling(version=lambda: None))
        job_id = str(scan_folder(folder, store)["job"])
        summary = extract_documents(store, job_id, reader, namespace=namespace)
    assert summary["failed"]["count"] == 0, summary["failed"]
    return job_id


# -- 1. Fingerprints ------------------------------------------------------------------------------

def test_picture_dhash_matches_reencoded_and_resized_but_rejects_distinct_and_blank():
    png_orig = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    jpg_resized = _patterned_image((180, 120), fmt="JPEG", variant="diagram_a", quality=80)
    distinct = _patterned_image((240, 160), fmt="PNG", variant="diagram_b")
    blank = _patterned_image((240, 160), fmt="PNG", variant="blank")

    h_orig = fp.picture_dhash(png_orig)
    h_resized = fp.picture_dhash(jpg_resized)
    h_distinct = fp.picture_dhash(distinct)

    assert h_orig is not None and h_resized is not None and h_distinct is not None
    assert hashlib.sha256(png_orig).hexdigest() != hashlib.sha256(jpg_resized).hexdigest()
    assert fp.hamming_distance(h_orig, h_resized) <= fp.PICTURE_DHASH_MAX_DISTANCE
    assert fp.hamming_distance(h_orig, h_distinct) > fp.PICTURE_DHASH_MAX_DISTANCE
    assert fp.picture_dhash(blank) is None


def test_boilerplate_fingerprints_exact_near_and_guards():
    fp1 = fp.bloat_fingerprints(LEGAL_V1)
    fp1_reformatted = fp.bloat_fingerprints(f"  {LEGAL_V1.upper().replace('.', ' ')}  ")
    fp2_near = fp.bloat_fingerprints(LEGAL_V2_NEAR)
    fp_tech_a = fp.bloat_fingerprints(TECH_PROSE_A)
    fp_tech_b = fp.bloat_fingerprints(TECH_PROSE_B)

    assert fp1["exact"] == fp1_reformatted["exact"]
    assert fp1["exact"] != fp2_near["exact"]
    dist = fp.bloat_near_distance(fp1, fp2_near)
    assert dist is not None and dist <= fp.PASSAGE_MINHASH_MAX_DISTANCE
    assert fp.bloat_near_distance(fp_tech_a, fp_tech_b) is None
    # Closely phrased distinct technical prose swapping domain nouns must not collide either.
    fp_tech_similar = fp.bloat_fingerprints(
        "The order service publishes invoice events to the billing queue using XML payloads "
        "with retry backoff and idempotency keys for downstream consumers."
    )
    assert fp.bloat_near_distance(fp_tech_a, fp_tech_similar) is None

    # Distinct technical identifiers must never near-match even with identical surrounding prose.
    id_a = fp.bloat_fingerprints(
        "Confidential notice for integration queue ORDER_EVENTS_V1 in staging environment only."
    )
    id_b = fp.bloat_fingerprints(
        "Confidential notice for integration queue BILLING_EVENTS_V2 in staging environment only."
    )
    assert fp.bloat_near_distance(id_a, id_b) is None

    # Short snippets (< 8 tokens) match only exact, never near.
    short = fp.bloat_fingerprints("TBD by architecture team")
    assert "near" not in short
    assert fp.bloat_near_distance(short, short) is None


# -- 2. Reference index compilation, determinism, privacy, authority, cancellation ----------------

def test_authority_ranking_supersession_and_cancellation():
    exact_fp = "a" * 64
    entries = [
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="table",
            actor=CODE, authority_rank=1, source_job_id="job-1", source_decision_id="d-0001",
            recorded_at="2026-08-05T00:00:00+00:00",
        ),
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="mapping",
            actor=JEV, authority_rank=2, model=MODEL, confidence=0.95,
            source_job_id="job-2", source_decision_id="d-0002",
            recorded_at="2026-08-04T00:00:00+00:00",
        ),
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="document",
            actor=CLAUDE, authority_rank=3, source_job_id="job-3", source_decision_id="d-0003",
            recorded_at="2026-08-03T00:00:00+00:00",
        ),
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="table",
            actor=PERSON, authority_rank=4, source_job_id="job-4", source_decision_id="d-0004",
            recorded_at="2026-08-01T00:00:00+00:00",
        ),
    ]
    # Person beats newer claude/jev/code regardless of timestamp.
    index = ReferenceIndex(entries)
    match = index.lookup(HANDLER, {"exact": exact_fp})
    assert match is not None
    assert match.entry.actor == PERSON and match.entry.choice == "table"
    assert match.match_kind == MATCH_EXACT
    assert match.entry.source_job_id == "job-4"

    # Equal authority: newer timestamp wins.
    equal_entries = [
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="table",
            actor=CLAUDE, authority_rank=3, source_job_id="job-old", source_decision_id="d-0001",
            recorded_at="2026-08-01T00:00:00+00:00",
        ),
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="mapping",
            actor=CLAUDE, authority_rank=3, source_job_id="job-new", source_decision_id="d-0002",
            recorded_at="2026-08-02T00:00:00+00:00",
        ),
    ]
    eq_match = ReferenceIndex(equal_entries).lookup(HANDLER, {"exact": exact_fp})
    assert eq_match is not None
    assert eq_match.entry.choice == "mapping" and eq_match.entry.source_job_id == "job-new"

    # Cancellation by higher-authority entry suppresses lower-authority replay.
    cancelled_entries = [
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice="mapping",
            actor=JEV, authority_rank=2, model=MODEL, confidence=0.97,
            source_job_id="job-1", source_decision_id="d-0001",
            recorded_at="2026-08-01T00:00:00+00:00",
        ),
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": exact_fp}, choice=None,
            actor=PERSON, authority_rank=4, source_job_id="job-2", source_decision_id="d-0002",
            recorded_at="2026-08-02T00:00:00+00:00", cancelled=True,
            cancellation_reason="cancelled",
        ),
    ]
    cancelled_index = ReferenceIndex(cancelled_entries)
    assert cancelled_index.lookup(HANDLER, {"exact": exact_fp}) is None
    assert cancelled_index.counts()["cancelled"] == 1


def test_exact_picture_priority_over_perceptual_match():
    img_a = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    img_b = _patterned_image((180, 120), fmt="JPEG", variant="diagram_a", quality=82)
    sha_a = hashlib.sha256(img_a).hexdigest()
    sha_b = hashlib.sha256(img_b).hexdigest()
    dhash_a = fp.picture_dhash(img_a)
    dhash_b = fp.picture_dhash(img_b)
    assert dhash_a is not None and dhash_b is not None

    index = ReferenceIndex([
        # Higher-authority decision on img_a (perceptual match for img_b)
        ReferenceEntry(
            kind=PICTURE, fingerprints={"exact": sha_a, "perceptual": dhash_a},
            choice=CONTENT_CHOICE, actor=PERSON, authority_rank=4,
            source_job_id="job-a", source_decision_id="d-0001",
            recorded_at="2026-08-01T00:00:00+00:00",
        ),
        # Exact SHA-256 decision on img_b
        ReferenceEntry(
            kind=PICTURE, fingerprints={"exact": sha_b, "perceptual": dhash_b},
            choice=DECORATION_CHOICE, actor=CLAUDE, authority_rank=3,
            source_job_id="job-b", source_decision_id="d-0002",
            recorded_at="2026-08-02T00:00:00+00:00",
        ),
    ])
    match = index.lookup(PICTURE, {"exact": sha_b, "perceptual": dhash_b})
    assert match is not None
    assert match.match_kind == MATCH_EXACT
    assert match.entry.choice == DECORATION_CHOICE and match.entry.source_job_id == "job-b"


def test_published_view_path_is_never_read_when_compiling(tmp_path):
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    sha = hashlib.sha256(img).hexdigest()
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(img)
    published = tmp_path / "pub" / "20260715T120000Z-12345678"
    (published / "diagrams" / "pictures").mkdir(parents=True)

    records = []
    for number, exact in enumerate((sha, "../../../../elsewhere"), start=1):
        decision = Decision.new(f"d-{number:04d}", PICTURE, ["old.docx"], {
            DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
        })
        decision.fingerprints = {"exact": exact}
        decision.view = str(outside)
        decision.claude_answers(CONTENT_CHOICE, "a diagram")
        records.append(json.dumps(decision.record()))
    (published / "decisions.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")

    unread = load_reference(published)
    assert unread is not None and len(unread.entries) == 2
    assert all("perceptual" not in e.fingerprints for e in unread.entries)

    # A picture published beside the decisions file is still read.
    (published / "diagrams" / "pictures" / f"{sha}.png").write_bytes(img)
    beside = load_reference(published)
    assert beside is not None
    found = {e.fingerprints["exact"]: e.fingerprints.get("perceptual") for e in beside.entries}
    assert found[sha] == fp.picture_dhash(img)


def test_compiled_index_is_deterministic_and_stores_no_raw_text_or_secrets(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    job_id = _extract_doc_with_passage(store, folder, "spec.pdf", LEGAL_V1)
    # Settle bloat with Jev answering keep.
    jev = FakeJev(lambda _s, _q, _id: {"type": "noul", "noul": 0.96})
    decide(store, job_id, lambda: jev)

    # Also add a credential-like decision directly into a second published decisions.jsonl.
    secret_sentinel = "SUPER_SECRET_TOKEN_XYZ_998877"
    corpus_runs = tmp_path / "corpus" / "ingest-runs" / "acme"
    run1_dir = corpus_runs / job_id
    run1_dir.mkdir(parents=True)
    decisions_1 = run1_dir / "decisions.jsonl"
    decisions_1.write_text(
        (store.directory / job_id / "decisions.jsonl").read_text(encoding="ascii"),
        encoding="utf-8",
    )

    run2_dir = corpus_runs / "20260802T100000Z-11223344"
    run2_dir.mkdir(parents=True)
    cred_decision = Decision.new("d-0009", BLOAT, ["secrets.pdf"], {KEEP: "k", REMOVE: "r"})
    cred_decision.question = {
        "document": "secrets", "section": "Auth",
        "passage": f"Confidential API_KEY={secret_sentinel} do not distribute",
    }
    cred_decision.step(PERSON, "decided", answer=KEEP, why="contains secret")
    cred_decision.decide(PERSON, KEEP, "contains secret")
    decisions_2 = run2_dir / "decisions.jsonl"
    decisions_2.write_text(json.dumps(cred_decision.record()) + "\n", encoding="utf-8")

    out_a = tmp_path / "index-a.json"
    out_b = tmp_path / "index-b.json"
    res_a = build_reference([tmp_path / "corpus"], out_a)
    res_b = build_reference([decisions_2, decisions_1], out_b)

    assert res_a["skipped_credentials"] == 1 and res_b["skipped_credentials"] == 1
    assert out_a.read_text(encoding="utf-8") == out_b.read_text(encoding="utf-8")

    raw_index = out_a.read_text(encoding="utf-8")
    parsed = json.loads(raw_index)
    assert parsed["format"] == INDEX_FORMAT
    assert parsed["counts"]["active"] == 1
    assert "Copyright 2024" not in raw_index
    assert "Acme Systems" not in raw_index
    assert secret_sentinel not in raw_index
    assert "spec.pdf" not in raw_index

    # Direct load of corpus dir matches compiled index.
    direct = load_reference(tmp_path / "corpus")
    compiled = load_reference(out_a)
    assert direct is not None and compiled is not None
    assert direct.as_dict() == compiled.as_dict()


def test_forbidden_alone_safety_guards_on_bloat_remove_and_text_wrong(tmp_path):
    exact_bloat = fp.bloat_fingerprints(LEGAL_V1)
    exact_text = "b" * 64

    # Even if a compiled index file is hand-crafted with jev bloat=remove or text=wrong,
    # load_reference AND ReferenceIndex.lookup must reject them.
    unsafe_index_path = tmp_path / "unsafe.json"
    unsafe_index_path.write_text(json.dumps({
        "schema_version": 1,
        "format": INDEX_FORMAT,
        "kinds": {
            BLOAT: [
                {
                    "kind": BLOAT, "fingerprints": exact_bloat, "choice": REMOVE,
                    "actor": JEV, "authority_rank": 2, "model": MODEL, "confidence": 0.99,
                    "source_job_id": "job-old", "source_decision_id": "d-0001",
                    "recorded_at": "2026-08-01T00:00:00+00:00", "cancelled": False,
                },
                {
                    "kind": BLOAT, "fingerprints": {"exact": "c" * 64}, "choice": REMOVE,
                    "actor": CLAUDE, "authority_rank": 3,
                    "source_job_id": "job-old", "source_decision_id": "d-0002",
                    "recorded_at": "2026-08-01T00:00:00+00:00", "cancelled": False,
                },
            ],
            TEXT: [
                {
                    "kind": TEXT, "fingerprints": {"exact": exact_text}, "choice": WRONG,
                    "actor": JEV, "authority_rank": 2, "model": MODEL, "confidence": 0.99,
                    "source_job_id": "job-old", "source_decision_id": "d-0003",
                    "recorded_at": "2026-08-01T00:00:00+00:00", "cancelled": False,
                },
            ],
        },
    }), encoding="utf-8")

    loaded = load_reference(unsafe_index_path)
    assert loaded is not None
    assert loaded.lookup(BLOAT, exact_bloat) is None
    assert loaded.lookup(BLOAT, {"exact": "c" * 64}) is None
    assert loaded.lookup(TEXT, {"exact": exact_text}) is None

    # Direct in-memory construction also refuses forbidden-alone non-person answers.
    in_mem = ReferenceIndex([
        ReferenceEntry(
            kind=BLOAT, fingerprints=exact_bloat, choice=REMOVE, actor=JEV,
            authority_rank=2, model=MODEL, confidence=0.99, source_job_id="j1",
            source_decision_id="d-0001",
        ),
        ReferenceEntry(
            kind=TEXT, fingerprints={"exact": exact_text}, choice=WRONG, actor=JEV,
            authority_rank=2, model=MODEL, confidence=0.99, source_job_id="j1",
            source_decision_id="d-0002",
        ),
    ])
    assert in_mem.lookup(BLOAT, exact_bloat) is None
    assert in_mem.lookup(TEXT, {"exact": exact_text}) is None

    # Authoritative person answers ARE allowed for bloat=remove and text=wrong.
    person_index = ReferenceIndex([
        ReferenceEntry(
            kind=BLOAT, fingerprints=exact_bloat, choice=REMOVE, actor=PERSON,
            authority_rank=4, source_job_id="j2", source_decision_id="d-0010",
        ),
        ReferenceEntry(
            kind=TEXT, fingerprints={"exact": exact_text}, choice=WRONG, actor=PERSON,
            authority_rank=4, source_job_id="j2", source_decision_id="d-0011",
        ),
    ])
    bloat_hit = person_index.lookup(BLOAT, exact_bloat)
    text_hit = person_index.lookup(TEXT, {"exact": exact_text})
    assert bloat_hit is not None and bloat_hit.entry.choice == REMOVE
    assert text_hit is not None and text_hit.entry.choice == WRONG


# -- 3. End-to-end reuse: handler routing ---------------------------------------------------------

def test_handler_routing_reuse_preserves_provenance_and_skips_jev(tmp_path):
    store = JobStore(tmp_path / "jobs")
    in1 = tmp_path / "run1"
    b.write(in1 / "widgets.csv", "Code,Description,Owner\nW1,Small widget,Ops\n")
    job1 = str(scan_folder(in1, store)["job"])
    jev1 = FakeJev(lambda _s, q, _id: _choice_answer("table", list(q["criteria"]), 0.96))
    decide(store, job1, lambda: jev1)
    assert len(jev1.asked) == 1

    # Publish job1's decisions under corpus/ingest-runs/<scope>/<job>/decisions.jsonl
    published = tmp_path / "corpus" / "ingest-runs" / "acme" / job1
    published.mkdir(parents=True)
    (published / "decisions.jsonl").write_text(
        (store.directory / job1 / "decisions.jsonl").read_text(encoding="ascii"),
        encoding="utf-8",
    )
    index_file = tmp_path / "reference-index.json"
    build_reference([tmp_path / "corpus"], index_file)

    # Run 2: same CSV content under a DIFFERENT filename -> reused via excerpt/file fingerprint,
    # zero Jev calls.
    in2 = tmp_path / "run2"
    b.write(in2 / "renamed-widgets.csv", "Code,Description,Owner\nW1,Small widget,Ops\n")
    job2 = str(scan_folder(in2, store)["job"])
    summary = decide(store, job2, _never_jev, reference=index_file)

    assert summary["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 1}
    assert summary["ladder"]["reused"]["count"] == 1
    assert summary["ladder"]["reused"]["match_kinds"]["exact"] == 1
    assert summary["decided_by"]["jev"] == 1

    loaded2 = store.load(job2)
    (dec,) = loaded2.decisions
    assert dec.status == DECIDED and dec.actor == JEV and dec.choice == "table"
    assert dec.reused["source_job_id"] == job1
    assert dec.reused["source_decision_id"] == "d-0001"
    assert dec.reused["original_actor"] == JEV
    assert dec.reused["model"] == MODEL
    assert dec.reused["confidence"] == 0.96
    assert dec.reused["match_kind"] == MATCH_EXACT

    # Provenance also persisted in ledger.jsonl and coverage gate passes.
    (ledger_entry,) = loaded2.entries
    assert ledger_entry["handler"] == "table"
    assert ledger_entry["decided_by"] == JEV
    assert ledger_entry["reused"] == dec.reused
    assert coverage(store, job2)["ladder"]["reused"]["count"] == 1


def test_handler_credential_file_is_never_reused(tmp_path):
    store = JobStore(tmp_path / "jobs")
    in1 = tmp_path / "run1"
    csv_body = "Setting,Value\nPassword,invented-secret-123\n"
    b.write(in1 / "setup.csv", csv_body)
    job1 = str(scan_folder(in1, store)["job"])
    sha = str(store.load(job1).entries[0]["sha256"])

    # Even if an index contains an entry for that exact file sha256, credential-like files must
    # never be settled from the reference.
    file_fp = fp.handler_file_fingerprint(sha, "csv", ["mapping", "table", "none"])
    ref = ReferenceIndex([
        ReferenceEntry(
            kind=HANDLER, fingerprints={"exact": file_fp}, choice="table",
            actor=PERSON, authority_rank=4, source_job_id="job-ext",
            source_decision_id="d-0001", recorded_at="2026-08-01T00:00:00+00:00",
        ),
    ])
    summary = decide(store, job1, _never_jev, reference=ref)
    assert summary["run"]["reused"] == 0
    assert summary["states"]["unhandled"] == 1
    assert summary["ladder"]["person_queue"]["count"] == 1


# -- 4. End-to-end reuse: pictures (exact, perceptual, local Register backwards compat) -----------

def test_picture_decoration_is_reused_on_exact_bytes_only(tmp_path):
    store1 = JobStore(tmp_path / "jobs-1")
    in1 = tmp_path / "in1"
    orig_png = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    b.write(in1 / "banner.png", orig_png)
    job1 = str(scan_folder(in1, store1)["job"])
    extract_diagrams(store1, job1, namespace="acme")
    waiting = pending_pictures(store1, job1)["pictures"]
    assert len(waiting) == 1
    # Claude marks it decoration.
    reader = DoclingReader(None, LocalDocling(version=lambda: None))
    transcribe_pictures(store1, job1, reader, [
        {"id": waiting[0]["id"], "kind": DECORATION_CHOICE, "reason": "brand banner"},
    ])

    ref_index = tmp_path / "pic-ref.json"
    build_reference([store1.directory / job1 / "decisions.jsonl"], ref_index)

    # Fresh job stores below, so no machine-local Register cache exists.
    resized_jpg = _patterned_image((180, 120), fmt="JPEG", variant="diagram_a", quality=82)
    store2 = JobStore(tmp_path / "jobs-2")
    in2 = tmp_path / "in2"
    b.write(in2 / "banner_small.jpg", resized_jpg)
    job2 = str(scan_folder(in2, store2)["job"])
    resized = extract_diagrams(store2, job2, namespace="acme", reference=ref_index)
    assert resized["reused_from_reference"] == 0
    assert resized["pictures"]["waiting"]["transcription"] == 1

    store3 = JobStore(tmp_path / "jobs-3")
    in3 = tmp_path / "in3"
    b.write(in3 / "banner.png", orig_png)
    b.write(in3 / "architecture.png",
            _patterned_image((240, 160), fmt="PNG", variant="diagram_b"))
    job3 = str(scan_folder(in3, store3)["job"])
    summary = extract_diagrams(store3, job3, namespace="acme", reference=ref_index)

    assert summary["reused_from_reference"] == 1
    assert summary["pictures"]["outcomes"]["decoration"] == 1
    assert summary["pictures"]["waiting"]["transcription"] == 1

    # Verify full provenance in decisions.jsonl and diagrams/ledger.jsonl.
    (dec,) = [d for d in store3.load(job3).decisions if d.kind == PICTURE]
    assert dec.choice == DECORATION_CHOICE
    assert dec.actor == CLAUDE
    assert dec.reused["match_kind"] == MATCH_EXACT
    assert dec.reused["source_job_id"] == job1
    assert dec.reused["original_actor"] == CLAUDE

    diag_ledger = DiagramState(store3.directory / job3).ledger()
    reused_pic_entry = next(e for e in diag_ledger if e.get("reused"))
    assert reused_pic_entry["reused"]["match_kind"] == MATCH_EXACT
    assert reused_pic_entry["state"] == "left out"


def test_picture_content_is_reused_on_a_perceptual_match(tmp_path):
    orig_png = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    published = Decision.new("d-0001", PICTURE, ["old.docx"], {
        DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
    })
    published.fingerprints = fp.picture_fingerprints(
        hashlib.sha256(orig_png).hexdigest(), fp.picture_dhash(orig_png))
    published.claude_answers(CONTENT_CHOICE, "an architecture diagram")
    pub_dir = tmp_path / "pub" / "20260715T120000Z-12345678"
    pub_dir.mkdir(parents=True)
    (pub_dir / "decisions.jsonl").write_text(
        json.dumps(published.record()) + "\n", encoding="utf-8")

    store = JobStore(tmp_path / "jobs")
    in2 = tmp_path / "in2"
    b.write(in2 / "small.jpg",
            _patterned_image((180, 120), fmt="JPEG", variant="diagram_a", quality=82))
    job = str(scan_folder(in2, store)["job"])
    summary = extract_diagrams(store, job, namespace="acme", reference=pub_dir)

    assert summary["reused_from_reference"] == 1
    (dec,) = [d for d in store.load(job).decisions if d.kind == PICTURE]
    assert dec.choice == CONTENT_CHOICE
    assert dec.reused["match_kind"] == MATCH_PERCEPTUAL
    assert dec.reused["source_job_id"] == "20260715T120000Z-12345678"
    assert dec.reused["distance"] <= fp.PICTURE_DHASH_MAX_DISTANCE


def test_transcription_of_a_reused_content_picture_is_not_asked_for_again(tmp_path):
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")

    def publish_content(job_name: str, actor: str) -> Path:
        decision = Decision.new("d-0001", PICTURE, ["old.docx"], {
            DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
        })
        decision.fingerprints = fp.picture_fingerprints(
            hashlib.sha256(img).hexdigest(), fp.picture_dhash(img))
        answer = decision.person_answers if actor == PERSON else decision.claude_answers
        answer(CONTENT_CHOICE, "an architecture diagram")
        directory = tmp_path / "pub" / job_name
        directory.mkdir(parents=True)
        (directory / "decisions.jsonl").write_text(
            json.dumps(decision.record()) + "\n", encoding="utf-8")
        return directory

    store = JobStore(tmp_path / "jobs")

    def extract(name: str, reference: Path | None) -> tuple[str, dict[str, Any]]:
        b.write(tmp_path / name / "design.png", img)
        job = str(scan_folder(tmp_path / name, store)["job"])
        return job, extract_diagrams(store, job, namespace="acme", reference=reference)

    job1, first = extract("in1", publish_content("20260715T120000Z-12345678", CLAUDE))
    assert first["reused_from_reference"] == 1
    ocr = Doc()
    ocr.text("Order Planner")
    ocr.text("Warehouse Broker")
    with serving(FakeServe(ocr.json(), pending_polls=0)) as server:
        transcribe_pictures(
            store, job1, DoclingReader(DoclingServe(server.url),
                                       LocalDocling(version=lambda: None)),
            [{"id": pending_pictures(store, job1)["pictures"][0]["id"], "kind": "diagram",
              "reason": "two boxes", "edges": [],
              "nodes": [{"id": "a", "label": "Order Planner"},
                        {"id": "b", "label": "Warehouse Broker"}]}])
    decide(store, job1, lambda: FakeJev(
        lambda _s, q, _id: _choice_answer(HOLDS, list(q["criteria"]))))

    job2, _ = extract("in2", None)
    assert pending_pictures(store, job2)["pictures"] == []

    job3, third = extract("in3", publish_content("20260716T120000Z-9abcdef0", PERSON))
    assert third["reused_from_reference"] == 0
    assert pending_pictures(store, job3)["pictures"] == []


@pytest.mark.parametrize("command", ["decide", "diagrams"])
def test_later_reference_overrides_only_a_lower_ranked_held_picture(tmp_path, command):
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    sha = hashlib.sha256(img).hexdigest()

    def publish_content(job_name: str, actor: str) -> Path:
        decision = Decision.new("d-0001", PICTURE, ["old.docx"], {
            DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
        })
        decision.fingerprints = fp.picture_fingerprints(sha, fp.picture_dhash(img))
        answer = decision.person_answers if actor == PERSON else decision.claude_answers
        answer(CONTENT_CHOICE, "it holds the interface list")
        directory = tmp_path / "pub" / job_name
        directory.mkdir(parents=True)
        (directory / "decisions.jsonl").write_text(
            json.dumps(decision.record()) + "\n", encoding="utf-8")
        return directory

    def held_then_referenced(name: str, local_actor: str, published: Path) -> tuple[Any, str]:
        store = JobStore(tmp_path / f"jobs-{name}")
        Register(store, "acme").keep({
            "sha256": sha, "job": "20260101T000000Z-00000000", "actor": local_actor,
            "reason": "an ornament", "outcome": "decoration",
        })
        b.write(tmp_path / name / "design.png", img)
        job = str(scan_folder(tmp_path / name, store)["job"])
        first = extract_diagrams(store, job, namespace="acme")
        assert first["pictures"]["outcomes"]["decoration"] == 1
        if command == "decide":
            reused = decide(store, job, _never_jev, reference=published)["run"]["reused"]
        else:
            reused = extract_diagrams(
                store, job, namespace="acme", reference=published)["reused_from_reference"]
        assert reused == (1 if local_actor == JEV else 0)
        return store, job

    # A published person correction beats the local Jev answer.
    store, job = held_then_referenced(
        "corrected", JEV, publish_content("20260715T120000Z-12345678", PERSON))
    (dec,) = store.load(job).decisions
    assert (dec.choice, dec.actor) == (CONTENT_CHOICE, PERSON)
    (entry,) = DiagramState(store.directory / job).ledger()
    assert entry["state"] != "left out"
    assert entry["reused"]["source_job_id"] == "20260715T120000Z-12345678"
    assert len(pending_pictures(store, job)["pictures"]) == 1

    # A lower-ranked published answer leaves the local person answer in place.
    store, job = held_then_referenced(
        "kept", PERSON, publish_content("20260716T120000Z-9abcdef0", CLAUDE))
    assert not store.load(job).decisions
    (entry,) = DiagramState(store.directory / job).ledger()
    assert entry["state"] == "left out"


@pytest.mark.parametrize("command", ["decide", "diagrams"])
def test_reference_adds_no_decision_where_a_code_rule_already_answers(tmp_path, command):
    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), "navy").save(buffer, "PNG")
    tiny = buffer.getvalue()
    sha = hashlib.sha256(tiny).hexdigest()
    transcription = {
        "sha256": sha, "number": 1, "kind": "diagram", "reason": "one box",
        "nodes": [{"id": "a", "label": "Order Planner"}], "edges": [], "rows": [],
        "labels": [], "checked": [1, 1], "masked": [],
    }
    checked = {"state": "confirmed", "actor": CODE, "why": "found in the files"}

    def run(name: str, held: dict[str, Any], published_choice: str) -> tuple[int, Any, str]:
        decision = Decision.new("d-0001", PICTURE, ["old.docx"], {
            DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
        })
        decision.fingerprints = fp.picture_fingerprints(sha, fp.picture_dhash(tiny))
        decision.person_answers(published_choice, "a person looked")
        published = tmp_path / "pub" / name
        published.mkdir(parents=True)
        (published / "decisions.jsonl").write_text(
            json.dumps(decision.record()) + "\n", encoding="utf-8")

        store = JobStore(tmp_path / f"jobs-{name}")
        Register(store, "acme").keep({
            "sha256": sha, "job": "20260101T000000Z-00000000", "reason": "seen before", **held,
        })
        b.write(tmp_path / name / "icon.png", tiny)
        job = str(scan_folder(tmp_path / name, store)["job"])
        extract_diagrams(store, job, namespace="acme")
        if command == "decide":
            reused = decide(store, job, _never_jev, reference=published)["run"]["reused"]
        else:
            reused = extract_diagrams(
                store, job, namespace="acme", reference=published)["reused_from_reference"]
        return reused, store, job

    # The code rule leaves the picture out whatever is published, so nothing is reused.
    reused, store, job = run("ornament", {"actor": CODE, "outcome": "decoration"}, CONTENT_CHOICE)
    assert reused == 0
    assert not store.load(job).decisions
    (entry,) = DiagramState(store.directory / job).ledger()
    assert entry["state"] == "left out"

    # A published answer that agrees with the cached one changes nothing either.
    reused, store, job = run("agreed", {"actor": CODE, "outcome": "decoration"}, DECORATION_CHOICE)
    assert reused == 0
    assert not store.load(job).decisions

    # A person's decoration still cancels a lower-ranked local transcription of such a picture.
    reused, store, job = run("transcript", {
        "actor": CLAUDE, "outcome": TRANSCRIPT, "transcription": transcription,
        "review": checked, "reviews": {"n1": checked},
    }, DECORATION_CHOICE)
    assert reused == 1
    (entry,) = DiagramState(store.directory / job).ledger()
    assert entry["state"] == "left out"


@pytest.mark.parametrize("command", ["decide", "diagrams"])
@pytest.mark.parametrize(("answer", "state", "expected_reused"), [
    (CONTENT_CHOICE, "recorded", 1),
    (DECORATION_CHOICE, "left out", 0),
])
def test_only_a_published_correction_replaces_a_held_decoration_on_a_drawing_preview(
        tmp_path, command, answer, state, expected_reused):
    from tests.ingest import slidebuild as sl
    from tests.ingest import visiobuild as v

    shown = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    sha = hashlib.sha256(shown).hexdigest()
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget"))]).read_bytes()
    sl.deck(tmp_path / "in" / "Widget Flow v1.0.pptx", [sl.ole(2, "ole1", "prev")],
            media={"prev": shown}, embedded={"ole1": drawing})

    correction = Decision.new("d-0001", PICTURE, ["old.docx"], {
        DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
    })
    correction.fingerprints = fp.picture_fingerprints(sha, fp.picture_dhash(shown))
    correction.person_answers(answer, "a person looked")
    published = tmp_path / "pub" / "20260715T120000Z-12345678"
    published.mkdir(parents=True)
    (published / "decisions.jsonl").write_text(
        json.dumps(correction.record()) + "\n", encoding="utf-8")

    store = JobStore(tmp_path / "jobs")
    Register(store, "acme").keep({
        "sha256": sha, "job": "20260101T000000Z-00000000", "actor": JEV,
        "reason": "an ornament", "outcome": "decoration",
    })
    job = str(scan_folder(tmp_path / "in", store)["job"])
    first = extract_diagrams(store, job, namespace="acme")
    assert first["pictures"]["outcomes"] == {"decoration": 1}

    if command == "decide":
        reused = decide(store, job, _never_jev, reference=published)["run"]["reused"]
    else:
        reused = extract_diagrams(
            store, job, namespace="acme", reference=published)["reused_from_reference"]

    assert reused == expected_reused
    ledger = DiagramState(store.directory / job).ledger()
    (picture,) = [e for e in ledger if e["kind"] == "picture"]
    assert picture["state"] == state
    decisions = [d for d in store.load(job).decisions if d.kind == PICTURE]
    assert [d.reused["original_actor"] for d in decisions] == [PERSON] * expected_reused


def test_local_picture_register_remains_backwards_compatible_without_reference(tmp_path):
    store = JobStore(tmp_path / "jobs")
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    in1 = tmp_path / "in1"
    b.write(in1 / "logo.png", img)
    job1 = str(scan_folder(in1, store)["job"])
    extract_diagrams(store, job1, namespace="acme")
    pic_id = pending_pictures(store, job1)["pictures"][0]["id"]
    reader = DoclingReader(None, LocalDocling(version=lambda: None))
    transcribe_pictures(store, job1, reader, [
        {"id": pic_id, "kind": DECORATION_CHOICE, "reason": "decorative logo"},
    ])
    assert Register(store, "acme").find(hashlib.sha256(img).hexdigest()) is not None

    # Job 2 in same store WITHOUT --reference still reuses local Register.
    in2 = tmp_path / "in2"
    b.write(in2 / "logo-copy.png", img)
    job2 = str(scan_folder(in2, store)["job"])
    out = extract_diagrams(store, job2, namespace="acme")
    assert "reused_from_reference" not in out
    assert out["pictures"]["outcomes"]["decoration"] == 1


def test_exact_local_picture_register_beats_higher_authority_perceptual_match(tmp_path):
    store = JobStore(tmp_path / "jobs")
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    in1 = tmp_path / "in1"
    b.write(in1 / "logo.png", img)
    job1 = str(scan_folder(in1, store)["job"])
    extract_diagrams(store, job1, namespace="acme")
    pic_id = pending_pictures(store, job1)["pictures"][0]["id"]
    reader = DoclingReader(None, LocalDocling(version=lambda: None))
    transcribe_pictures(store, job1, reader, [
        {"id": pic_id, "kind": DECORATION_CHOICE, "reason": "decorative logo"},
    ])

    other_picture_ref = ReferenceIndex([
        ReferenceEntry(
            kind=PICTURE,
            fingerprints={"exact": "0" * 64, "perceptual": fp.picture_dhash(img)},
            choice=CONTENT_CHOICE, actor=PERSON, authority_rank=4,
            source_job_id="job-other", source_decision_id="d-0001",
            recorded_at="2026-08-10T00:00:00+00:00",
        ),
    ])
    in2 = tmp_path / "in2"
    b.write(in2 / "logo-copy.png", img)
    job2 = str(scan_folder(in2, store)["job"])
    out = extract_diagrams(store, job2, namespace="acme", reference=other_picture_ref)
    assert out["reused_from_reference"] == 0
    assert out["pictures"]["outcomes"]["decoration"] == 1


# -- 5. End-to-end reuse: boilerplate passages, near-match, and restore cancellation --------------

def test_bloat_remove_needs_exact_match_and_no_replay_survives_a_restore(tmp_path):
    from hive.ingest.bloat.clean import clean

    store = JobStore(tmp_path / "jobs")
    job1 = _extract_doc_with_passage(store, tmp_path / "in1", "doc1.pdf", LEGAL_V1)

    # Simulate an authoritative person-settled bloat=remove decision in job1.
    keeps = lambda: FakeJev(lambda _s, _q, _id: {"type": "noul", "noul": 0.96})
    decide(store, job1, keeps)
    bloat_dec = next(d for d in store.load(job1).decisions if d.kind == BLOAT)
    bloat_dec.person_answers(REMOVE, "verified confidentiality footer")
    store.save_decision(job1, bloat_dec)

    ref_remove = tmp_path / "ref-remove.json"
    build_reference([store.directory / job1 / "decisions.jsonl"], ref_remove)

    # A near match (year 2025 instead of 2024) must not remove what nobody judged.
    near_job = _extract_doc_with_passage(store, tmp_path / "near", "near.pdf", LEGAL_V2_NEAR)
    near_summary = decide(store, near_job, keeps, reference=ref_remove)
    assert near_summary["run"]["reused"] == 0
    near_dec = next(d for d in store.load(near_job).decisions if d.kind == BLOAT)
    assert near_dec.choice == KEEP and not near_dec.reused

    # The person restores the element in job1.
    clean(store.load(job1))
    restore(store, job1, bloat_dec.elements[0], "actually carries real SLA terms")

    # A later job, still on the stale index, replays the removal on the exact passage.
    job2 = _extract_doc_with_passage(store, tmp_path / "in2", "doc2.pdf", LEGAL_V1)
    summary2 = decide(store, job2, _never_jev, reference=ref_remove)
    assert summary2["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 1}
    assert summary2["ladder"]["reused"]["match_kinds"]["exact"] == 1
    reused_dec = next(d for d in store.load(job2).decisions if d.kind == BLOAT)
    assert reused_dec.choice == REMOVE and reused_dec.actor == PERSON
    assert reused_dec.reused["source_job_id"] == job1
    records2 = Records(store.directory / job2)
    elems2 = [e for v in records2.all() for e in records2.elements(v)]
    removed_elem = next(e for e in elems2 if e["state"] == "left out" and e.get("reused"))
    assert removed_elem["reused"]["match_kind"] == MATCH_EXACT
    assert coverage(store, job2)["bloat"]["removed"] >= 1

    # Publishing that replay does not bring the corrected removal back.
    published = [store.directory / j / "decisions.jsonl" for j in (job1, job2)]
    ref_restored = tmp_path / "ref-restored.json"
    build_reference(published, ref_restored)
    job3 = _extract_doc_with_passage(store, tmp_path / "in3", "doc3.pdf", LEGAL_V2_NEAR)
    summary3 = decide(store, job3, _never_jev, reference=ref_restored)
    assert summary3["run"]["reused"] == 1
    dec3 = next(d for d in store.load(job3).decisions if d.kind == BLOAT)
    assert dec3.choice == KEEP and dec3.actor == PERSON
    assert dec3.reused["match_kind"] == MATCH_NEAR
    assert dec3.reused["source_job_id"] == job1

    # A near-matched answer is not published as an answer of its own, so it cannot drift on.
    onward = load_reference(store.directory / job3 / "decisions.jsonl")
    assert onward is not None and not onward.entries

    # A person's restore of a reused removal is first-hand and is published.
    restore(store, job2, removed_elem["id"], "keep the confidentiality terms")
    corrected = load_reference(store.directory / job2 / "decisions.jsonl")
    assert corrected is not None
    (kept,) = corrected.entries
    assert (kept.choice, kept.actor, kept.source_job_id) == (KEEP, PERSON, job2)


def test_person_answer_given_after_a_reuse_is_published_as_first_hand(tmp_path):
    exact = "d" * 64
    origin = ReferenceIndex([
        ReferenceEntry(
            kind=PICTURE, fingerprints={"exact": exact}, choice=CONTENT_CHOICE, actor=CLAUDE,
            authority_rank=3, source_job_id="job-origin", source_decision_id="d-0001",
        ),
    ])
    match = origin.lookup(PICTURE, {"exact": exact})
    assert match is not None
    decision = Decision.new("d-0001", PICTURE, ["a.png"], {
        DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
    })
    decision.fingerprints = {"exact": exact}
    decision.settle_from_reference(match)
    decision.claude_disputes(DECORATION_CHOICE, "only an ornament")
    decision.person_answers(DECORATION_CHOICE, "an ornament")

    published = tmp_path / "20260801T000000Z-0badcafe"
    published.mkdir()
    (published / "decisions.jsonl").write_text(
        json.dumps(decision.record()) + "\n", encoding="utf-8")
    later = load_reference(published)
    assert later is not None
    hit = later.lookup(PICTURE, {"exact": exact})
    assert hit is not None
    assert hit.entry.actor == PERSON and hit.entry.choice == DECORATION_CHOICE
    assert hit.entry.source_job_id == "20260801T000000Z-0badcafe"


# -- 6. End-to-end reuse: sheet questions (header-row / title-row) --------------------------------

def test_sheet_question_reuse_skips_jev(tmp_path):
    store = JobStore(tmp_path / "jobs")
    # Build a spreadsheet with an ambiguous header row (shape-only, no known column names).
    rows = [
        ["Alpha", "Beta", "Gamma"],
        ["a1", "b1", "c1"],
        ["a2", "b2", "c2"],
        ["a3", "b3", "c3"],
    ]
    in1 = tmp_path / "in1"
    x.save(in1 / "sheet1.xlsx", {"Data": x.worksheet(x.data(rows))})
    job1 = str(scan_folder(in1, store)["job"])
    jev1 = FakeJev(lambda _s, q, _id: _choice_answer(
        "table" if "table" in q["criteria"] else "columns",
        list(q["criteria"]), 0.96,
    ))
    decide(store, job1, lambda: jev1)
    extract_sheets(store, job1, namespace="acme")
    decide(store, job1, lambda: jev1)
    sheet_decs1 = [d for d in store.load(job1).decisions if d.kind in (HEADER_ROW, TITLE_ROW)]
    assert len(sheet_decs1) >= 1

    ref_path = tmp_path / "sheet-ref.json"
    build_reference([store.directory / job1 / "decisions.jsonl"], ref_path)

    # Job 2 with renamed workbook holding identical sheet content -> both handler and sheet
    # questions settle from reference with zero Jev calls.
    in2 = tmp_path / "in2"
    x.save(in2 / "sheet2-renamed.xlsx", {"Data": x.worksheet(x.data(rows))})
    job2 = str(scan_folder(in2, store)["job"])
    decide(store, job2, _never_jev, reference=ref_path)
    extract_sheets(store, job2, namespace="acme")
    summary2 = decide(store, job2, _never_jev, reference=ref_path)
    assert summary2["run"]["jev_asked"] == 0
    assert summary2["run"]["reused"] >= 1
    sheet_decs2 = [d for d in store.load(job2).decisions if d.kind in (HEADER_ROW, TITLE_ROW)]
    assert sheet_decs2 and all(d.reused["match_kind"] == MATCH_EXACT for d in sheet_decs2)


# -- 7. End-to-end reuse: placement decisions -----------------------------------------------------

def test_placement_reuse_across_reversioned_record_skips_jev(tmp_path):
    corpus_root = cb.corpus(tmp_path / "corpus")
    store = JobStore(tmp_path / "jobs")
    job1 = cb.table_record(store, tmp_path / "in1", [cb.VENDOR], name="Widget Interfaces v1.0.pdf")
    jev1 = FakeJev(lambda _s, q, _id: _choice_answer(cb.VENDOR_CARD, list(q["criteria"]), 0.96))
    place_record(store, job1, str(corpus_root), "acme", [cb.row(1)], lambda: jev1)
    assert len(jev1.asked) == 1

    ref_path = tmp_path / "placement-ref.json"
    build_reference([store.directory / job1 / "decisions.jsonl"], ref_path)

    # Re-versioned document (v2.0) with identical row content -> reuses placement without Jev.
    job2 = cb.table_record(store, tmp_path / "in2", [cb.VENDOR], name="Widget Interfaces v2.0.pdf")
    summary2 = place_record(
        store, job2, str(corpus_root), "acme",
        ["acme/doc/widget-interfaces@v2.0#t1.r1"], _never_jev, reference=ref_path,
    )
    assert summary2["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 1}
    placed_rows = cb.placements(store, job2)
    row_entry = placed_rows["acme/doc/widget-interfaces@v2.0#t1.r1"]
    assert row_entry["target"] == cb.VENDOR_CARD
    assert row_entry["actor"] == JEV
    assert row_entry["reused"]["source_job_id"] == job1
    assert row_entry["reused"]["model"] == MODEL
    assert row_entry["reused"]["confidence"] == 0.96
    assert row_entry["reused"]["match_kind"] == MATCH_EXACT


# -- 8. CLI and MCP integration -------------------------------------------------------------------

def test_cli_build_reference_and_decide_with_reference(tmp_path, capsys):
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]
    in1 = tmp_path / "in1"
    b.excel(in1 / "old.xls", None)
    assert cli_main([*jobs, "scan", str(in1)]) == 0
    job1 = json.loads(capsys.readouterr().out)["job"]
    assert cli_main([*jobs, "decide", job1]) == 0
    capsys.readouterr()
    assert cli_main([*jobs, "pending", job1]) == 0
    dec_id = json.loads(capsys.readouterr().out)["decisions"][0]["id"]
    assert cli_main([*jobs, "answer", job1, dec_id, "table", "--reason", "tracking workbook"]) == 0
    capsys.readouterr()

    ref_out = tmp_path / "ref.json"
    assert cli_main([
        *jobs, "build-reference", str(tmp_path / "jobs" / job1 / "decisions.jsonl"),
        "--out", str(ref_out),
    ]) == 0
    built = json.loads(capsys.readouterr().out)
    assert built["counts"]["active"] == 1

    # Job 2 with same .xls file -> settled immediately from reference, nothing waiting for Claude!
    in2 = tmp_path / "in2"
    b.excel(in2 / "old-copy.xls", None)
    assert cli_main([*jobs, "scan", str(in2)]) == 0
    job2 = json.loads(capsys.readouterr().out)["job"]
    assert cli_main([*jobs, "decide", job2, "--reference", str(ref_out)]) == 0
    decided2 = json.loads(capsys.readouterr().out)
    assert decided2["run"]["reused"] == 1
    assert decided2["ladder"]["waiting_for_claude"] == 0
    assert decided2["decided_by"]["claude"] == 1

    # Missing reference path fails cleanly with nonzero exit code.
    assert cli_main([*jobs, "decide", job2, "--reference", str(tmp_path / "missing.json")]) == 1
    assert "does not exist" in capsys.readouterr().err


def test_mcp_decide_and_extract_diagrams_accept_reference_and_refuse_relative(tmp_path):
    store = JobStore(tmp_path / "jobs")
    in1 = tmp_path / "in1"
    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    b.write(in1 / "old.xls", b"")
    b.excel(in1 / "old.xls", None)
    b.write(in1 / "banner.png", img)
    job1 = str(scan_folder(in1, store)["job"])
    decide(store, job1, _never_jev)
    pending = queues.pending(store, job1)["decisions"]
    queues.answer(store, job1, [{"id": pending[0]["id"], "choice": "table", "reason": "tracker"}])
    extract_diagrams(store, job1, namespace="acme")
    pic = pending_pictures(store, job1)["pictures"][0]
    transcribe_pictures(
        store, job1, DoclingReader(None, LocalDocling(version=lambda: None)),
        [{"id": pic["id"], "kind": DECORATION_CHOICE, "reason": "logo banner"}],
    )
    ref_file = tmp_path / "ref.json"
    build_reference([store.directory / job1 / "decisions.jsonl"], ref_file)

    in2 = tmp_path / "in2"
    b.excel(in2 / "copy.xls", None)
    b.write(in2 / "banner-copy.png", img)

    async def run_mcp() -> list[Any]:
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "hive.ingest.cli", "--jobs-dir", str(tmp_path / "jobs-mcp"), "serve"],
        )
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            scanned = json.loads(
                (await session.call_tool("scan_folder", {"path": str(in2)})).content[0].text
            )
            job2 = scanned["job"]
            rel_err = await session.call_tool(
                "decide", {"job": job2, "reference": "relative/ref.json"}
            )
            decided = json.loads(
                (await session.call_tool(
                    "decide", {"job": job2, "reference": str(ref_file)}
                )).content[0].text
            )
            diagrams = json.loads(
                (await session.call_tool(
                    "extract_diagrams",
                    {"job": job2, "namespace": "acme", "reference": str(ref_file)},
                )).content[0].text
            )
            return [rel_err, decided, diagrams]

    rel_err, decided, diagrams = anyio.run(run_mcp)
    assert rel_err.is_error and "absolute" in rel_err.content[0].text
    assert decided["run"]["reused"] == 1
    assert decided["ladder"]["waiting_for_claude"] == 0
    assert diagrams["reused_from_reference"] == 1
    assert diagrams["pictures"]["outcomes"]["decoration"] == 1


@pytest.mark.parametrize("command", ["decide", "build-reference"])
@pytest.mark.parametrize("as_corpus", [False, True])
def test_cli_refuses_non_utf8_reference_naming_the_file(tmp_path, capsys, command, as_corpus):
    jobs = ["--jobs-dir", str(tmp_path / "jobs")]
    b.excel(tmp_path / "in" / "old.xls", None)
    assert cli_main([*jobs, "scan", str(tmp_path / "in")]) == 0
    job = json.loads(capsys.readouterr().out)["job"]

    bad = tmp_path / "corpus" / "ingest-runs" / "a" / "decisions.jsonl"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b'{"id": "caf\xe9"}\n')
    source = str(tmp_path / "corpus" if as_corpus else bad)
    out = tmp_path / "ref.json"
    argv = (["decide", job, "--reference", source] if command == "decide"
            else ["build-reference", source, "--out", str(out)])

    assert cli_main([*jobs, *argv]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ") and str(bad) in err
    assert not out.exists()


def test_load_reference_refuses_empty_and_missing_paths(tmp_path):
    with pytest.raises(ReferenceError):
        load_reference("")
    with pytest.raises(ReferenceError):
        load_reference(tmp_path / "does-not-exist")
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    with pytest.raises(ReferenceError):
        load_reference(empty_dir)


def test_diagram_edge_reuse_and_incremental_index_merge(tmp_path):
    from tests.ingest import slidebuild as sl

    store1 = JobStore(tmp_path / "jobs-1")
    in1 = tmp_path / "in1"
    sl.deck(in1 / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    job1 = str(scan_folder(in1, store1)["job"])
    extract_diagrams(store1, job1, namespace="acme")
    jev1 = FakeJev(lambda _s, q, _id: _choice_answer(HOLDS, list(q["criteria"]), 0.96))
    decide(store1, job1, lambda: jev1)
    edge_decs1 = [d for d in store1.load(job1).decisions if d.kind == EDGE]
    assert len(edge_decs1) == 4 and all(d.choice == HOLDS for d in edge_decs1)

    ref1 = tmp_path / "ref1.json"
    build_reference([store1.directory / job1 / "decisions.jsonl"], ref1)

    # Second run with renamed presentation -> all 4 geometric edges settle from reference without Jev.
    store2 = JobStore(tmp_path / "jobs-2")
    in2 = tmp_path / "in2"
    sl.deck(in2 / "Widget Interfaces v2.0.pptx", [sl.interfaces()])
    job2 = str(scan_folder(in2, store2)["job"])
    extract_diagrams(store2, job2, namespace="acme")
    summary2 = decide(store2, job2, _never_jev, reference=ref1)
    assert summary2["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 4}
    edge_decs2 = [d for d in store2.load(job2).decisions if d.kind == EDGE]
    assert len(edge_decs2) == 4
    assert all(d.reused["source_job_id"] == job1 for d in edge_decs2)
    assert all(d.reused["match_kind"] == MATCH_EXACT for d in edge_decs2)

    # Incremental update: merge existing compiled index with a newer person override.
    override_dir = tmp_path / "override-job"
    override_dir.mkdir()
    override_dec = Decision.new("d-0050", EDGE, ["Widget Interfaces v2.0.pptx"],
                                {HOLDS: "h", WRONG: "w"})
    override_dec.fingerprints = dict(edge_decs1[0].fingerprints)
    override_dec.person_answers(WRONG, "connector actually points the other way")
    (override_dir / "decisions.jsonl").write_text(
        json.dumps(override_dec.record()) + "\n", encoding="utf-8"
    )
    ref_merged = tmp_path / "ref-merged.json"
    build_reference([ref1, override_dir / "decisions.jsonl"], ref_merged)
    merged_idx = load_reference(ref_merged)
    assert merged_idx is not None
    hit = merged_idx.lookup(EDGE, edge_decs1[0].fingerprints)
    assert hit is not None
    assert hit.entry.actor == PERSON and hit.entry.choice == WRONG
    assert hit.entry.source_job_id == "override-job"
    assert hit.entry.source_decision_id == "d-0050"


def test_legacy_decisions_jsonl_without_fingerprints_or_ledger_still_reuses(tmp_path):
    """A published decisions.jsonl from before Gap 2 (no `fingerprints` field, no sibling
    ledger.jsonl) still matches in a new run via canonical excerpt fingerprinting."""
    store1 = JobStore(tmp_path / "jobs-1")
    in1 = tmp_path / "in1"
    b.write(in1 / "alpha.csv", "Code,Title,Owner\nA1,Widget,Team\n")
    job1 = str(scan_folder(in1, store1)["job"])
    jev1 = FakeJev(lambda _s, q, _id: _choice_answer("table", list(q["criteria"]), 0.96))
    decide(store1, job1, lambda: jev1)

    # Strip `fingerprints` and copy ONLY decisions.jsonl to a standalone published folder.
    published = tmp_path / "corpus" / "ingest-runs" / "acme" / "20260701T000000Z-deadbeef"
    published.mkdir(parents=True)
    raw_lines = (store1.directory / job1 / "decisions.jsonl").read_text(encoding="ascii").splitlines()
    stripped = []
    for line in raw_lines:
        obj = json.loads(line)
        obj.pop("fingerprints", None)
        obj.pop("reused", None)
        stripped.append(json.dumps(obj))
    (published / "decisions.jsonl").write_text("\n".join(stripped) + "\n", encoding="utf-8")

    # New run reads published corpus directory directly (no pre-built index).
    store2 = JobStore(tmp_path / "jobs-2")
    in2 = tmp_path / "in2"
    b.write(in2 / "beta.csv", "Code,Title,Owner\nA1,Widget,Team\n")
    job2 = str(scan_folder(in2, store2)["job"])
    summary2 = decide(store2, job2, _never_jev, reference=tmp_path / "corpus")
    assert summary2["run"] == {"jev_asked": 0, "jev_transient_errors": 0, "reused": 1}
    (dec2,) = store2.load(job2).decisions
    assert dec2.choice == "table" and dec2.reused["source_job_id"] == "20260701T000000Z-deadbeef"


def test_decide_reuses_text_evidenced_picture_and_blocks_jev_bloat_remove(tmp_path):
    from tests.ingest import docxbuild as w

    img = _patterned_image((240, 160), fmt="PNG", variant="diagram_a")
    sha = hashlib.sha256(img).hexdigest()
    dhash = fp.picture_dhash(img)
    assert dhash is not None

    # Build a DOCX containing both a text-evidenced picture and a legal boilerplate passage.
    in_dir = tmp_path / "in"
    docx_path = w.docx(
        in_dir / "design.docx",
        w.p("Overview", style="Heading1")
        + w.p("The figure below shows the decorative company seal.")
        + w.p(w.blip("rId1"))
        + w.p(LEGAL_V1),
        media={"rId1": img},
    )
    doc = Doc()
    doc.heading("Overview")
    doc.text("The figure below shows the decorative company seal.")
    doc.picture(img, (240, 160))
    doc.text(LEGAL_V1)
    docx_bytes = docx_path.read_bytes()

    store = JobStore(tmp_path / "jobs")
    with serving(FakeServe(lambda data: {docx_bytes: doc.json()}[data], pending_polls=0)) as srv:
        reader = DoclingReader(DoclingServe(srv.url), LocalDocling(version=lambda: None))
        job = str(scan_folder(in_dir, store)["job"])
        extract_documents(store, job, reader, namespace="acme")
    # Run extract_diagrams WITHOUT reference so the picture waits for decide.
    extract_diagrams(store, job, namespace="acme")

    # Published decisions.jsonl holds:
    # 1) a Claude picture=decoration decision (safe to reuse)
    # 2) an old Jev bloat=remove decision (FORBIDDEN alone - must NOT be reused!)
    pub_dir = tmp_path / "pub" / "20260715T120000Z-12345678"
    pub_dir.mkdir(parents=True)
    pic_dec = Decision.new("d-0001", PICTURE, ["old.docx"], {
        DECORATION_CHOICE: "d", CONTENT_CHOICE: "c",
    })
    pic_dec.ref = sha
    pic_dec.fingerprints = fp.picture_fingerprints(sha, dhash)
    pic_dec.claude_answers(DECORATION_CHOICE, "company seal")

    bad_bloat = Decision.new("d-0002", BLOAT, ["old.docx"], {KEEP: "k", REMOVE: "r"})
    bad_bloat.question = {"document": "old", "section": "Overview", "passage": LEGAL_V1}
    bad_bloat.step(JEV, "decided", answer=REMOVE, model=MODEL, confidence=0.99,
                   probabilities={KEEP: 0.01, REMOVE: 0.99})
    bad_bloat.decide(JEV, REMOVE, "probability 0.99")

    (pub_dir / "decisions.jsonl").write_text(
        json.dumps(pic_dec.record()) + "\n" + json.dumps(bad_bloat.record()) + "\n",
        encoding="utf-8",
    )

    # Now decide with reference: picture settles from reference (no Jev), while bloat does NOT
    # reuse Jev remove and instead asks Jev (which under Gap 3 keep-only settles keep!).
    jev = FakeJev(lambda _s, _q, _id: {"type": "noul", "noul": 0.02})
    summary = decide(store, job, lambda: jev, reference=pub_dir / "decisions.jsonl")

    assert summary["run"]["reused"] == 1
    assert summary["run"]["jev_asked"] == 1
    assert summary["diagrams"]["pictures"]["outcomes"]["decoration"] == 1
    bloat_dec = next(d for d in store.load(job).decisions if d.kind == BLOAT)
    assert bloat_dec.choice == KEEP and not bloat_dec.reused


