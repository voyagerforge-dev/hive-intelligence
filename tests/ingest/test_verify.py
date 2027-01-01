"""Offline unit and integration tests for `hive.ingest.verify`, `verify-cards` CLI, and MCP
`verify_cards`.

All cards, source records, identifiers, and HTTP/ONNX fixtures are synthetic and run 100% offline.
"""
from __future__ import annotations

import contextlib
import json
import sys
import threading
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from hive.ingest import local_ml
from hive.ingest.cli import main
from hive.ingest.jobs import JobStore
from hive.ingest.local_ml import NliVerifier, ResolvedVerifier
from hive.ingest.reader import NliScore, ReaderClient
from hive.ingest.verify import (
    VerifyError,
    check_enum_default_guardrail,
    format_verify_report,
    verify_corpus_cards,
)
from tests.ingest import corpusbuild as c
from tests.ingest.test_server import drive


def _write_doc_record(
    root: Path,
    record: str,
    version: str,
    title: str,
    body: str,
    *,
    rows: list[dict[str, Any]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    extra_sections: list[tuple[str, str]] | None = None,
) -> str:
    """Write a synthetic document record under `root/documents/<name>/<version>/`.

    `extra_sections` adds `(anchor, title)` top-level sections after `overview`; the caller writes
    their headings in `body`.
    """
    cite = f"{record}@{version}"
    name = record.rsplit("/", 1)[-1]
    folder = root / "documents" / name / version
    folder.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "document-record",
        "id": record,
        "version": version,
        "cite": cite,
        "source": {"files": [f"{name}.md"], "sha256": "0" * 64},
        "extracted": "2026-01-01T00:00:00+00:00",
        "sections": [
            {
                "id": "overview",
                "cite": f"{cite}#overview",
                "number": "1",
                "title": title,
                "level": 1,
                "parent": None,
            },
            *(
                {
                    "id": anchor,
                    "cite": f"{cite}#{anchor}",
                    "number": str(number),
                    "title": section_title,
                    "level": 1,
                    "parent": None,
                }
                for number, (anchor, section_title) in enumerate(extra_sections or [], start=2)
            ),
        ],
        "tables": tables or [],
        "figures": [],
        "text_bytes": len(body.encode("utf-8")),
    }
    front = yaml.safe_dump({"type": "document", "id": record, "version": version}, sort_keys=False)
    (folder / "record.yaml").write_text(yaml.safe_dump(header, sort_keys=False), encoding="utf-8")
    (folder / "text.md").write_text(f"---\n{front}---\n\n{body}\n", encoding="utf-8")
    rows_text = "".join(json.dumps(r) + "\n" for r in (rows or []))
    (folder / "rows.jsonl").write_text(rows_text, encoding="utf-8")
    (folder / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class _FakeVerifier:
    """Deterministic in-memory `NliVerifier` for offline testing."""

    def __init__(self, scorer: Callable[[str, str], NliScore], label: str = "fake:nli") -> None:
        self._scorer = scorer
        self.label = label
        self.calls: list[list[tuple[str, str]]] = []

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        batch = list(pairs)
        self.calls.append(batch)
        return [self._scorer(premise, hypothesis) for premise, hypothesis in batch]


@contextlib.contextmanager
def _fake_verify_reader_server(
    *,
    verify_enabled: bool = True,
    verify_busy: bool = False,
    scorer: Callable[[str, str], dict[str, float]] | None = None,
):
    received_pairs: list[list[dict[str, str]]] = []
    received_keys: list[str] = []

    def default_scorer(_premise: str, _hypothesis: str) -> dict[str, float]:
        return {"entailment": 0.92, "neutral": 0.05, "contradiction": 0.03}

    score_fn = scorer or default_scorer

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
            if self.headers.get("X-Api-Key"):
                received_keys.append(self.headers["X-Api-Key"])
            if self.path == "/capabilities":
                self._send_json(
                    200,
                    {
                        "api_version": "1",
                        "features": {
                            "docling": True,
                            "clip": False,
                            "paddleocr_vl": False,
                            "embed": False,
                            "verify": verify_enabled,
                        },
                        "versions": {
                            "docling": "2.156.0",
                            "verify": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
                            if verify_enabled
                            else None,
                        },
                        "device": "cuda:0",
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            if self.headers.get("X-Api-Key"):
                received_keys.append(self.headers["X-Api-Key"])
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/text/verify" and verify_enabled:
                pairs = payload["pairs"]
                received_pairs.append(list(pairs))
                if verify_busy:
                    self._send_json(503, {"detail": "verify needs 850 MiB"})
                    return
                self._send_json(
                    200,
                    {
                        "model": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test",
                        "scores": [
                            score_fn(item["premise"], item["hypothesis"]) for item in pairs
                        ],
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", received_pairs, received_keys
    finally:
        server.shutdown()
        server.server_close()


# -- 1. Deterministic Exact-ID Existence Gate ----------------------------------------------------


def test_exact_id_gate_accepts_grounded_identifiers_and_skips_uncited_cards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/sync-guide",
        "v1",
        "Sync Configuration and Retry_Policy_Table",
        (
            "# Sync Configuration {#overview}\n\n"
            "Set `sync.retry.limit` and `max_retries` before posting to `/api/v1/sync/jobs`.\n"
            "Spaced PDF queue name `SYNC _ EVENTS _ Q` emits code `ERR::4041`.\n"
            "Hook path `Core:Sync:Dispatch:JobRunner` processes batch items.\n"
            "Legacy prefix `pkg.loopPublish` is documented separately.\n"
        ),
        rows=[
            {
                "id": "widgets/doc/sync-guide@v1#t1.r1",
                "table": "t1",
                "fields": {"Column": "batch_window", "Handler": "OrderSyncHandler"},
            }
        ],
        tables=[{"id": "t1", "section": "overview", "columns": ["Column", "Handler"]}],
    )
    c.card(
        root,
        "widgets/sync-guide",
        (
            "Configure `sync.retry.limit`, `max_retries`, and `batch_window` for "
            "`/api/v1/sync/jobs`.\n"
            "Failures emit `ERR::4041` on `SYNC_EVENTS_Q` handled by `JobRunner` and "
            "`OrderSyncHandler`.\n"
            "See source record widgets/doc/sync-guide@v1#overview for details.\n\n"
            "## Related\n\n"
            "- [Other Card](widgets/nonexistent_slug_link.md)\n"
        ),
        title="Sync Guide",
        product="widgets",
        sources=[{"kind": "record", "ref": cite}],
        related=["widgets/other-card"],
        links=[{"kind": "related", "target": "widgets/other-card"}],
    )
    c.card(
        root,
        "widgets/uncited-overview",
        "Overview with no cited records and `UNCHECKED_TOKEN`.",
        title="Uncited Overview",
        product="widgets",
    )

    before = _snapshot_tree(root)
    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_total"] == 2
    assert report["cards_checked"] == 1
    assert report["cards_without_citations"] == 1
    assert report["blocking_count"] == 0
    assert report["warning_count"] == 0
    assert report["findings"] == []
    assert _snapshot_tree(root) == before

    rc = main(["verify-cards", str(root), "--verifier", "none", "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["blocking_count"] == 0


def test_exact_id_gate_blocks_invented_wrong_case_and_prefix_trap_identifiers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/sync-guide",
        "v1",
        "Sync Configuration",
        (
            "# Sync Configuration {#overview}\n\n"
            "The parameter `pkg.loopPublish` and queue `SYNC_EVENTS_Q` control dispatch.\n"
        ),
    )
    c.card(
        root,
        "widgets/bad-card",
        (
            "Enable `pkg.loop` and `INVENTED_QUEUE_99` with `fake_column` on `/api/v1/fake/path`.\n"
            "Wrong casing `Sync_Events_Q` is not case-exact.\n"
        ),
        title="Bad Card",
        product="widgets",
        sources=[cite],
    )

    rc = main(["verify-cards", str(root), "--verifier", "none", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["blocking_count"] == 5
    assert out["counts_by_kind"]["exact_id_missing"] == 5
    missing = {f["identifier"] for f in out["findings"]}
    assert missing == {
        "pkg.loop",
        "INVENTED_QUEUE_99",
        "fake_column",
        "/api/v1/fake/path",
        "Sync_Events_Q",
    }
    for finding in out["findings"]:
        assert finding["severity"] == "block"
        assert finding["kind"] == "exact_id_missing"
        assert finding["card_id"] == "widgets/bad-card"
        assert finding["claim_excerpt"]
        assert finding["cited_records"] == [cite]


# -- 2. 3-Class NLI Contradiction, Grounded & Unverified Claims ----------------------------------


def test_three_class_nli_blocks_high_contradiction_and_accepts_grounded(
    tmp_path: Path,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/timeouts",
        "v1",
        "Timeout Rules",
        (
            "# Timeout Rules {#overview}\n\n"
            "The worker request timeout is 30 seconds.\n"
            "Retries use exponential backoff starting at 2 seconds.\n"
        ),
    )
    c.card(
        root,
        "widgets/timeouts",
        (
            "- The worker request timeout is 30 seconds.\n"
            "- The worker request timeout is 120 seconds.\n"
            "- Operators can tune worker thread priority in the admin dashboard.\n"
        ),
        title="Timeouts",
        product="widgets",
        sources=[cite],
    )

    def scorer(_premise: str, hypothesis: str) -> NliScore:
        if "120 seconds" in hypothesis:
            return NliScore(entailment=0.04, not_entailment=0.96, neutral=0.06, contradiction=0.90)
        if "thread priority" in hypothesis:
            return NliScore(entailment=0.30, not_entailment=0.70, neutral=0.60, contradiction=0.10)
        return NliScore(entailment=0.95, not_entailment=0.05, neutral=0.04, contradiction=0.01)

    fake = _FakeVerifier(scorer, label="reader:DeBERTa-v3-base")
    assert isinstance(fake, NliVerifier)
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )

    assert report["verifier"] == "reader:DeBERTa-v3-base"
    assert report["blocking_count"] == 1
    assert report["counts_by_kind"]["nli_contradiction"] == 1
    assert report["warning_count"] == 0
    assert report["counts_by_kind"]["dropped_caveat"] == 0

    block = next(f for f in report["findings"] if f["severity"] == "block")
    assert block["kind"] == "nli_contradiction"
    assert "partial_sources" not in block
    assert "120 seconds" in block["claim_excerpt"]
    assert block["scores"]["contradiction"] == 0.90
    assert block["backend_type"] == "3-class"

    assert [f["kind"] for f in report["findings"]] == ["nli_contradiction"]
    assert len(fake.calls) == 1  # Batched in a single verifier call.


# -- 3. Binary NLI Backend Safety (Never Mislabels not_entailment as Contradiction) --------------


def test_binary_nli_never_emits_blocking_contradiction(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/retries",
        "v1",
        "Retry Policy",
        "# Retry Policy {#overview}\n\nRequests retry up to three times before failing.\n",
    )
    c.card(
        root,
        "widgets/retries",
        (
            "- Requests retry up to three times before failing.\n"
            "- Requests never retry on transient network failures.\n"
        ),
        title="Retries",
        product="widgets",
        sources=[cite],
    )

    def binary_scorer(_premise: str, hypothesis: str) -> NliScore:
        if "never retry" in hypothesis:
            # Binary model returns neutral=None, contradiction=None, high not_entailment.
            return NliScore(entailment=0.01, not_entailment=0.99, neutral=None, contradiction=None)
        return NliScore(entailment=0.92, not_entailment=0.08, neutral=None, contradiction=None)

    fake = _FakeVerifier(binary_scorer, label="local-ml:DeBERTa-v3-xsmall-binary")
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="local-ml",
    )

    assert report["blocking_count"] == 0
    assert report["counts_by_kind"]["nli_contradiction"] == 0
    assert report["counts_by_kind"]["nli_not_entailed"] == 1
    warn = next(f for f in report["findings"] if f["kind"] == "nli_not_entailed")
    assert warn["severity"] == "warn"
    assert warn["backend_type"] == "binary"
    assert warn["scores"]["contradiction"] is None


# -- 4. Direction B: Dropped-Caveat Audit (3-Class & Binary, Never Blocking) ---------------------


@pytest.mark.parametrize(
    ("is_binary", "low_ent", "high_ent"),
    [
        (False, 0.40, 0.90),
        (True, 0.25, 0.80),
    ],
)
def test_dropped_caveat_detection_warns_without_blocking(
    tmp_path: Path,
    is_binary: bool,
    low_ent: float,
    high_ent: float,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/cache",
        "v1",
        "Cache Behavior",
        (
            "# Cache Behavior {#overview}\n\n"
            "The cache stores responses in memory for fast reads.\n"
            "Warning: cached entries cannot be shared across tenants unless tenant isolation "
            "keys are enabled.\n"
            "The maximum cache entry size is 4 MB.\n"
        ),
    )
    c.card(
        root,
        "widgets/cache",
        (
            "The cache stores responses in memory for fast reads. "
            "The maximum cache entry size is 4 MB.\n"
        ),
        title="Cache",
        product="widgets",
        sources=[cite],
    )

    def scorer(_premise: str, hypothesis: str) -> NliScore:
        if "cannot be shared across tenants" in hypothesis:
            if is_binary:
                return NliScore(entailment=low_ent, not_entailment=1.0 - low_ent)
            return NliScore(
                entailment=low_ent,
                not_entailment=1.0 - low_ent,
                neutral=1.0 - low_ent - 0.05,
                contradiction=0.05,
            )
        if is_binary:
            return NliScore(entailment=high_ent, not_entailment=1.0 - high_ent)
        return NliScore(
            entailment=high_ent,
            not_entailment=1.0 - high_ent,
            neutral=1.0 - high_ent - 0.01,
            contradiction=0.01,
        )

    fake = _FakeVerifier(scorer, label="local-ml:binary" if is_binary else "reader:3class")
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="local-ml" if is_binary else "reader",
    )

    assert report["blocking_count"] == 0
    assert report["counts_by_kind"]["dropped_caveat"] == 1
    caveat_finding = next(f for f in report["findings"] if f["kind"] == "dropped_caveat")
    assert caveat_finding["severity"] == "warn"
    assert caveat_finding["source_record"] == cite
    assert "cannot be shared across tenants" in caveat_finding["caveat"]
    assert caveat_finding["backend_type"] == ("binary" if is_binary else "3-class")


def test_caveat_audit_and_premises_follow_the_cited_anchor(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/cache",
        "v1",
        "Cache Behavior",
        (
            "# Cache Behavior {#overview}\n\n"
            "Warning: overview entries cannot be evicted while a reader holds the lock.\n\n"
            "# Cache Limits {#limits}\n\n"
            "Warning: limits entries cannot exceed four megabytes unless compression is enabled.\n"
        ),
        extra_sections=[("limits", "Cache Limits")],
    )

    def audit(ref: str) -> tuple[dict[str, Any], _FakeVerifier]:
        card_id = f"widgets/cache-{ref.rpartition('#')[2] or 'whole'}"
        c.card(
            root,
            card_id,
            "The cache stores responses in memory for fast reads.\n",
            title="Cache",
            product="widgets",
            sources=[ref],
        )
        fake = _FakeVerifier(
            lambda _p, _h: NliScore(
                entailment=0.1,
                not_entailment=0.9,
                neutral=0.85,
                contradiction=0.05,
            ),
            label="reader:3class",
        )
        report = verify_corpus_cards(
            root,
            cards=[card_id],
            resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
            verifier_mode="reader",
        )
        return report, fake

    def dropped(report: dict[str, Any]) -> list[str]:
        return [f["caveat"] for f in report["findings"] if f["kind"] == "dropped_caveat"]

    report, fake = audit(f"{cite}#limits")
    assert report["cards_checked"] == 1
    assert len(dropped(report)) == 1
    assert "limits entries cannot exceed" in dropped(report)[0]
    sent = [text for batch in fake.calls for pair in batch for text in pair]
    assert not any("overview entries" in text for text in sent)

    report, _ = audit(f"{cite}#overview")
    assert len(dropped(report)) == 1
    assert "overview entries cannot be evicted" in dropped(report)[0]

    report, _ = audit(cite)
    assert len(dropped(report)) == 2


def test_exact_id_gate_still_blocks_when_the_cited_anchor_does_not_exist(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spec",
        "v1",
        "Spec",
        "# Spec {#overview}\n\nRetries use `max_retries` before failing.\n",
    )
    c.card(
        root,
        "widgets/spec",
        "Configure `max_retries` and `retry_limit_ms`.\n",
        title="Spec",
        product="widgets",
        sources=[f"{cite}#section-9"],
    )

    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 1
    assert report["cards_skipped_unresolved"] == 0
    assert report["counts_by_kind"]["unresolved_citation"] == 1
    blocked = [f for f in report["findings"] if f["kind"] == "exact_id_missing"]
    assert [f["identifier"] for f in blocked] == ["retry_limit_ms"]
    assert report["blocking_count"] == 1


def test_binary_backend_warns_on_dropped_caveat_below_three_quarters(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/cache",
        "v1",
        "Cache Behavior",
        (
            "# Cache Behavior {#overview}\n\n"
            "The cache stores responses in memory for fast reads.\n"
            "Warning: cached entries cannot be shared across tenants unless tenant isolation "
            "keys are enabled.\n"
        ),
    )
    c.card(
        root,
        "widgets/cache",
        "The cache stores responses in memory for fast reads.\n",
        title="Cache",
        product="widgets",
        sources=[cite],
    )

    def scorer(_premise: str, hypothesis: str) -> NliScore:
        entailment = 0.60 if "cannot be shared" in hypothesis else 0.95
        return NliScore(entailment=entailment, not_entailment=1.0 - entailment)

    fake = _FakeVerifier(scorer, label="local-ml:binary")
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="local-ml",
    )
    assert [f["kind"] for f in report["findings"]] == ["dropped_caveat"]
    assert report["findings"][0]["scores"]["entailment"] == 0.60
    assert report["blocking_count"] == 0


# -- 5. Targeted enum_default_check Guardrail ----------------------------------------------------


def test_enum_default_check_catches_swapped_enum_defaults_even_when_nli_entails(tmp_path: Path):
    source_para = (
        "The default value is MODE_RESET, which clears the pending scan queue. "
        "Only MODE_HALT disables input and requires operator acknowledgement."
    )
    # Direct unit test of guardrail helper.
    flagged = check_enum_default_guardrail(
        "By default, MODE_HALT disables input and requires operator acknowledgement.",
        source_para,
    )
    assert len(flagged) == 1
    assert flagged[0][0] == "MODE_HALT"
    assert flagged[0][1] == ["MODE_RESET"]
    assert flagged[0][2] == "default"

    # Accurate claim binding default to MODE_RESET must NOT trigger a false alarm.
    assert check_enum_default_guardrail(
        "The default value is MODE_RESET, which clears the pending scan queue.",
        source_para,
    ) == []
    assert check_enum_default_guardrail(
        "Only MODE_HALT disables input and requires operator acknowledgement.",
        source_para,
    ) == []

    # End-to-end inside verify_corpus_cards even when NLI scores high entailment (0.96).
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/scanner",
        "v1",
        "Scanner Error Mode",
        f"# Scanner Error Mode {{#overview}}\n\n{source_para}\n",
    )
    c.card(
        root,
        "widgets/scanner-swapped",
        "By default, `MODE_HALT` disables input and requires operator acknowledgement.\n",
        title="Scanner Swapped",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/scanner-accurate",
        (
            "The default value is `MODE_RESET`, which clears the pending scan queue. "
            "Only `MODE_HALT` disables input and requires operator acknowledgement.\n"
        ),
        title="Scanner Accurate",
        product="widgets",
        sources=[cite],
    )

    always_entails = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.96, not_entailment=0.04, neutral=0.03, contradiction=0.01),
        label="reader:DeBERTa-v3-base",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=always_entails, label=always_entails.label),
        verifier_mode="reader",
    )

    assert report["blocking_count"] == 0
    enum_findings = [f for f in report["findings"] if f["kind"] == "enum_default_check"]
    assert len(enum_findings) == 1
    assert enum_findings[0]["severity"] == "warn"
    assert enum_findings[0]["card_id"] == "widgets/scanner-swapped"
    assert enum_findings[0]["identifier"] == "MODE_HALT"
    assert enum_findings[0]["sibling_identifiers"] == ["MODE_RESET"]


def test_enum_default_check_works_across_markdown_table_rows(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/modes-table",
        "v1",
        "Mode Table",
        (
            "# Mode Table {#overview}\n\n"
            "| Mode | Default | Behavior |\n"
            "| --- | --- | --- |\n"
            "| MODE_FAST | Yes | Processes items immediately |\n"
            "| MODE_STRICT | No | Runs full schema checks first |\n"
        ),
    )
    c.card(
        root,
        "widgets/modes-bad",
        "`MODE_STRICT` is the default processing mode.\n",
        title="Modes Bad",
        product="widgets",
        sources=[cite],
    )

    always_entails = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.95, not_entailment=0.05, neutral=0.04, contradiction=0.01),
        label="reader:DeBERTa-v3-base",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=always_entails, label=always_entails.label),
        verifier_mode="reader",
    )
    enum_findings = [f for f in report["findings"] if f["kind"] == "enum_default_check"]
    assert len(enum_findings) == 1
    assert enum_findings[0]["identifier"] == "MODE_STRICT"
    assert enum_findings[0]["sibling_identifiers"] == ["MODE_FAST"]


# -- 6. Verifier Resolution, Offline-Safe Auto, Client Isolation, CLI & MCP ----------------------


def test_resolve_verifier_modes_and_offline_safe_auto(monkeypatch: pytest.MonkeyPatch):
    def transport_for(*, verify: bool, status: int = 200) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/capabilities":
                if status != 200:
                    return httpx.Response(status, text="down")
                return httpx.Response(
                    200,
                    json={
                        "api_version": "1",
                        "features": {
                            "docling": True,
                            "clip": False,
                            "paddleocr_vl": False,
                            "embed": False,
                            "verify": verify,
                        },
                        "versions": {
                            "docling": "2.156.0",
                            "verify": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
                            if verify
                            else None,
                        },
                    },
                )
            return httpx.Response(404)

        return httpx.MockTransport(handler)

    reader_yes = ReaderClient("http://reader.invalid", transport=transport_for(verify=True))
    reader_no = ReaderClient("http://reader.invalid", transport=transport_for(verify=False))

    # 1. Explicit `none` skips everything.
    res_none = local_ml.resolve_verifier("none", reader=reader_yes)
    assert res_none.verifier is None and res_none.label == "none"

    # 2. Explicit `reader` succeeds when capable, refuses when missing or incapable.
    res_reader = local_ml.resolve_verifier("reader", reader=reader_yes)
    assert isinstance(res_reader.verifier, local_ml.ReaderNliVerifier)
    with pytest.raises(local_ml.LocalMlUnavailable, match="--reader-url"):
        local_ml.resolve_verifier("reader")
    with pytest.raises(local_ml.LocalMlUnavailable, match="does not advertise the 'verify'"):
        local_ml.resolve_verifier("reader", reader=reader_no)

    # 3. Explicit `local-ml` refuses when extra missing, allows download when installed.
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    with pytest.raises(local_ml.LocalMlUnavailable, match=r"vf-hive\[local-ml\]"):
        local_ml.resolve_verifier("local-ml")

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    res_local = local_ml.resolve_verifier("local-ml")
    assert isinstance(res_local.verifier, local_ml.DebertaXsmallOnnxVerifier)
    assert res_local.verifier.local_files_only is False

    # 4. `auto` uses reader when capable.
    res_auto_reader = local_ml.resolve_verifier("auto", reader=reader_yes)
    assert isinstance(res_auto_reader.verifier, local_ml.ReaderNliVerifier)

    # 5. `auto` NEVER downloads local-ml weights; checks cache with local_files_only=True.
    download_calls: list[dict[str, Any]] = []

    def uncached_download(**kwargs: Any) -> str:
        download_calls.append(kwargs)
        raise OSError("not in local cache")

    monkeypatch.setitem(
        sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=uncached_download)
    )
    res_auto_uncached = local_ml.resolve_verifier("auto", reader=reader_no)
    assert res_auto_uncached.verifier is None
    assert res_auto_uncached.label == "none"
    assert download_calls
    assert all(call["local_files_only"] is True for call in download_calls)

    # 6. `auto` uses cached local-ml when weights ARE cached locally.
    download_calls.clear()

    def cached_download(**kwargs: Any) -> str:
        download_calls.append(kwargs)
        return f"/cache/{kwargs['filename']}"

    monkeypatch.setitem(
        sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=cached_download)
    )
    res_auto_cached = local_ml.resolve_verifier("auto")
    assert isinstance(res_auto_cached.verifier, local_ml.DebertaXsmallOnnxVerifier)
    assert res_auto_cached.verifier.local_files_only is True
    assert all(call["local_files_only"] is True for call in download_calls)

    # 7. Unknown mode is refused.
    with pytest.raises(local_ml.LocalMlError, match="unknown verifier mode"):
        local_ml.resolve_verifier("invalid")


def test_client_cards_respect_isolation_and_prefix_or_card_filters(tmp_path: Path):
    root = tmp_path / "corpus"
    shared_cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/core",
        "v1",
        "Core Spec",
        "# Core Spec {#overview}\n\nShared queue is `SHARED_QUEUE_IN`.\n",
    )
    acme_cite = _write_doc_record(
        root / "clients" / "acme",
        "acme/doc/site-config",
        "v1",
        "Acme Site Config",
        "# Site Config {#overview}\n\nSite override uses `ACME_CUSTOM_HOOK`.\n",
    )
    beta_cite = _write_doc_record(
        root / "clients" / "beta",
        "beta/doc/site-config",
        "v1",
        "Beta Site Config",
        "# Site Config {#overview}\n\nBeta override uses `BETA_ONLY_TOKEN`.\n",
    )

    # Client card citing both shared and its own client record -> clean.
    c.memory(
        root,
        "clients/acme/memory/m01-overrides",
        "Site uses `SHARED_QUEUE_IN` with `ACME_CUSTOM_HOOK`.\n",
        title="Acme Overrides",
        sources=[shared_cite, acme_cite],
    )
    # Shared card attempting to cite a client record -> unresolved (strict trust boundary).
    c.card(
        root,
        "widgets/shared-leak-attempt",
        "Mentions `ACME_CUSTOM_HOOK`.\n",
        title="Shared Leak Attempt",
        product="widgets",
        sources=[acme_cite],
    )
    # Acme card attempting to cite Beta's record -> unresolved (cross-client isolation).
    c.memory(
        root,
        "clients/acme/memory/m02-cross-client",
        "Mentions `BETA_ONLY_TOKEN`.\n",
        title="Cross Client Attempt",
        sources=[beta_cite],
    )

    before = _snapshot_tree(root)

    # Filter to valid client card only -> clean, 0 findings.
    res_one = verify_corpus_cards(
        root, cards=["clients/acme/memory/m01-overrides"], verifier_mode="none"
    )
    assert res_one["cards_checked"] == 1
    assert res_one["blocking_count"] == 0
    assert res_one["warning_count"] == 0

    # Filter by prefix `widgets/` -> sees shared card's unresolved citation (no client leak!).
    res_shared = verify_corpus_cards(root, prefix="widgets/", verifier_mode="none")
    assert res_shared["cards_total"] == 1
    assert res_shared["cards_checked"] == 0
    assert res_shared["cards_skipped_unresolved"] == 1
    assert res_shared["counts_by_kind"]["unresolved_citation"] == 1

    # Filter by prefix `clients/acme/` -> m01 clean, m02 cannot resolve beta's record.
    res_acme = verify_corpus_cards(root, prefix="clients/acme/", verifier_mode="none")
    assert res_acme["cards_total"] == 2
    assert res_acme["cards_checked"] == 1
    assert res_acme["cards_skipped_unresolved"] == 1
    assert res_acme["counts_by_kind"]["unresolved_citation"] == 1

    # Corpus remains 100% untouched.
    assert _snapshot_tree(root) == before


def test_cli_and_mcp_verify_cards_end_to_end_with_reader_fallback_and_records_override(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)

    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    external_records = tmp_path / "ext-records"
    cite = _write_doc_record(
        external_records / "widgets",
        "widgets/doc/limits",
        "v1",
        "Rate Limits",
        (
            "# Rate Limits {#overview}\n\n"
            "The API rate limit is 100 requests per minute on `/api/v1/items/list`.\n"
            "Requests must include header `X_TRACE_ID`.\n"
        ),
    )
    c.card(
        root,
        "widgets/clean-card",
        (
            "The API rate limit is 100 requests per minute on `/api/v1/items/list`.\n"
            "Requests must include header `X_TRACE_ID`.\n"
        ),
        title="Clean Card",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/contradict-card",
        "The API rate limit is 999 requests per minute on `/api/v1/items/list`.\n",
        title="Contradict Card",
        product="widgets",
        sources=[cite],
    )
    api_key_file = tmp_path / "reader.key"
    api_key_file.write_text("secret-key\n", encoding="utf-8")

    before_corpus = _snapshot_tree(root)
    jobs = ["--jobs-dir", str(store.directory)]

    def reader_scorer(_premise: str, hypothesis: str) -> dict[str, float]:
        if "999 requests" in hypothesis:
            return {"entailment": 0.02, "neutral": 0.05, "contradiction": 0.93}
        return {"entailment": 0.94, "neutral": 0.04, "contradiction": 0.02}

    with _fake_verify_reader_server(verify_enabled=True, scorer=reader_scorer) as (
        url,
        received_pairs,
        received_keys,
    ):
        # Clean card via global `--reader-url` + `--reader-api-key-file` + `--records` -> exit 0.
        rc_clean = main([
            *jobs,
            "--reader-url",
            url,
            "--reader-api-key-file",
            str(api_key_file),
            "verify-cards",
            str(root),
            "--records",
            str(external_records),
            "--card",
            "widgets/clean-card",
            "--verifier",
            "auto",
            "--json",
        ])
        assert rc_clean == 0
        clean_out = json.loads(capsys.readouterr().out)
        assert clean_out["blocking_count"] == 0
        assert clean_out["verifier"] == "reader:MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
        assert "secret-key" in received_keys
        assert received_pairs

        # Contradicting card -> exit 1 (both `--json` and plain text mode).
        rc_block = main([
            *jobs,
            "--reader-url",
            url,
            "verify-cards",
            str(root),
            "--records",
            str(external_records),
            "--card",
            "widgets/contradict-card",
            "--verifier",
            "reader",
        ])
        assert rc_block == 1
        plain_out = capsys.readouterr().out
        assert "BLOCK [nli_contradiction]" in plain_out
        assert "1 blocking" in plain_out

        # MCP `verify_cards` mirrors the exact read-only contract.
        _, (mcp_clean, mcp_block, mcp_rel) = drive(
            store.directory,
            [
                (
                    "verify_cards",
                    {
                        "corpus": str(root),
                        "records": str(external_records),
                        "cards": ["widgets/clean-card"],
                        "verifier": "auto",
                    },
                ),
                (
                    "verify_cards",
                    {
                        "corpus": str(root),
                        "records": str(external_records),
                        "cards": ["widgets/contradict-card"],
                        "verifier": "reader",
                    },
                ),
                (
                    "verify_cards",
                    {"corpus": "relative/corpus"},
                ),
            ],
            "--reader-url",
            url,
        )
        assert mcp_clean["blocking_count"] == 0
        assert mcp_clean["verifier"] == clean_out["verifier"]
        assert mcp_block["blocking_count"] == 1
        assert mcp_block["counts_by_kind"]["nli_contradiction"] == 1
        assert "absolute" in mcp_rel

    # Busy reader (HTTP 503): `auto` degrades cleanly to `"verifier": "none"`; explicit `reader` fails.
    with _fake_verify_reader_server(verify_enabled=True, verify_busy=True) as (busy_url, _, _):
        rc_auto_busy = main([
            *jobs,
            "--reader-url",
            busy_url,
            "verify-cards",
            str(root),
            "--records",
            str(external_records),
            "--card",
            "widgets/clean-card",
            "--verifier",
            "auto",
            "--json",
        ])
        assert rc_auto_busy == 0
        busy_out = json.loads(capsys.readouterr().out)
        assert busy_out["verifier"] == "none"
        assert "fell back from reader:" in busy_out["verifier_note"]

        rc_strict_busy = main([
            *jobs,
            "--reader-url",
            busy_url,
            "verify-cards",
            str(root),
            "--records",
            str(external_records),
            "--card",
            "widgets/clean-card",
            "--verifier",
            "reader",
            "--json",
        ])
        assert rc_strict_busy == 1
        assert "503" in capsys.readouterr().err

    # Corpus and jobs directory remain completely untouched.
    assert _snapshot_tree(root) == before_corpus
    assert _snapshot_tree(store.directory) == {}


def test_verify_cards_refuses_bad_paths_and_unknown_card(tmp_path: Path):
    with pytest.raises(VerifyError, match="corpus_root"):
        verify_corpus_cards("")
    with pytest.raises(VerifyError, match="corpus_root"):
        verify_corpus_cards(tmp_path / "missing")

    root = tmp_path / "corpus"
    c.card(root, "widgets/one", "Body text.\n", title="One", product="widgets")

    with pytest.raises(VerifyError, match="--records"):
        verify_corpus_cards(root, records_dir=tmp_path / "no-such-records")
    with pytest.raises(VerifyError, match="not found"):
        verify_corpus_cards(root, cards=["widgets/does-not-exist"])


def test_verify_cards_refuses_when_it_would_verify_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    root = tmp_path / "corpus"
    c.card(
        root,
        "widgets/spec",
        "Configure `max_retries`.\n",
        title="Spec",
        product="widgets",
        sources=["widgets/doc/spec@v1"],
    )

    with pytest.raises(VerifyError, match="no card matches"):
        verify_corpus_cards(root, prefix="widgts/", verifier_mode="none")
    assert main(["verify-cards", str(root), "--prefix", "widgts/", "--verifier", "none"]) == 1
    assert "no card matches" in capsys.readouterr().err

    with pytest.raises(VerifyError, match="--records"):
        verify_corpus_cards(root, verifier_mode="none")
    assert main(["verify-cards", str(root), "--verifier", "none", "--json"]) == 1
    assert "--records" in capsys.readouterr().err

    (root / "records").mkdir()
    with pytest.raises(VerifyError, match="holds no record"):
        verify_corpus_cards(root, records_dir=root / "records", verifier_mode="none")
    (root / "sources").mkdir()
    with pytest.raises(VerifyError, match="holds no record"):
        verify_corpus_cards(root, verifier_mode="none")
    assert main(["verify-cards", str(root), "--verifier", "none"]) == 1
    assert "holds no record" in capsys.readouterr().err

    _write_doc_record(
        root / "sources" / "widgets", "widgets/doc/other", "v1", "Other", "# Other {#overview}\n"
    )
    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 0
    assert report["cards_skipped_unresolved"] == 1
    assert "1 skipped unresolved" in format_verify_report(report)


def test_client_cards_need_shared_records_only_when_they_cite_them(tmp_path: Path):
    root = tmp_path / "corpus"
    acme_cite = _write_doc_record(
        root / "clients" / "acme",
        "acme/doc/site-config",
        "v1",
        "Site Config",
        "# Site Config {#overview}\n\nSite override uses `ACME_CUSTOM_HOOK`.\n",
    )
    c.memory(
        root,
        "clients/acme/memory/m01-own",
        "Uses `ACME_CUSTOM_HOOK`.\n",
        title="Own",
        sources=[acme_cite],
    )
    c.memory(
        root,
        "clients/acme/memory/m02-shared",
        "Uses `SHARED_QUEUE_IN`.\n",
        title="Shared",
        sources=["widgets/doc/core@v1"],
    )

    report = verify_corpus_cards(root, cards=["clients/acme/memory/m01-own"], verifier_mode="none")
    assert report["cards_checked"] == 1
    assert report["findings"] == []

    with pytest.raises(VerifyError, match="--records"):
        verify_corpus_cards(root, prefix="clients/acme/", verifier_mode="none")

    c.memory(
        root,
        "clients/acme/memory/m03-stale-anchor",
        "Uses `ACME_CUSTOM_HOOK`.\n",
        title="Stale Anchor",
        sources=[f"{acme_cite}#stale-anchor"],
    )
    c.memory(
        root,
        "clients/acme/memory/m04-stale-version",
        "Uses `ACME_CUSTOM_HOOK`.\n",
        title="Stale Version",
        sources=["acme/doc/site-config@v9"],
    )
    for card_id in ("m03-stale-anchor", "m04-stale-version"):
        report = verify_corpus_cards(
            root, cards=[f"clients/acme/memory/{card_id}"], verifier_mode="none"
        )
        assert report["counts_by_kind"]["unresolved_citation"] == 1
        assert report["blocking_count"] == 0


def test_exact_id_gate_skips_fenced_code_but_blocks_invented_prose_identifiers(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spec",
        "v1",
        "Spec",
        "# Spec {#overview}\n\nRetries use `max_retries` before failing.\n",
    )
    c.card(
        root,
        "widgets/spec",
        (
            "Configure `max_retries`.\n\n"
            "```yaml\nretry_limit_ms: 30\nclient.orders.bulkPush()\n```\n"
        ),
        title="Spec",
        product="widgets",
        sources=[cite],
    )
    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 1
    assert report["findings"] == []

    c.card(
        root,
        "widgets/spec-prose",
        "Configure `max_retries` and `retry_limit_ms`.\n",
        title="Spec Prose",
        product="widgets",
        sources=[cite],
    )
    report = verify_corpus_cards(root, cards=["widgets/spec-prose"], verifier_mode="none")
    assert [f["identifier"] for f in report["findings"]] == ["retry_limit_ms"]


def test_verify_cards_supports_anchored_citations_and_diagram_records(tmp_path: Path):
    root = tmp_path / "corpus"
    diagrams_dir = root / "sources" / "widgets" / "diagrams"
    diagrams_dir.mkdir(parents=True, exist_ok=True)
    diagram_record = {
        "type": "diagram-record",
        "id": "widgets/diagram/order-flow",
        "version": "v1",
        "cite": "widgets/diagram/order-flow@v1",
        "nodes": [
            {"id": "n1", "label": "INGEST_GATEWAY", "detail": ["Accepts /api/v1/orders/push"]},
            {"id": "n2", "label": "ORDER_DISPATCHER", "detail": []},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "label": "ORDER_CREATED"},
        ],
        "labels": [],
        "rows": [],
    }
    (diagrams_dir / "order-flow@v1.yaml").write_text(
        yaml.safe_dump(diagram_record, sort_keys=False), encoding="utf-8"
    )
    c.card(
        root,
        "widgets/order-flow",
        (
            "Requests enter `INGEST_GATEWAY` on `/api/v1/orders/push` and emit `ORDER_CREATED` "
            "to `ORDER_DISPATCHER`.\n"
        ),
        title="Order Flow",
        product="widgets",
        sources=["widgets/diagram/order-flow@v1#e1"],
    )

    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 1
    assert report["blocking_count"] == 0
    assert report["warning_count"] == 0


def test_auto_verifier_falls_back_to_none_when_local_onnx_runtime_fails_to_load(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spec",
        "v1",
        "Spec",
        "# Spec {#overview}\n\nQueue `SYNC_IN_Q` runs with retry limit 3.\n",
    )
    c.card(
        root,
        "widgets/spec",
        "Queue `SYNC_IN_Q` runs with retry limit 3.\n",
        title="Spec",
        product="widgets",
        sources=[cite],
    )

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    monkeypatch.setattr(local_ml, "_local_verify_weights_cached", lambda: (True, ""))

    def broken_runtime(self: Any) -> None:
        raise ImportError("libonnxruntime.so: cannot open shared object file")

    monkeypatch.setattr(local_ml.DebertaXsmallOnnxVerifier, "_ensure_loaded", broken_runtime)

    # `auto` degrades cleanly to `none` with diagnostic note; explicit `local-ml` fails loudly.
    assert main(["verify-cards", str(root), "--verifier", "auto", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verifier"] == "none"
    assert "fell back from local-ml:" in out["verifier_note"]
    assert out["blocking_count"] == 0

    assert main(["verify-cards", str(root), "--verifier", "local-ml", "--json"]) == 1
    assert "libonnxruntime.so" in capsys.readouterr().err


# -- 7. False-positive hardening regressions -----------------------------------------------------


def test_hybrid_cards_downgrade_exact_id_missing_and_tag_partial_sources(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spec",
        "v1",
        "Spec",
        "# Spec {#overview}\n\nQueue `SYNC_IN_Q` processes incoming orders.\n",
    )
    c.card(
        root,
        "widgets/hybrid-card",
        (
            "Queue `SYNC_IN_Q` processes incoming orders.\n"
            "External flag `EXTERNAL_ONLY_FLAG` comes from the uningested design file.\n"
        ),
        title="Hybrid Card",
        product="widgets",
        sources=[
            {"kind": "record", "ref": cite},
            {"kind": "file", "ref": "guides/external-notes.pdf"},
        ],
    )
    c.card(
        root,
        "widgets/record-only-card",
        (
            "Queue `SYNC_IN_Q` processes incoming orders.\n"
            "Invented flag `EXTERNAL_ONLY_FLAG` is absent from the record.\n"
        ),
        title="Record Only Card",
        product="widgets",
        sources=[{"kind": "record", "ref": cite}],
    )
    c.card(
        root,
        "widgets/external-only-card",
        "Uses `EXTERNAL_ONLY_FLAG` from an external file only.\n",
        title="External Only Card",
        product="widgets",
        sources=[{"kind": "file", "ref": "guides/external-notes.pdf"}],
    )

    binary_fake = _FakeVerifier(
        lambda _p, h: (
            NliScore(entailment=0.10, not_entailment=0.90)
            if "EXTERNAL_ONLY_FLAG" in h
            else NliScore(entailment=0.92, not_entailment=0.08)
        ),
        label="local-ml:binary",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=binary_fake, label=binary_fake.label),
        verifier_mode="local-ml",
    )
    assert report["cards_checked"] == 2
    assert report["cards_without_citations"] == 1
    assert report["blocking_count"] == 1

    hybrid_exact = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/hybrid-card" and f["kind"] == "exact_id_missing"
    )
    assert hybrid_exact["severity"] == "warn"
    assert hybrid_exact["partial_sources"] is True

    hybrid_nli = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/hybrid-card" and f["kind"] == "nli_not_entailed"
    )
    assert hybrid_nli["severity"] == "warn"
    assert hybrid_nli["partial_sources"] is True

    pure_exact = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/record-only-card" and f["kind"] == "exact_id_missing"
    )
    assert pure_exact["severity"] == "block"
    assert "partial_sources" not in pure_exact

    pure_nli = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/record-only-card" and f["kind"] == "nli_not_entailed"
    )
    assert "partial_sources" not in pure_nli

    # Hybrid card alone exits 0 on CLI because exact_id_missing is downgraded to warn.
    rc = main(["verify-cards", str(root), "--card", "widgets/hybrid-card", "--verifier", "none"])
    assert rc == 0
    assert "WARN [exact_id_missing]" in capsys.readouterr().out


def test_pdf_table_wrapped_identifiers_match_within_cell_without_bridging_or_prefix_traps(
    tmp_path: Path,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/pdf-table",
        "v1",
        "PDF Table",
        (
            "# PDF Table {#overview}\n\n"
            "| Service | Hook | SplitA | SplitB |\n"
            "| --- | --- | --- | --- |\n"
            "| ast::asset Manager Master | UserExit:R eceivingL pnPreProc essor "
            "| alpha::split | TokenName |\n"
            "| pkg.loopPublish | foo_bar_baz | AST::CASE MISMATCH | ok |\n\n"
            "beta::lineSplit\n"
            "TokenName\n"
        ),
    )
    c.card(
        root,
        "widgets/wrapped-good",
        "Calls `ast::assetManagerMaster` and `UserExit:ReceivingLpnPreProcessor`.\n",
        title="Wrapped Good",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/wrapped-bad",
        (
            "Invalid bridges `alpha::splitTokenName` and `beta::lineSplitTokenName`.\n"
            "Invalid prefix traps `pkg.loop` and `foo_bar`.\n"
            "Wrong casing `ast::caseMismatch`.\n"
        ),
        title="Wrapped Bad",
        product="widgets",
        sources=[cite],
    )

    good = verify_corpus_cards(root, cards=["widgets/wrapped-good"], verifier_mode="none")
    assert good["blocking_count"] == 0
    assert good["findings"] == []

    bad = verify_corpus_cards(root, cards=["widgets/wrapped-bad"], verifier_mode="none")
    assert {f["identifier"] for f in bad["findings"]} == {
        "alpha::splitTokenName",
        "beta::lineSplitTokenName",
        "pkg.loop",
        "foo_bar",
        "ast::caseMismatch",
    }
    assert bad["blocking_count"] == 5


def test_lowercase_spaced_underscores_in_source_match_card_identifiers(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spaced-lower",
        "v1",
        "Spaced Lower",
        (
            "# Spaced Lower {#overview}\n\n"
            "Inspect `crash _ report.json` for `app _ restrictions` where `must _ not` applies.\n"
            "Keep _italic_ prose untouched.\n"
        ),
    )
    c.card(
        root,
        "widgets/spaced-lower",
        "Check `app_restrictions` and `must_not` in `crash_report.json`.\n",
        title="Spaced Lower",
        product="widgets",
        sources=[cite],
    )

    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["blocking_count"] == 0
    assert report["findings"] == []


def test_text_in_picture_ocr_excluded_from_premises_and_caveats_but_kept_for_exact_id(
    tmp_path: Path,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/diagram-ocr",
        "v1",
        "Diagram OCR",
        (
            "# Diagram OCR {#overview}\n\n"
            "Requests route through `GATEWAY_MAIN`.\n\n"
            "[[figure fig01]]\n"
            "Text in the picture: OCR_ONLY_TOKEN must not exceed 10 seconds unless enabled.\n"
        ),
    )
    c.card(
        root,
        "widgets/diagram-ocr",
        "Requests route through `GATEWAY_MAIN` and reference `OCR_ONLY_TOKEN`.\n",
        title="Diagram OCR",
        product="widgets",
        sources=[cite],
    )

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.10, not_entailment=0.90, neutral=0.85, contradiction=0.05),
        label="reader:3class",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )
    assert report["blocking_count"] == 0
    assert report["counts_by_kind"]["exact_id_missing"] == 0
    assert report["counts_by_kind"]["dropped_caveat"] == 0
    sent_texts = [text for batch in fake.calls for pair in batch for text in pair]
    assert not any("Text in the picture:" in text or "OCR_ONLY_TOKEN must not" in text for text in sent_texts)


def test_template_placeholders_unbalanced_rest_and_dotted_or_component_rest_matching(
    tmp_path: Path,
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/routes",
        "v1",
        "Routes",
        (
            "# Routes {#overview}\n\n"
            "Configure `order.extended.size` and `pkg.loopPublish`.\n"
            "Call `/org/api/core/entities` and `/api/orders/save`.\n"
            "Limits use `max_retries` and `batch_limit`.\n"
        ),
    )
    c.card(
        root,
        "widgets/routes-good",
        (
            "Point `https://{{app_host}}/api/orders/save` with `<ExactCaseName>`, `<FACILITY>`, "
            "and `%LOCALAPPDATA%`.\n"
            "Open `/config/screen/{component name}` to inspect `order.extended`.\n"
            "Endpoint `/api/core/entities` enforces `max_retries < 10` and `50%` of `batch_limit > 0`.\n"
        ),
        title="Routes Good",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/routes-bad",
        (
            "Prefix trap `pkg.loop` and extra path `/api/core/entities/extra`.\n"
            "Missing vars in comparisons: `missing_var < 10` and `50%` of `missing_pct > 0`.\n"
        ),
        title="Routes Bad",
        product="widgets",
        sources=[cite],
    )

    good = verify_corpus_cards(root, cards=["widgets/routes-good"], verifier_mode="none")
    assert good["blocking_count"] == 0
    assert good["findings"] == []

    bad = verify_corpus_cards(root, cards=["widgets/routes-bad"], verifier_mode="none")
    assert {f["identifier"] for f in bad["findings"]} == {
        "pkg.loop",
        "/api/core/entities/extra",
        "missing_var",
        "missing_pct",
    }
    assert bad["blocking_count"] == 4


def test_verify_cards_skips_plain_english_long_all_caps_but_blocks_digit_codes(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/caps",
        "v1",
        "Caps",
        "# Caps {#overview}\n\nRetry limit is 3 for standard jobs.\n",
    )
    c.card(
        root,
        "widgets/caps-english",
        "Verify SHIPPING, COMPLETE, DESTINATION, DUPLICATE, and SEPARATOR states.\n",
        title="Caps English",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/caps-codes",
        "Code `ERRCODE4040` and flag `MISSING_ENUM_KEY` are not in the source.\n",
        title="Caps Codes",
        product="widgets",
        sources=[cite],
    )

    english = verify_corpus_cards(root, cards=["widgets/caps-english"], verifier_mode="none")
    assert english["blocking_count"] == 0
    assert english["findings"] == []

    codes = verify_corpus_cards(root, cards=["widgets/caps-codes"], verifier_mode="none")
    assert {f["identifier"] for f in codes["findings"]} == {"ERRCODE4040", "MISSING_ENUM_KEY"}
    assert codes["blocking_count"] == 2


def test_mine_caveats_skips_raw_row_dumps_and_verbless_title_headings(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/caveat-filter",
        "v1",
        "Caveat Filter",
        (
            "# Caveat Filter {#overview}\n\n"
            "Record Limit Distribution Method\n\n"
            "Default Timeout Configuration for Batch Jobs\n\n"
            "Warning: cached entries must not exceed 4 MB unless compression is enabled.\n\n"
            "| row | Field | Rule |\n"
            "| --- | --- | --- |\n"
            "| t1.r2 | batch_limit | maximum value is 100 |\n"
        ),
        rows=[
            {
                "id": "widgets/doc/caveat-filter@v1#t1.r2",
                "table": "t1",
                "fields": {"row": "t1.r2", "Rule": "maximum value must not exceed 100"},
            }
        ],
    )
    c.card(
        root,
        "widgets/caveat-filter",
        "The service handles batch jobs with caching.\n",
        title="Caveat Filter",
        product="widgets",
        sources=[cite],
    )

    fake = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.10, not_entailment=0.90, neutral=0.85, contradiction=0.05),
        label="reader:3class",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )
    dropped = [f["caveat"] for f in report["findings"] if f["kind"] == "dropped_caveat"]
    assert len(dropped) == 1
    assert "cached entries must not exceed 4 MB" in dropped[0]



def test_wrapped_identifier_fallback_ignores_prose_and_unstructured_names(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/cell-only",
        "v1",
        "Cell Only",
        (
            "# Cell Only {#overview}\n\n"
            "Set the Customer Account Number field before saving.\n\n"
            "| Label | Column |\n"
            "| --- | --- |\n"
            "| Set the Order Total Amount field | default_task.TSK _TASK |\n"
            "\n"
            "Also see ast::asset Manager Master in prose.\n"
        ),
    )
    c.card(
        root,
        "widgets/invented-pascal",
        "Uses `CustomerAccountNumber` and `OrderTotalAmount`.\n",
        title="Invented Pascal",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/prose-structured",
        "Uses `ast::assetManagerMaster`.\n",
        title="Prose Structured",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/cell-structured",
        "Uses `default_task.TSK_TASK`.\n",
        title="Cell Structured",
        product="widgets",
        sources=[cite],
    )

    invented = verify_corpus_cards(root, cards=["widgets/invented-pascal"], verifier_mode="none")
    assert {f["identifier"] for f in invented["findings"]} == {
        "CustomerAccountNumber",
        "OrderTotalAmount",
    }
    assert invented["blocking_count"] == 2

    prose = verify_corpus_cards(root, cards=["widgets/prose-structured"], verifier_mode="none")
    assert [f["identifier"] for f in prose["findings"]] == ["ast::assetManagerMaster"]

    cell = verify_corpus_cards(root, cards=["widgets/cell-structured"], verifier_mode="none")
    assert cell["findings"] == []


def test_mine_caveats_keeps_admonitions_and_drops_only_neutral_headings(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/admonitions",
        "v1",
        "Admonitions",
        (
            "# Admonitions {#overview}\n\n"
            "NOT SUPPORTED FOR BULK EXPORTS ON LEGACY ACCOUNTS\n\n"
            "LIMIT DISTRIBUTION METHOD FOR BATCH JOBS\n\n"
            "Warning: Not Supported On Legacy Devices\n\n"
            "Deprecated Retry Count Per Order\n\n"
            "Record Limit Distribution Method\n"
        ),
    )
    c.card(
        root,
        "widgets/admonitions",
        "The service handles batch jobs.\n",
        title="Admonitions",
        product="widgets",
        sources=[cite],
    )
    fake = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.10, not_entailment=0.90, neutral=0.85, contradiction=0.05),
        label="reader:3class",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=fake, label=fake.label),
        verifier_mode="reader",
    )
    dropped = sorted(f["caveat"] for f in report["findings"] if f["kind"] == "dropped_caveat")
    assert dropped == [
        "Deprecated Retry Count Per Order",
        "LIMIT DISTRIBUTION METHOD FOR BATCH JOBS",
        "NOT SUPPORTED FOR BULK EXPORTS ON LEGACY ACCOUNTS",
        "Warning: Not Supported On Legacy Devices",
    ]


def test_card_with_one_unresolved_record_citation_downgrades_missing_ids_to_warn(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/resolved-half",
        "v1",
        "Resolved Half",
        "# Resolved Half {#overview}\n\nRetries use `max_retries` before failing.\n",
    )
    c.card(
        root,
        "widgets/half-resolved",
        "Configure `max_retries` and `only_in_missing_record`.\n",
        title="Half Resolved",
        product="widgets",
        sources=[cite, "widgets/doc/missing-record@v1"],
    )

    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 1
    assert report["counts_by_kind"]["unresolved_citation"] == 1
    missing = [f for f in report["findings"] if f["kind"] == "exact_id_missing"]
    assert [f["identifier"] for f in missing] == ["only_in_missing_record"]
    assert missing[0]["severity"] == "warn"
    assert missing[0]["partial_sources"] is True
    assert report["blocking_count"] == 0


def test_malformed_record_refs_warn_by_name_and_downgrade_missing_ids(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/spec",
        "v1",
        "Spec",
        "# Spec {#overview}\n\nRetries use `max_retries` before failing.\n",
    )
    c.card(
        root,
        "widgets/unversioned",
        "Configure `max_retries` and `invented_flag`.\n",
        title="Unversioned",
        product="widgets",
        sources=[cite, "widgets/doc/spec-b", {"kind": "file", "ref": "guides/external-notes.pdf"}],
    )
    c.card(
        root,
        "widgets/kind-record",
        "Configure `max_retries` and `invented_flag`.\n",
        title="Kind Record",
        product="widgets",
        sources=[cite, {"kind": "record", "ref": "not-a-record-id"}],
    )
    c.card(
        root,
        "widgets/only-malformed",
        "Configure `invented_flag`.\n",
        title="Only Malformed",
        product="widgets",
        sources=["widgets/doc/spec@"],
    )

    report = verify_corpus_cards(root, verifier_mode="none")
    unresolved = {f["card_id"]: f["ref"] for f in report["findings"] if f["kind"] == "unresolved_citation"}
    assert unresolved == {
        "widgets/unversioned": "widgets/doc/spec-b",
        "widgets/kind-record": "not-a-record-id",
        "widgets/only-malformed": "widgets/doc/spec@",
    }
    missing = {
        f["card_id"]: f for f in report["findings"] if f["kind"] == "exact_id_missing"
    }
    assert set(missing) == {"widgets/unversioned", "widgets/kind-record"}
    for finding in missing.values():
        assert finding["identifier"] == "invented_flag"
        assert finding["severity"] == "warn"
        assert finding["partial_sources"] is True
    assert report["cards_checked"] == 2
    assert report["cards_skipped_unresolved"] == 1
    assert report["cards_without_citations"] == 0
    assert report["blocking_count"] == 0


def test_generic_type_argument_is_not_stripped_as_template_placeholder(tmp_path: Path):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/generics",
        "v1",
        "Generics",
        "# Generics {#overview}\n\nThe handler returns a list of entries.\n",
    )
    c.card(
        root,
        "widgets/generic-type",
        "Returns List<InventedTypeName> for each call.\n",
        title="Generic Type",
        product="widgets",
        sources=[cite],
    )
    c.card(
        root,
        "widgets/placeholder",
        "Replace <FACILITY> and <ExactCaseName> with local values.\n",
        title="Placeholder",
        product="widgets",
        sources=[cite],
    )

    generic = verify_corpus_cards(root, cards=["widgets/generic-type"], verifier_mode="none")
    assert [f["identifier"] for f in generic["findings"]] == ["InventedTypeName"]
    assert generic["blocking_count"] == 1

    placeholder = verify_corpus_cards(root, cards=["widgets/placeholder"], verifier_mode="none")
    assert placeholder["findings"] == []


def test_hybrid_cards_downgrade_three_class_contradiction_and_keep_enum_default_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    root = tmp_path / "corpus"
    cite = _write_doc_record(
        root / "sources" / "widgets",
        "widgets/doc/scanner",
        "v1",
        "Scanner Error Mode",
        (
            "# Scanner Error Mode {#overview}\n\n"
            "The default value is MODE_RESET, which clears the pending scan queue. "
            "Only MODE_HALT disables input and requires operator acknowledgement.\n"
        ),
    )
    claim_body = "By default, `MODE_HALT` disables input and requires operator acknowledgement.\n"
    c.card(
        root,
        "widgets/hybrid-contradict",
        claim_body,
        title="Hybrid Contradict",
        product="widgets",
        sources=[
            {"kind": "record", "ref": cite},
            {"kind": "file", "ref": "guides/external-notes.pdf"},
            "widgets/doc/missing-record@v1",
        ],
    )
    c.card(
        root,
        "widgets/unresolved-half-contradict",
        claim_body,
        title="Unresolved Half Contradict",
        product="widgets",
        sources=[cite, "widgets/doc/missing-record@v1"],
    )
    c.card(
        root,
        "widgets/pure-contradict",
        claim_body,
        title="Pure Contradict",
        product="widgets",
        sources=[{"kind": "record", "ref": cite}],
    )

    three_class_fake = _FakeVerifier(
        lambda _p, _h: NliScore(
            entailment=0.03, not_entailment=0.97, neutral=0.05, contradiction=0.92
        ),
        label="reader:DeBERTa-v3-base",
    )
    report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(
            verifier=three_class_fake, label=three_class_fake.label
        ),
        verifier_mode="reader",
    )

    assert report["blocking_count"] == 2
    assert report["counts_by_kind"]["nli_contradiction"] == 3

    hybrid_con = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/hybrid-contradict" and f["kind"] == "nli_contradiction"
    )
    assert hybrid_con["severity"] == "warn"
    assert hybrid_con["partial_sources"] is True
    assert "(2 cited source(s) not verified)" in hybrid_con["message"]
    assert hybrid_con["backend_type"] == "3-class"

    # Downgraded contradiction must not skip enum_default_check.
    hybrid_enum = [
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/hybrid-contradict" and f["kind"] == "enum_default_check"
    ]
    assert len(hybrid_enum) == 1
    assert hybrid_enum[0]["identifier"] == "MODE_HALT"
    assert hybrid_enum[0]["sibling_identifiers"] == ["MODE_RESET"]

    unresolved_con = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/unresolved-half-contradict"
        and f["kind"] == "nli_contradiction"
    )
    assert unresolved_con["severity"] == "block"
    assert "partial_sources" not in unresolved_con

    pure_con = next(
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/pure-contradict" and f["kind"] == "nli_contradiction"
    )
    assert pure_con["severity"] == "block"
    assert "partial_sources" not in pure_con
    assert not [
        f
        for f in report["findings"]
        if f["card_id"] == "widgets/pure-contradict" and f["kind"] == "enum_default_check"
    ]

    # Binary backend still never emits nli_contradiction on hybrid or pure cards.
    binary_fake = _FakeVerifier(
        lambda _p, _h: NliScore(entailment=0.03, not_entailment=0.97),
        label="local-ml:binary",
    )
    binary_report = verify_corpus_cards(
        root,
        resolved_verifier=ResolvedVerifier(verifier=binary_fake, label=binary_fake.label),
        verifier_mode="local-ml",
    )
    assert binary_report["blocking_count"] == 0
    assert binary_report["counts_by_kind"]["nli_contradiction"] == 0
    assert binary_report["counts_by_kind"]["nli_not_entailed"] == 3

    # CLI exits 0 for the hybrid card alone and prints WARN [nli_contradiction].
    def reader_scorer(_premise: str, _hypothesis: str) -> dict[str, float]:
        return {"entailment": 0.03, "neutral": 0.05, "contradiction": 0.92}

    with _fake_verify_reader_server(verify_enabled=True, scorer=reader_scorer) as (url, _, _):
        rc_hybrid = main([
            "--reader-url",
            url,
            "verify-cards",
            str(root),
            "--card",
            "widgets/hybrid-contradict",
            "--verifier",
            "reader",
        ])
        assert rc_hybrid == 0
        out = capsys.readouterr().out
        assert "WARN [nli_contradiction]" in out
        assert "WARN [enum_default_check]" in out
        assert "0 blocking" in out

        rc_pure = main([
            "--reader-url",
            url,
            "verify-cards",
            str(root),
            "--card",
            "widgets/pure-contradict",
            "--verifier",
            "reader",
        ])
        assert rc_pure == 1
        pure_out = capsys.readouterr().out
        assert "BLOCK [nli_contradiction]" in pure_out
        assert "1 blocking" in pure_out
