"""Offline tests for `hiveserve.deep_eval` (`hiveserve eval-deep` / `python -m hiveserve.deep_eval`).

Uses 100% synthetic `widget-core` / `acme-erp` fixtures and deterministic fake LLM stubs.
Zero paid API calls, zero network calls.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from hiveserve import dbobjects, deep_eval, records
from hiveserve.config import Settings, get_settings
from hiveserve.deep_eval import (
    AnthropicHTTPClient,
    DeepEvalConfigError,
    ModelResponse,
    RetrievalToolExecutor,
    TokenUsage,
    ToolUseCall,
    empty_model_roles,
    load_raw_sources,
    load_scenarios,
    load_suite_config,
    parse_judge_verdict,
    refuse_if_failed,
    run_cli,
    run_deep_eval,
)
from hiveserve.mcp_app import build_mcp

# Minimal valid 1x1 PNG (magic bytes verified by hiveserve.assets.detect_image_mime).
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def _clear_caches():
    dbobjects.clear_cache()
    records.clear_cache()
    get_settings.cache_clear()
    yield
    dbobjects.clear_cache()
    records.clear_cache()
    get_settings.cache_clear()


class StubLLM:
    """Deterministic scripted LLM stub that records every call."""

    def __init__(self, model: str, responses: list[ModelResponse]) -> None:
        self.model = model
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 4096,
        json_schema: dict[str, Any] | None = None,
    ) -> ModelResponse:
        self.calls.append(
            {
                "system": system,
                "messages": list(messages),
                "tools": tools,
                "max_tokens": max_tokens,
                "json_schema": json_schema,
            }
        )
        if not self._responses:
            raise AssertionError(f"StubLLM({self.model}) ran out of scripted responses")
        return self._responses.pop(0)


def _valid_verdict(
    *,
    dimensions: tuple[str, ...] = deep_eval.DEFAULT_SCORED_DIMENSIONS,
    score: int = 5,
    passed: bool = True,
    hallucinations: list[str] | None = None,
    gaps: list[dict[str, str]] | None = None,
    summary: str = "Accurate and grounded in raw sources.",
) -> dict[str, Any]:
    halluc = list(hallucinations or [])
    return {
        "dimensions": {
            dim: {"score": score, "pass": passed, "reason": f"{dim} verified."}
            for dim in dimensions
        },
        "hallucination_count": len(halluc),
        "hallucinations": halluc,
        "card_vs_raw_source_gaps": list(gaps or []),
        "overall_pass": passed and len(halluc) == 0,
        "overall_summary": summary,
    }


def _write_doc_record(root: Path, namespace: str, name: str, version: str, body: str) -> str:
    cite = f"{namespace}/doc/{name}@{version}"
    rec_dir = root / "documents" / name / version
    rec_dir.mkdir(parents=True, exist_ok=True)
    header = (
        f"id: {namespace}/doc/{name}\n"
        f"cite: {cite}\n"
        "kind: doc\n"
        "sections:\n"
        "  - id: limits\n"
        "    title: Calibration Limits\n"
        "    level: 1\n"
        "tables: []\n"
        "figures: []\n"
    )
    (rec_dir / "record.yaml").write_text(header, encoding="utf-8")
    (rec_dir / "text.md").write_text(
        f"---\nid: {namespace}/doc/{name}\n---\n# Calibration Limits {{#limits}}\n{body}\n",
        encoding="utf-8",
    )
    (rec_dir / "rows.jsonl").write_text("", encoding="utf-8")
    (rec_dir / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite


def _seed_synthetic_corpus(tmp_path: Path) -> dict[str, Path]:
    corpus = tmp_path / "corpus"
    concepts = corpus / "concepts"
    shared_records = corpus / "records"
    clients = corpus / "clients"
    assets_dir = tmp_path / "external-assets"
    eval_dir = corpus / "eval"
    sources_dir = corpus / "sources" / "widget-core"

    # Shared concept cards
    (concepts / "widget-core").mkdir(parents=True)
    (concepts / "widget-core" / "calibration-routine.md").write_text(
        "---\n"
        "title: Widget Calibration Routine\n"
        "description: Standard calibration flow and retry settings for Widget Core.\n"
        "product: widget-core\n"
        "type: concept\n"
        "related:\n"
        "  - widget-core/retry-queues\n"
        "sources:\n"
        "  - widget-core/doc/calibration-guide@v1\n"
        "assets:\n"
        "  - shared/widget-core/calibration-flow.png\n"
        "---\n"
        "Widget Core calibrates sensors at shift start using `calibration.retry.max`.\n",
        encoding="utf-8",
    )
    (concepts / "widget-core" / "retry-queues.md").write_text(
        "---\n"
        "title: Retry Queues\n"
        "description: Dead-letter and retry queues in Widget Core.\n"
        "product: widget-core\n"
        "type: concept\n"
        "related: []\n"
        "sources: []\n"
        "---\n"
        "Failed jobs move to `WID_RETRY_QUEUE`.\n",
        encoding="utf-8",
    )

    # Database-object manifest + card
    db_dir = concepts / "widget-core" / "db"
    (db_dir / "tables").mkdir(parents=True)
    (db_dir / "manifest.jsonl").write_text(
        json.dumps(
            {
                "id": "widget-core/db/tables/CALIBRATION_JOB",
                "kind": "table",
                "module": "CORE",
                "product": "widget-core",
                "title": "CALIBRATION_JOB",
                "description": "Tracks widget calibration job status and retry counts.",
                "tags": ["table", "CORE"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (db_dir / "tables" / "CALIBRATION_JOB.md").write_text(
        "---\ntitle: CALIBRATION_JOB\ntype: dbobject\n---\n"
        "Columns: `JOB_ID`, `RETRY_COUNT`, `TIMEOUT_SEC`.\n",
        encoding="utf-8",
    )

    # Shared source record via hivegen.records layout
    _write_doc_record(
        shared_records / "widget-core",
        "widget-core",
        "calibration-guide",
        "v1",
        "Default timeout is 30 seconds (`calibration.timeout.sec=30`). "
        "Failed jobs route to `WID_RETRY_QUEUE`. "
        "Setting `calibration.retry.max` above 5 requires a custom worker.",
    )

    # Relative raw source file under corpus_root
    sources_dir.mkdir(parents=True)
    (sources_dir / "retry-limits.md").write_text(
        "# Retry Limits\nMaximum standard retry count is 5; default timeout is 30 seconds.\n",
        encoding="utf-8",
    )

    # Client-scoped memory cards, records, and files for two clients (acme-erp & beta-corp)
    for cname, secret in (("acme-erp", "ACME_SECRET_TOKEN_991"), ("beta-corp", "BETA_SECRET_TOKEN_882")):
        (clients / cname / "memory").mkdir(parents=True)
        (clients / cname / "memory" / "override.md").write_text(
            f"---\ntitle: {cname} Override\ndescription: Client memory for {cname} calibration.\n"
            f"type: memory\nproduct: widget-core\nstatus: approved\n---\n"
            f"Confidential marker: {secret}\n",
            encoding="utf-8",
        )
        _write_doc_record(
            clients / cname,
            cname,
            "client-spec",
            "v1",
            f"Confidential client record for {cname}: {secret}",
        )
        (clients / cname / "raw-note.md").write_text(f"Private raw note: {secret}\n", encoding="utf-8")

    # External visual assets (shared + client)
    (assets_dir / "shared" / "widget-core").mkdir(parents=True)
    (assets_dir / "shared" / "widget-core" / "calibration-flow.png").write_bytes(TINY_PNG)
    (assets_dir / "clients" / "acme-erp").mkdir(parents=True)
    (assets_dir / "clients" / "acme-erp" / "private-flow.png").write_bytes(TINY_PNG)

    eval_dir.mkdir(parents=True)
    return {
        "corpus": corpus,
        "concepts": concepts,
        "records": shared_records,
        "clients": clients,
        "assets": assets_dir,
        "eval": eval_dir,
    }


def _write_scenarios(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


# -- 1. End-to-end multi-turn tool loop + raw-source judging + output generation --------------


def test_end_to_end_multi_turn_tools_raw_source_judging_and_outputs(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    scenarios_path = _write_scenarios(
        paths["eval"] / "widget_deep.jsonl",
        [
            {
                "id": "wc-01",
                "title": "Calibration retry limits and visual flow",
                "turns": [
                    "Find Widget Core calibration cards, DB table, and diagram.",
                    "Confirm the default timeout from the raw source record.",
                ],
                "raw_source_refs": [
                    "widget-core/doc/calibration-guide@v1",
                    "sources/widget-core/retry-limits.md",
                ],
                "expected_facts": ["Default timeout is 30 seconds", "WID_RETRY_QUEUE"],
                "notes": "Verify multi-tool trace and raw-source gap reporting.",
            }
        ],
    )

    answer_llm = StubLLM(
        "claude-sonnet-5-5",
        [
            # Turn 1, round 1: search concepts, open card, resolve, search+get db object, get asset
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("t1", "find_concepts", {"query": "calibration"}),
                    ToolUseCall("t2", "get_card", {"card_id": "widget-core/calibration-routine"}),
                    ToolUseCall("t3", "resolve", {"ids": ["widget-core/calibration-routine"]}),
                    ToolUseCall("t4", "find_db_objects", {"query": "CALIBRATION_JOB"}),
                    ToolUseCall(
                        "t5",
                        "get_db_object",
                        {"object_id": "widget-core/db/tables/CALIBRATION_JOB"},
                    ),
                    ToolUseCall(
                        "t6",
                        "get_asset",
                        {"asset_id": "shared/widget-core/calibration-flow.png"},
                    ),
                ),
                stop_reason="tool_use",
                usage=TokenUsage(input_tokens=1000, output_tokens=200),
            ),
            # Turn 1, final text
            ModelResponse(
                text="Widget Core uses `calibration.retry.max` and table `CALIBRATION_JOB`.",
                usage=TokenUsage(input_tokens=1500, output_tokens=150),
            ),
            # Turn 2, round 1: search + read source record
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("t7", "find_records", {"query": "WID_RETRY_QUEUE"}),
                    ToolUseCall(
                        "t8",
                        "get_record",
                        {"record_id": "widget-core/doc/calibration-guide@v1"},
                    ),
                ),
                stop_reason="tool_use",
                usage=TokenUsage(input_tokens=1800, output_tokens=120),
            ),
            # Turn 2, final text
            ModelResponse(
                text="Default timeout is 30 seconds (`calibration.timeout.sec=30`) and failed jobs go to `WID_RETRY_QUEUE`.",
                usage=TokenUsage(input_tokens=2200, output_tokens=180),
            ),
        ],
    )

    verdict = _valid_verdict(
        gaps=[
            {
                "raw_source_ref": "widget-core/doc/calibration-guide@v1",
                "missing_detail": "Card omits `calibration.timeout.sec=30` default.",
                "severity": "high",
            },
            {
                "raw_source_ref": "sources/widget-core/retry-limits.md",
                "missing_detail": "Card omits the maximum standard retry count of 5.",
                "severity": "medium",
            },
        ]
    )
    judge_llm = StubLLM(
        "claude-opus-5-5",
        [
            ModelResponse(
                text=json.dumps(verdict),
                usage=TokenUsage(input_tokens=3000, output_tokens=400),
            )
        ],
    )

    out_dir = tmp_path / "out"
    res = run_deep_eval(
        scenarios_path=scenarios_path,
        out_dir=out_dir,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        clients_dir=paths["clients"],  # Must be ignored because client=None!
        assets_dir=paths["assets"],
        corpus_root=paths["corpus"],
        answer_llm=answer_llm,
        judge_llm=judge_llm,
        max_spend=5.0,
    )

    summary = res["summary"]
    assert summary["failed"] is False
    assert summary["clients_dir_isolated"] is True
    assert summary["scenarios_completed"] == 1
    assert summary["overall_pass"] == 1
    assert summary["overall_pass_rate"] == 1.0
    assert summary["total_hallucinations"] == 0
    assert summary["total_gaps"] == 2
    assert summary["gaps_by_severity"] == {"high": 1, "medium": 1, "low": 0}
    assert summary["total_tool_calls"] == 8
    assert summary["spend_usd"] > 0

    # Verify verbatim raw sources reached the judge prompt
    judge_prompt = judge_llm.calls[0]["messages"][0]["content"]
    assert "calibration.timeout.sec=30" in judge_prompt
    assert "Maximum standard retry count is 5" in judge_prompt
    assert "CALIBRATION_JOB" in judge_prompt

    # Verify image block was delivered to the assistant on get_asset
    turn1_tool_results = answer_llm.calls[1]["messages"][-1]["content"]
    asset_result = next(b for b in turn1_tool_results if b["tool_use_id"] == "t6")
    assert any(part.get("type") == "image" for part in asset_result["content"])

    # Verify all three output artifacts exist and parse cleanly
    jsonl_lines = (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == 1
    row = json.loads(jsonl_lines[0])
    assert row["id"] == "wc-01"
    assert row["overall_pass"] is True
    assert row["cards_opened"] == [
        "widget-core/calibration-routine",
        "widget-core/db/tables/CALIBRATION_JOB",
    ]
    assert row["records_opened"] == ["widget-core/doc/calibration-guide@v1"]
    assert row["assets_inspected"] == ["shared/widget-core/calibration-flow.png"]
    assert len(row["card_vs_raw_source_gaps"]) == 2

    loaded_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert loaded_summary == summary

    report_md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "card_vs_raw_source_gaps" in report_md
    assert "CLIENTS_DIR disabled" in report_md
    assert "[HIGH]" in report_md
    assert "calibration.timeout.sec=30" in report_md


def test_suite_config_custom_dimensions_and_fresh_results(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    (paths["eval"] / "suite_config.yaml").write_text(
        "corpus_name: Acme ERP Widget Suite\n"
        "system_prompt: Custom system prompt for Acme ERP.\n"
        "dimensions:\n"
        "  - name: api_exactness\n"
        "    description: Verify exact parameter keys.\n"
        "  - name: raw_source_fidelity\n"
        "  - hallucinations\n"
        "  - card_vs_raw_source_gaps\n"
        "prices:\n"
        "  stub-answer: [10.0, 20.0]\n"
        "  stub-judge: [10.0, 20.0]\n",
        encoding="utf-8",
    )
    scenarios_path = _write_scenarios(
        paths["eval"] / "suite.jsonl",
        [
            {
                "id": "s1",
                "title": "Scenario one",
                "turns": ["Turn one?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            },
            {
                "id": "s2",
                "title": "Scenario two",
                "turns": ["Turn two?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            },
        ],
    )

    dims = ("api_exactness", "raw_source_fidelity")
    cfg = load_suite_config(None, scenarios_path=scenarios_path)
    assert cfg.corpus_name == "Acme ERP Widget Suite"
    assert cfg.scored_dimensions == dims
    assert cfg.all_dimensions == (*dims, "hallucinations", "card_vs_raw_source_gaps")

    out_dir = tmp_path / "suite-out"
    ans = StubLLM("stub-answer", [ModelResponse(text="Answer 1", usage=TokenUsage(100, 50))])
    res = run_deep_eval(
        scenarios_path=scenarios_path,
        out_dir=out_dir,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        scenario_ids=["s1"],
        answer_llm=ans,
        judge_llm=StubLLM("stub-judge", [ModelResponse(text=json.dumps(_valid_verdict(dimensions=dims)))]),
    )
    assert ans.calls[0]["system"] == "Custom system prompt for Acme ERP."
    assert res["summary"]["dimensions"] == list(dims)
    assert res["summary"]["scenarios_completed"] == 1

    ans2 = StubLLM("stub-answer", [ModelResponse(text="Answer 2", usage=TokenUsage(100, 50))])
    res2 = run_deep_eval(
        scenarios_path=scenarios_path,
        out_dir=out_dir,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        scenario_ids=["s2"],
        answer_llm=ans2,
        judge_llm=StubLLM("stub-judge", [ModelResponse(text=json.dumps(_valid_verdict(dimensions=dims)))]),
    )
    rows = [json.loads(line) for line in (out_dir / "results.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows] == ["s2"]
    assert res2["summary"]["scenarios_completed"] == 1


def test_suite_config_top_level_dimension_descriptions_is_not_a_spelling(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    (paths["eval"] / "suite_config.yaml").write_text(
        "dimensions:\n"
        "  - name: api_exactness\n"
        "dimension_descriptions:\n"
        "  api_exactness: Ignored alternate spelling.\n",
        encoding="utf-8",
    )
    scenarios_path = _write_scenarios(
        paths["eval"] / "alias.jsonl",
        [
            {
                "id": "a1",
                "title": "Alias",
                "turns": ["Hi"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    cfg = load_suite_config(None, scenarios_path=scenarios_path)
    assert cfg.dimension_descriptions.get("api_exactness") != "Ignored alternate spelling."


# -- 2. Strict CLIENTS_DIR isolation ----------------------------------------------------------


def test_clients_dir_isolation_blocks_client_cards_records_and_assets_when_client_unset(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)

    # Even when clients_dir is explicitly passed, client=None forces clients_dir=None!
    executor = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        clients_dir=paths["clients"],
        records_dir=paths["records"],
        assets_dir=paths["assets"],
        client=None,
    )
    assert executor.clients_dir is None

    # Client cards cannot be listed, searched, read directly, or resolved.
    _, list_txt, _ = executor.execute("list_concepts", {})
    assert "acme-erp" not in list_txt and "ACME_SECRET_TOKEN_991" not in list_txt

    _, find_txt, _ = executor.execute("find_concepts", {"query": "ACME_SECRET_TOKEN_991 override"})
    assert "acme-erp" not in find_txt

    _, card_txt, _ = executor.execute("get_card", {"card_id": "clients/acme-erp/memory/override"})
    assert "ACME_SECRET_TOKEN_991" not in card_txt
    assert "out of scope" in card_txt

    _, res_txt, _ = executor.execute("resolve", {"ids": ["clients/acme-erp/memory/override"]})
    assert "ACME_SECRET_TOKEN_991" not in res_txt

    # Client records cannot be searched or read.
    _, rec_hits, _ = executor.execute("find_records", {"query": "ACME_SECRET_TOKEN_991"})
    assert "acme-erp" not in rec_hits

    _, rec_get, _ = executor.execute("get_record", {"record_id": "acme-erp/doc/client-spec@v1"})
    assert "ACME_SECRET_TOKEN_991" not in rec_get
    assert '"found": false' in rec_get.lower()

    # Client visual assets cannot be loaded.
    with pytest.raises(Exception, match="scoped to client"):
        executor.execute("get_asset", {"asset_id": "clients/acme-erp/private-flow.png"})


def test_shared_eval_refuses_client_scenario_and_client_raw_source_before_llm(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)

    # Scenario declaring client="acme-erp" refused when --client is omitted
    sc_client = _write_scenarios(
        paths["eval"] / "client_sc.jsonl",
        [
            {
                "id": "c-01",
                "title": "Client scenario",
                "client": "acme-erp",
                "turns": ["Tell me about Acme override."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM("claude-sonnet-5-5", [])
    jdg = StubLLM("claude-opus-5-5", [])
    with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR isolated"):
        run_deep_eval(
            scenarios_path=sc_client,
            out_dir=tmp_path / "out1",
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            clients_dir=paths["clients"],
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert ans.calls == [] and jdg.calls == []

    # Shared scenario attempting to read clients/ file in raw_source_refs is refused
    sc_ref = _write_scenarios(
        paths["eval"] / "client_ref.jsonl",
        [
            {
                "id": "c-02",
                "title": "Sneaky client ref",
                "turns": ["Read calibration."],
                "raw_source_refs": ["clients/acme-erp/raw-note.md"],
            }
        ],
    )
    with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR isolation"):
        run_deep_eval(
            scenarios_path=sc_ref,
            out_dir=tmp_path / "out2",
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            clients_dir=paths["clients"],
            corpus_root=paths["corpus"],
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert ans.calls == [] and jdg.calls == []


def test_explicit_client_scope_allows_own_client_and_blocks_other_client(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    executor = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        clients_dir=paths["clients"],
        records_dir=paths["records"],
        assets_dir=paths["assets"],
        client="acme-erp",
    )
    _, own_card, _ = executor.execute("get_card", {"card_id": "clients/acme-erp/memory/override"})
    assert "ACME_SECRET_TOKEN_991" in own_card

    _, other_card, _ = executor.execute("get_card", {"card_id": "clients/beta-corp/memory/override"})
    assert "BETA_SECRET_TOKEN_882" not in other_card
    assert "out of scope" in other_card

    # Missing CLIENTS_DIR when --client is requested refuses naming CLIENTS_DIR
    sc = _write_scenarios(
        paths["eval"] / "one.jsonl",
        [
            {
                "id": "c-03",
                "title": "Scoped check",
                "client": "acme-erp",
                "turns": ["Check override."],
                "raw_source_refs": ["acme-erp/doc/client-spec@v1"],
            }
        ],
    )
    with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR"):
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "out-missing-client-dir",
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            clients_dir="",
            client="acme-erp",
            answer_llm=StubLLM("claude-sonnet-5-5", []),
            judge_llm=StubLLM("claude-opus-5-5", []),
        )


# -- 3. Hard --max-spend USD circuit breaker --------------------------------------------------


def test_max_spend_circuit_breaker_halts_before_next_scenario(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    scenarios_path = _write_scenarios(
        paths["eval"] / "two.jsonl",
        [
            {
                "id": "b-01",
                "title": "First scenario",
                "turns": ["Explain calibration."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            },
            {
                "id": "b-02",
                "title": "Second scenario (must not run)",
                "turns": ["Explain retry queue."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            },
        ],
    )

    # Scenario 1 costs at default rates (sonnet-5-5: $2/$10, opus-5-5: $4/$20 per 1M):
    # assistant 10,000 in ($0.02) + 2,000 out ($0.02) = $0.04,
    # judge 5,000 in ($0.02) + 1,000 out ($0.02) = $0.04 => total $0.08 > cap $0.05.
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="Calibration runs at shift start.",
                usage=TokenUsage(input_tokens=10_000, output_tokens=2_000),
            ),
            ModelResponse(text="Should never be called"),
        ],
    )
    jdg = StubLLM(
        "claude-opus-5-5",
        [
            ModelResponse(
                text=json.dumps(_valid_verdict()),
                usage=TokenUsage(input_tokens=5_000, output_tokens=1_000),
            ),
            ModelResponse(text=json.dumps(_valid_verdict())),
        ],
    )

    out_dir = tmp_path / "budget-out"
    res = run_deep_eval(
        scenarios_path=scenarios_path,
        out_dir=out_dir,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
        max_spend=0.05,
    )
    summary = res["summary"]
    assert summary["budget_exceeded"] is True
    assert summary["failed"] is True
    assert summary["scenarios_requested"] == 2
    assert summary["scenarios_completed"] == 1
    assert len(ans.calls) == 1
    assert len(jdg.calls) == 1
    assert "HALTED" in (out_dir / "report.md").read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        refuse_if_failed(summary)
    assert exc.value.code == 1


def test_non_positive_max_spend_refused_before_llm(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "s.jsonl",
        [
            {
                "id": "s-1",
                "title": "Test",
                "turns": ["Hi"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    with pytest.raises(DeepEvalConfigError, match="--max-spend"):
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "out",
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            answer_llm=StubLLM("claude-sonnet-5-5", []),
            judge_llm=StubLLM("claude-opus-5-5", []),
            max_spend=0.0,
        )


# -- 4. Per-turn tool-call cap ----------------------------------------------


def test_per_turn_tool_call_cap(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "cap.jsonl",
        [
            {
                "id": "cap-01",
                "title": "Tool cap test",
                "turns": ["Turn 1", "Turn 2"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )

    # Cap per turn = 2.
    # Turn 1 requests 4 calls -> 2 execute, 2 capped (per_turn).
    # Turn 2 requests 2 calls -> both execute, because the cap resets for each turn.
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("c1", "find_concepts", {"query": "calibration"}),
                    ToolUseCall("c2", "get_card", {"card_id": "widget-core/calibration-routine"}),
                    ToolUseCall("c3", "find_concepts", {"query": "retry"}),
                    ToolUseCall("c4", "get_card", {"card_id": "widget-core/retry-queues"}),
                ),
                stop_reason="tool_use",
            ),
            ModelResponse(text="Turn 1 done after cap."),
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("c5", "find_records", {"query": "WID_RETRY_QUEUE"}),
                    ToolUseCall("c6", "get_record", {"record_id": "widget-core/doc/calibration-guide@v1"}),
                ),
                stop_reason="tool_use",
            ),
            ModelResponse(text="Turn 2 done."),
        ],
    )
    jdg = StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))])

    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "cap-out",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
        max_tool_calls_per_turn=2,
    )
    row = res["results"][0]
    assert row["total_tool_calls"] == 4
    assert row["capped_tool_calls"] == 2
    assert [tc["cap_reason"] for tc in row["tool_trace"]] == [
        None,
        None,
        "per_turn",
        "per_turn",
        None,
        None,
    ]
    assert row["turns"][0]["tool_calls"] == 2
    assert row["turns"][1]["tool_calls"] == 2


# -- 5. empty_model_roles refusal & malformed judge JSON --------------------------------------


def test_empty_model_roles_refuses_on_empty_answer_or_empty_judge(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "empty.jsonl",
        [
            {
                "id": "e-01",
                "title": "Empty model check",
                "turns": ["Question?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )

    # Case A: empty answer model
    out_a = tmp_path / "out-empty-answer"
    res_a = run_deep_eval(
        scenarios_path=sc,
        out_dir=out_a,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=StubLLM("claude-sonnet-5-5", [ModelResponse(text="   ")]),
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))]),
    )
    assert res_a["results"][0]["answer_empty"] is True
    assert res_a["results"][0]["overall_pass"] is False
    assert empty_model_roles(res_a["summary"]) == [("answer", 1)]
    assert res_a["summary"]["failed"] is True
    assert (out_a / "summary.json").is_file()
    with pytest.raises(SystemExit) as exc_a:
        refuse_if_failed(res_a["summary"])
    assert exc_a.value.code == 1

    # Case B: empty judge model
    out_b = tmp_path / "out-empty-judge"
    res_b = run_deep_eval(
        scenarios_path=sc,
        out_dir=out_b,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=StubLLM("claude-sonnet-5-5", [ModelResponse(text="Real answer.")]),
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text="")]),
    )
    assert res_b["results"][0]["judge_empty"] is True
    assert res_b["results"][0]["overall_pass"] is False
    assert empty_model_roles(res_b["summary"]) == [("judge", 1)]
    assert res_b["summary"]["failed"] is True
    with pytest.raises(SystemExit) as exc_b:
        refuse_if_failed(res_b["summary"])
    assert exc_b.value.code == 1


@pytest.mark.parametrize(
    "bad_reply",
    [
        "not json at all",
        '{"dimensions": {}}',
        json.dumps({**_valid_verdict(), "overall_pass": "yes"}),
        json.dumps(
            {
                **_valid_verdict(),
                "dimensions": {
                    **_valid_verdict()["dimensions"],
                    "implementation_depth": {"score": True, "pass": True, "reason": "bool not int"},
                },
            }
        ),
    ],
)
def test_malformed_judge_json_never_passes(tmp_path, bad_reply):
    verdict, is_empty, err = parse_judge_verdict(bad_reply, deep_eval.DEFAULT_SCORED_DIMENSIONS)
    assert verdict is None
    assert is_empty is False
    assert err is not None

    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "malformed.jsonl",
        [
            {
                "id": "m-01",
                "title": "Malformed judge JSON",
                "turns": ["Question?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-malformed",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=StubLLM("claude-sonnet-5-5", [ModelResponse(text="Answer.")]),
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=bad_reply)]),
    )
    assert res["results"][0]["overall_pass"] is False
    assert res["results"][0]["judge_error"] is not None
    assert res["summary"]["judge_errors"] == 1
    assert res["summary"]["failed"] is True
    with pytest.raises(SystemExit) as exc:
        refuse_if_failed(res["summary"])
    assert exc.value.code == 1


def test_judge_self_reported_pass_and_count_are_derived_not_trusted():
    dims = deep_eval.DEFAULT_SCORED_DIMENSIONS
    reply = _valid_verdict(score=5, hallucinations=["invented endpoint /v9/foo"])
    reply["hallucination_count"] = 0
    reply["overall_pass"] = True
    reply["dimensions"][dims[0]] = {"score": 2, "pass": True, "reason": "weak"}

    verdict, is_empty, err = parse_judge_verdict(json.dumps(reply), dims)

    assert (is_empty, err) == (False, None)
    assert verdict is not None
    assert verdict["hallucination_count"] == 1
    assert verdict["dimensions"][dims[0]]["pass"] is False
    assert verdict["overall_pass"] is False


def test_judge_verdict_with_all_dimensions_passing_and_no_hallucinations_passes():
    reply = _valid_verdict(score=4)
    reply["overall_pass"] = False
    verdict, _, err = parse_judge_verdict(json.dumps(reply), deep_eval.DEFAULT_SCORED_DIMENSIONS)
    assert err is None
    assert verdict is not None
    assert verdict["overall_pass"] is True


def test_http_client_reports_non_retryable_api_error_without_retrying(monkeypatch):
    calls: list[int] = []

    def _fake_post(url, *, headers, json, timeout):
        calls.append(1)
        return httpx.Response(
            404,
            json={"type": "error", "error": {"type": "not_found_error", "message": "model: nope"}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", _fake_post)
    monkeypatch.setattr(deep_eval.time, "sleep", lambda _s: None)
    client = AnthropicHTTPClient("sk-ant-test", "nope", base_url="https://api.example.invalid")

    resp = client.create(system="s", messages=[{"role": "user", "content": "hi"}])

    assert len(calls) == 1
    assert resp.stop_reason == "error"
    assert resp.text == ""
    assert resp.error == "HTTP 404: model: nope"


def test_http_client_retries_rate_limit_and_server_errors_then_succeeds(monkeypatch):
    statuses = [429, 503]

    def _fake_post(url, *, headers, json, timeout):
        request = httpx.Request("POST", url)
        if statuses:
            return httpx.Response(statuses.pop(0), json={"error": {"message": "busy"}}, request=request)
        return httpx.Response(
            200,
            json={"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}], "usage": {}},
            request=request,
        )

    monkeypatch.setattr(httpx, "post", _fake_post)
    monkeypatch.setattr(deep_eval.time, "sleep", lambda _s: None)
    client = AnthropicHTTPClient("sk-ant-test", "m", base_url="https://api.example.invalid")

    resp = client.create(system="s", messages=[{"role": "user", "content": "hi"}])

    assert resp.error is None
    assert resp.text == "ok"


def test_http_client_with_empty_api_key_refuses_on_first_call_not_construction():
    client = AnthropicHTTPClient("  ", "m")
    with pytest.raises(deep_eval.DeepEvalConfigError, match="ANTHROPIC_API_KEY"):
        client.create(system="s", messages=[{"role": "user", "content": "hi"}])


def test_api_error_is_recorded_stops_the_scenario_and_is_named_by_the_refusal(tmp_path, capsys):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "apierr.jsonl",
        [
            {
                "id": "x-01",
                "title": "API error",
                "turns": ["First?", "Second?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM(
        "typo-model",
        [ModelResponse(text="", stop_reason="error", error="HTTP 404: model: typo-model")],
    )
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-apierr",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))]),
    )
    row = res["results"][0]
    assert len(ans.calls) == 1
    assert row["answer_error"] == "HTTP 404: model: typo-model"
    assert row["turns"][0]["error"] == "HTTP 404: model: typo-model"
    assert len(row["turns"]) == 1
    assert row["overall_pass"] is False
    assert res["summary"]["model_errors"] == {"answer": "HTTP 404: model: typo-model"}
    with pytest.raises(SystemExit):
        refuse_if_failed(res["summary"])
    assert "HTTP 404: model: typo-model" in capsys.readouterr().err


def test_api_error_after_a_preamble_round_is_an_absent_measurement(tmp_path, capsys):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "preamble.jsonl",
        [
            {
                "id": "p-01",
                "title": "Error after preamble",
                "turns": ["First?", "Second?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="Let me look that up.",
                tool_calls=(ToolUseCall("c1", "find_concepts", {"query": "calibration"}),),
                stop_reason="tool_use",
            ),
            ModelResponse(text="", stop_reason="error", error="HTTP 429: rate limited"),
        ],
    )
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-preamble",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))]),
    )
    row = res["results"][0]
    assert row["turns"][0]["assistant"] == ""
    assert row["answer_empty"] is True
    assert row["verdict"] is None
    assert row["judge_empty"] is False
    assert res["summary"]["judge_empty"] == 0
    assert res["summary"]["total_gaps"] == 0
    assert res["summary"]["dimension_mean_score"] == {d: 0.0 for d in deep_eval.DEFAULT_SCORED_DIMENSIONS}
    assert row["overall_pass"] is False
    assert res["summary"]["failed"] is True
    with pytest.raises(SystemExit) as exc:
        refuse_if_failed(res["summary"])
    assert exc.value.code == 1
    assert "HTTP 429: rate limited" in capsys.readouterr().err


def test_missing_api_key_leaves_a_prior_results_file_untouched(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "nokey.jsonl",
        [
            {
                "id": "k-01",
                "title": "No key",
                "turns": ["Hi"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    out = tmp_path / "out-nokey"
    out.mkdir()
    (out / "results.jsonl").write_text('{"id": "prior"}\n', encoding="utf-8")

    with pytest.raises(deep_eval.DeepEvalConfigError, match="ANTHROPIC_API_KEY"):
        run_deep_eval(
            scenarios_path=sc,
            out_dir=out,
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            answer_llm=AnthropicHTTPClient("", "claude-sonnet-5-5"),
            judge_llm=AnthropicHTTPClient("", "claude-opus-5-5"),
        )

    assert (out / "results.jsonl").read_text(encoding="utf-8") == '{"id": "prior"}\n'


def test_round_exhaustion_is_not_an_empty_model_and_never_passes(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "exhaust.jsonl",
        [
            {
                "id": "r-01",
                "title": "Round exhaustion",
                "turns": ["Question?"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    looping = [
        ModelResponse(
            text="",
            tool_calls=(ToolUseCall(f"c{i}", "find_concepts", {"query": "calibration"}),),
            stop_reason="tool_use",
        )
        for i in range(3)
    ]
    ans = StubLLM("claude-sonnet-5-5", looping)
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-exhaust",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))]),
        max_tool_calls_per_turn=1,
    )
    row = res["results"][0]
    assert len(ans.calls) == 3
    assert row["rounds_exhausted"] is True
    assert row["turns"][0]["rounds_exhausted"] is True
    assert row["answer_empty"] is False
    assert row["overall_pass"] is False
    assert res["summary"]["rounds_exhausted"] == 1
    assert empty_model_roles(res["summary"]) == []
    assert res["summary"]["failed"] is False


# -- 6. Path-traversal refusal & pre-flight corpus validation ---------------------------------


@pytest.mark.parametrize(
    "bad_ref",
    [
        "../outside.txt",
        "sources/../../outside.txt",
        "/etc/passwd",
        "sources\\widget-core\\retry-limits.md",
        "sources/./widget-core/retry-limits.md",
    ],
)
def test_path_traversal_on_raw_source_refs_is_refused(tmp_path, bad_ref):
    paths = _seed_synthetic_corpus(tmp_path)
    (tmp_path / "outside.txt").write_text("TOP SECRET", encoding="utf-8")

    with pytest.raises(DeepEvalConfigError):
        load_raw_sources([bad_ref], corpus_root=paths["corpus"])


def test_symlink_escape_and_symlink_into_clients_are_refused(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("ESCAPED", encoding="utf-8")

    escape_link = paths["corpus"] / "sources" / "widget-core" / "escape.md"
    escape_link.symlink_to(outside)
    with pytest.raises(DeepEvalConfigError, match="path traversal"):
        load_raw_sources(["sources/widget-core/escape.md"], corpus_root=paths["corpus"])

    client_link = paths["corpus"] / "sources" / "widget-core" / "sneaky-client.md"
    client_link.symlink_to(paths["clients"] / "acme-erp" / "raw-note.md")
    with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR isolation"):
        load_raw_sources(
            ["sources/widget-core/sneaky-client.md"],
            corpus_root=paths["corpus"],
            client=None,
        )


def test_file_refs_honor_a_configured_clients_dir_with_a_non_default_name(tmp_path):
    corpus = tmp_path / "corpus"
    (corpus / "client-memory" / "acme").mkdir(parents=True)
    (corpus / "client-memory" / "beta-corp").mkdir(parents=True)
    (corpus / "shared").mkdir()
    (corpus / "client-memory" / "acme" / "notes.md").write_text("ACME NOTES", encoding="utf-8")
    (corpus / "client-memory" / "beta-corp" / "x.md").write_text("BETA NOTES", encoding="utf-8")
    (corpus / "shared" / "ok.md").write_text("SHARED", encoding="utf-8")
    clients_root = corpus / "client-memory"

    for ref in ("client-memory/acme/notes.md", "client-memory/beta-corp/x.md"):
        with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR isolation"):
            deep_eval._validate_relative_source_path(
                ref, corpus, client=None, clients_root=clients_root
            )

    own = deep_eval._validate_relative_source_path(
        "client-memory/acme/notes.md", corpus, client="acme", clients_root=clients_root
    )
    assert own.read_text(encoding="utf-8") == "ACME NOTES"
    with pytest.raises(DeepEvalConfigError, match="outside --client='acme' scope"):
        deep_eval._validate_relative_source_path(
            "client-memory/beta-corp/x.md", corpus, client="acme", clients_root=clients_root
        )
    shared = deep_eval._validate_relative_source_path(
        "shared/ok.md", corpus, client=None, clients_root=clients_root
    )
    assert shared.read_text(encoding="utf-8") == "SHARED"


def test_shared_run_refuses_file_ref_into_configured_clients_dir_before_any_llm_call(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    renamed = paths["corpus"] / "client-memory"
    (renamed / "acme").mkdir(parents=True)
    (renamed / "acme" / "notes.md").write_text("ACME NOTES", encoding="utf-8")
    sc = _write_scenarios(
        paths["eval"] / "renamed.jsonl",
        [
            {
                "id": "n-01",
                "title": "Renamed clients dir",
                "turns": ["Read notes."],
                "raw_source_refs": ["client-memory/acme/notes.md"],
            }
        ],
    )
    ans = StubLLM("claude-sonnet-5-5", [])
    jdg = StubLLM("claude-opus-5-5", [])
    with pytest.raises(DeepEvalConfigError, match="CLIENTS_DIR isolation"):
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "out-renamed",
            concepts_dir=paths["concepts"],
            records_dir=paths["records"],
            clients_dir=renamed,
            corpus_root=paths["corpus"],
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert ans.calls == [] and jdg.calls == []


def test_judge_sees_full_opened_card_text_and_labels_any_truncated_excerpt(tmp_path, monkeypatch):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "fulltext.jsonl",
        [
            {
                "id": "f-01",
                "title": "Full card text",
                "turns": ["Open the card."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("c1", "get_card", {"card_id": "widget-core/calibration-routine"}),
                    ToolUseCall("c2", "find_concepts", {"query": "calibration"}),
                ),
                stop_reason="tool_use",
            ),
            ModelResponse(text="Done."),
        ],
    )
    jdg = StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))])
    monkeypatch.setattr(deep_eval, "TOOL_TRACE_EXCERPT_CHARS", 10)
    run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-fulltext",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
    )
    prompt = jdg.calls[0]["messages"][0]["content"]
    assert "Widget Core calibrates sensors at shift start using `calibration.retry.max`." in prompt
    assert "[truncated: shown 10 of " in prompt
    assert prompt.count("[truncated: shown") == 1


def test_judge_gets_a_card_longer_than_any_excerpt_cap_whole_and_true_lengths_for_cut_results(
    tmp_path, monkeypatch
):
    paths = _seed_synthetic_corpus(tmp_path)
    tail = "TAIL_MARKER_AT_THE_VERY_END"
    (paths["concepts"] / "widget-core" / "huge-card.md").write_text(
        "---\n"
        "title: Huge Card\n"
        "description: A very long card.\n"
        "product: widget-core\n"
        "type: concept\n"
        "related: []\n"
        "sources: []\n"
        "---\n" + ("filler line for length. " * 4000) + tail + "\n",
        encoding="utf-8",
    )
    sc = _write_scenarios(
        paths["eval"] / "huge.jsonl",
        [
            {
                "id": "h-01",
                "title": "Huge card",
                "turns": ["Open the huge card."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="",
                tool_calls=(
                    ToolUseCall("c1", "get_card", {"card_id": "widget-core/huge-card"}),
                    ToolUseCall("c2", "find_concepts", {"query": "calibration"}),
                ),
                stop_reason="tool_use",
            ),
            ModelResponse(text="Done."),
        ],
    )
    jdg = StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))])
    monkeypatch.setattr(deep_eval, "TOOL_TRACE_EXCERPT_CHARS", 10)
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "out-huge",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
    )
    trace = res["results"][0]["tool_trace"]
    card_call, find_call = trace
    assert card_call["result_chars"] > 90_000
    assert card_call["result_chars"] == len(card_call["result_excerpt"])
    prompt = jdg.calls[0]["messages"][0]["content"]
    assert tail in prompt
    assert f"[truncated: shown 10 of {find_call['result_chars']} chars]" in prompt
    assert prompt.count("[truncated: shown") == 1


def test_get_db_object_accepts_only_its_declared_object_id_argument(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    executor = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
    )
    _, declared, _ = executor.execute(
        "get_db_object", {"object_id": "widget-core/db/tables/CALIBRATION_JOB"}
    )
    _, alias, _ = executor.execute(
        "get_db_object", {"card_id": "widget-core/db/tables/CALIBRATION_JOB"}
    )
    assert "CALIBRATION_JOB" in declared
    assert alias.startswith("No database object found")


def test_gap_with_raw_source_path_instead_of_raw_source_ref_is_malformed():
    reply = _valid_verdict(
        gaps=[{"raw_source_path": "a", "missing_detail": "d", "severity": "low"}]
    )
    verdict, _, err = parse_judge_verdict(json.dumps(reply), deep_eval.DEFAULT_SCORED_DIMENSIONS)
    assert verdict is None
    assert err is not None and "raw_source_ref" in err


def test_preflight_refuses_missing_concepts_dir_and_missing_records_dir(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "s.jsonl",
        [
            {
                "id": "p-01",
                "title": "Preflight",
                "turns": ["Hi"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM("claude-sonnet-5-5", [])
    jdg = StubLLM("claude-opus-5-5", [])

    # Missing CONCEPTS_DIR
    with pytest.raises(SystemExit) as exc_c:
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "o1",
            concepts_dir=tmp_path / "missing-concepts",
            records_dir=paths["records"],
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert "CONCEPTS_DIR" in str(exc_c.value)

    # Empty CONCEPTS_DIR (no cards)
    empty_concepts = tmp_path / "empty-concepts"
    empty_concepts.mkdir()
    with pytest.raises(SystemExit) as exc_e:
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "o2",
            concepts_dir=empty_concepts,
            records_dir=paths["records"],
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert "CONCEPTS_DIR" in str(exc_e.value)

    # Missing RECORDS_DIR when record refs are used
    with pytest.raises(DeepEvalConfigError, match="RECORDS_DIR"):
        run_deep_eval(
            scenarios_path=sc,
            out_dir=tmp_path / "o3",
            concepts_dir=paths["concepts"],
            records_dir="",
            answer_llm=ans,
            judge_llm=jdg,
        )
    assert ans.calls == [] and jdg.calls == []


def test_load_scenarios_validates_schema(tmp_path):
    bad = _write_scenarios(
        tmp_path / "dup.jsonl",
        [
            {"id": "d1", "title": "A", "turns": ["Q"], "raw_source_refs": ["x.md"]},
            {"id": "d1", "title": "B", "turns": ["Q"], "raw_source_refs": ["x.md"]},
        ],
    )
    with pytest.raises(DeepEvalConfigError, match="duplicate"):
        load_scenarios(bad)


# -- 7. CLI entrypoint & offline AnthropicHTTPClient adapter ----------------------------------


def test_cli_entrypoints_and_startup_refusal(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "cli.jsonl",
        [
            {
                "id": "cli-01",
                "title": "CLI check",
                "turns": ["Hi"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )

    # Installed console script `hiveserve eval-deep --help`
    bindir = str(Path(sys.executable).parent)
    exe = shutil.which("hiveserve", path=bindir)
    assert exe, "hiveserve console script is not installed in this environment"

    r_help = subprocess.run([exe, "eval-deep", "--help"], capture_output=True, text=True, check=False)
    assert r_help.returncode == 0
    assert "--max-spend" in r_help.stdout
    assert "--max-tool-calls-per-turn" in r_help.stdout

    # Module entrypoint `python -m hiveserve.deep_eval --help`
    r_mod = subprocess.run(
        [sys.executable, "-m", "hiveserve.deep_eval", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_mod.returncode == 0
    assert "--max-spend" in r_mod.stdout

    # Unset CONCEPTS_DIR refuses cleanly in one line without a traceback
    env = {k: v for k, v in os.environ.items() if k not in ("CONCEPTS_DIR", "ANTHROPIC_API_KEY")}
    env["RECORDS_DIR"] = str(paths["records"])
    r_refuse = subprocess.run(
        [exe, "eval-deep", str(sc), "--out", str(tmp_path / "cli-out")],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        check=False,
    )
    assert r_refuse.returncode == 1
    assert "Traceback" not in r_refuse.stderr
    assert "CONCEPTS_DIR" in r_refuse.stderr

    # run_cli with injected stubs works end to end
    import argparse

    parser = argparse.ArgumentParser()
    deep_eval.add_cli_arguments(parser)
    args = parser.parse_args([str(sc), "--out", str(tmp_path / "cli-stub-out")])
    settings = Settings(
        _env_file=None,
        concepts_dir=str(paths["concepts"]),
        records_dir=str(paths["records"]),
        clients_dir=str(paths["clients"]),
    )
    out = run_cli(
        args,
        settings=settings,
        answer_llm=StubLLM("claude-sonnet-5-5", [ModelResponse(text="CLI answer.")]),
        judge_llm=StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))]),
    )
    assert out["summary"]["overall_pass"] == 1
    assert out["summary"]["clients_dir_isolated"] is True


def test_anthropic_http_client_parses_response_and_hides_api_key(monkeypatch):
    secret_key = "sk-ant-test-never-log-this-value"
    captured: dict[str, Any] = {}

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "stop_reason": "tool_use",
                "content": [
                    {"type": "text", "text": "Checking cards."},
                    {"type": "tool_use", "id": "tu_1", "name": "find_concepts", "input": {"query": "widget"}},
                ],
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 45,
                    "cache_creation_input_tokens": 10,
                    "cache_read_input_tokens": 5,
                },
            }

    def _fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout
        return _FakeResp()

    monkeypatch.setattr(httpx, "post", _fake_post)

    client = AnthropicHTTPClient(secret_key, "claude-sonnet-5-5", base_url="https://api.example.invalid")
    assert secret_key not in repr(client)

    resp = client.create(
        system="System text",
        messages=[{"role": "user", "content": "Hello"}],
        tools=[{"name": "find_concepts", "description": "search", "input_schema": {"type": "object"}}],
    )
    assert captured["url"] == "https://api.example.invalid/v1/messages"
    assert captured["headers"]["x-api-key"] == secret_key
    assert "temperature" not in captured["json"]
    assert resp.text == "Checking cards."
    assert resp.stop_reason == "tool_use"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "find_concepts"
    assert resp.usage == TokenUsage(
        input_tokens=120,
        output_tokens=45,
        cache_creation_input_tokens=10,
        cache_read_input_tokens=5,
    )


# -- 8. Pillar 3 retrieval wiring, ephemeral prompt caching, tool schemas & pricing -----------


def test_find_concepts_passes_records_dir_and_routes_cited_record_exact_identifiers(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    # Add an exact identifier that lives ONLY in the cited source record, not in any card text.
    _write_doc_record(
        paths["records"] / "widget-core",
        "widget-core",
        "calibration-guide",
        "v1",
        "Calibration fails with error `ZXQ_DRIFT_FAULT_771` when sensor drift exceeds 2%.",
    )
    # Add a second shared record NOT cited by calibration-routine.
    _write_doc_record(
        paths["records"] / "widget-core",
        "widget-core",
        "other-manual",
        "v1",
        "Unrelated diagnostic code `ZXQ_UNCITED_CODE_552`.",
    )

    executor = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        clients_dir=paths["clients"],
        records_dir=paths["records"],
        client=None,
    )
    _, hits_json, _ = executor.execute("find_concepts", {"query": "ZXQ_DRIFT_FAULT_771"})
    hits = json.loads(hits_json)
    assert hits, "expected cited-record exact identifier to route to owning concept card"
    assert hits[0]["id"] == "widget-core/calibration-routine"

    # An identifier in an uncited record does not route to calibration-routine.
    _, uncited_json, _ = executor.execute("find_concepts", {"query": "ZXQ_UNCITED_CODE_552"})
    assert json.loads(uncited_json) == []

    # Without records_dir, the identifier only in the source record does not match any card.
    executor_no_records = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        records_dir="",
        client=None,
    )
    _, no_rec_json, _ = executor_no_records.execute("find_concepts", {"query": "ZXQ_DRIFT_FAULT_771"})
    assert json.loads(no_rec_json) == []


def test_find_records_card_id_scopes_to_cited_records_and_enforces_client_isolation(tmp_path):
    paths = _seed_synthetic_corpus(tmp_path)
    # Add a second shared record containing the same token, NOT cited by calibration-routine.
    _write_doc_record(
        paths["records"] / "widget-core",
        "widget-core",
        "secondary-guide",
        "v1",
        "Secondary guide also mentions `WID_RETRY_QUEUE` for batch workers.",
    )
    # Update client memory cards to cite their respective client records.
    for cname, secret in (("acme-erp", "ACME_SECRET_TOKEN_991"), ("beta-corp", "BETA_SECRET_TOKEN_882")):
        (paths["clients"] / cname / "memory" / "override.md").write_text(
            f"---\ntitle: {cname} Override\ndescription: Client memory for {cname} calibration.\n"
            f"type: memory\nproduct: widget-core\nstatus: approved\n"
            f"sources:\n  - {cname}/doc/client-spec@v1\n---\n"
            f"Confidential marker: {secret}\n",
            encoding="utf-8",
        )

    # 1. Shared-only executor: card_id scopes strictly to calibration-guide, excluding secondary-guide.
    shared_exec = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        clients_dir=paths["clients"],
        records_dir=paths["records"],
        client=None,
    )
    _, unscoped_json, _ = shared_exec.execute("find_records", {"query": "WID_RETRY_QUEUE"})
    unscoped_records = {h["record"] for h in json.loads(unscoped_json)}
    assert unscoped_records == {"widget-core/doc/calibration-guide", "widget-core/doc/secondary-guide"}

    _, scoped_json, _ = shared_exec.execute(
        "find_records",
        {"query": "WID_RETRY_QUEUE", "card_id": "widget-core/calibration-routine"},
    )
    scoped_hits = json.loads(scoped_json)
    assert scoped_hits
    assert {h["record"] for h in scoped_hits} == {"widget-core/doc/calibration-guide"}

    # Shared-only executor refuses a client card_id (fail-closed, empty hits).
    _, blocked_shared_json, _ = shared_exec.execute(
        "find_records",
        {"query": "ACME_SECRET_TOKEN_991", "card_id": "clients/acme-erp/memory/override"},
    )
    assert json.loads(blocked_shared_json) == []

    # 2. Client-scoped executor: own client card_id resolves own record; other client is refused.
    acme_exec = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        clients_dir=paths["clients"],
        records_dir=paths["records"],
        client="acme-erp",
    )
    _, own_json, _ = acme_exec.execute(
        "find_records",
        {"query": "ACME_SECRET_TOKEN_991", "card_id": "clients/acme-erp/memory/override"},
    )
    own_hits = json.loads(own_json)
    assert own_hits
    assert {h["record"] for h in own_hits} == {"acme-erp/doc/client-spec"}

    _, cross_client_json, _ = acme_exec.execute(
        "find_records",
        {"query": "BETA_SECRET_TOKEN_882", "card_id": "clients/beta-corp/memory/override"},
    )
    assert json.loads(cross_client_json) == []


def test_anthropic_http_client_attaches_ephemeral_cache_control_without_mutating_inputs(monkeypatch):
    sent_bodies: list[dict[str, Any]] = []

    def _fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float):
        sent_bodies.append(json)
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "cached ok"}],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cache_creation_input_tokens": 400,
                    "cache_read_input_tokens": 1000,
                },
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", _fake_post)
    client = AnthropicHTTPClient("sk-ant-test", "claude-sonnet-5-5", base_url="https://api.example.invalid")

    tools_in: list[dict[str, Any]] = [
        {"name": "find_concepts", "description": "search cards", "input_schema": {"type": "object"}},
        {"name": "get_record", "description": "read record", "input_schema": {"type": "object"}},
    ]
    messages_str: list[dict[str, Any]] = [
        {"role": "user", "content": "First question"},
    ]

    # Call 1: string user message + two tools
    resp1 = client.create(system="System prompt text", messages=messages_str, tools=tools_in)
    assert resp1.text == "cached ok"

    body1 = sent_bodies[0]
    assert body1["system"] == [
        {
            "type": "text",
            "text": "System prompt text",
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert "cache_control" not in body1["tools"][0]
    assert body1["tools"][1]["cache_control"] == {"type": "ephemeral"}
    assert body1["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "First question",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ]
    # Inputs must not be mutated in place
    assert "cache_control" not in tools_in[0]
    assert "cache_control" not in tools_in[1]
    assert messages_str == [{"role": "user", "content": "First question"}]

    # Call 2: multi-turn conversation ending in tool_result list blocks
    messages_multi: list[dict[str, Any]] = [
        {"role": "user", "content": "First question"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "tu_1", "name": "find_concepts", "input": {"query": "x"}}],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": [{"type": "text", "text": "r1"}]},
                {"type": "tool_result", "tool_use_id": "tu_2", "content": [{"type": "text", "text": "r2"}]},
            ],
        },
    ]
    client.create(system="System prompt text", messages=messages_multi, tools=tools_in)
    body2 = sent_bodies[1]
    # Earlier user message has no cache_control; only the final block of the latest user message does.
    assert body2["messages"][0] == {"role": "user", "content": "First question"}
    assert "cache_control" not in body2["messages"][2]["content"][0]
    assert body2["messages"][2]["content"][1]["cache_control"] == {"type": "ephemeral"}
    # Caller's tool_result dicts must remain unmutated
    assert "cache_control" not in messages_multi[2]["content"][0]
    assert "cache_control" not in messages_multi[2]["content"][1]

    # Call 3: single-shot judge call omits tools and caches only the stable system prompt
    client.create(
        system="Judge system",
        messages=[{"role": "user", "content": "Grade this"}],
        tools=None,
        json_schema={"type": "object"},
    )
    body3 = sent_bodies[2]
    assert "tools" not in body3
    assert body3["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body3["messages"] == [{"role": "user", "content": "Grade this"}]

    # Call 4: a multi-turn call without tools still caches system + latest user message
    client.create(system="Chat system", messages=[{"role": "user", "content": "Hello"}], tools=None)
    body4 = sent_bodies[3]
    assert "tools" not in body4
    assert body4["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body4["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_spend_tracker_prices_cache_tokens_and_records_per_scenario_and_summary_usage(tmp_path):
    # Verify updated default rates
    assert deep_eval.MODEL_PRICES["claude-sonnet-5-5"] == (2.0, 10.0)
    assert deep_eval.MODEL_PRICES["claude-opus-5-5"] == (4.0, 20.0)
    assert deep_eval.resolve_model_price("claude-sonnet-5-5") == (2.0, 10.0)
    assert deep_eval.resolve_model_price("claude-opus-5-5") == (4.0, 20.0)

    # Verify exact cache write (1.25x input) and cache read (0.05x input on the 5.5 models) math
    tracker = deep_eval.SpendTracker(cap=50.0)
    sonnet_cost = tracker.charge(
        "claude-sonnet-5-5",
        TokenUsage(
            input_tokens=100_000,
            output_tokens=50_000,
            cache_creation_input_tokens=200_000,
            cache_read_input_tokens=1_000_000,
        ),
    )
    # 100k*$2 + 200k*$2*1.25 + 1M*$2*0.05 + 50k*$10 = $0.20 + $0.50 + $0.10 + $0.50 = $1.30
    assert sonnet_cost == pytest.approx(1.30)

    opus_cost = tracker.charge(
        "claude-opus-5-5",
        TokenUsage(
            input_tokens=100_000,
            output_tokens=25_000,
            cache_creation_input_tokens=100_000,
            cache_read_input_tokens=500_000,
        ),
    )
    # 100k*$4 + 100k*$4*1.25 + 500k*$4*0.05 + 25k*$20 = $0.40 + $0.50 + $0.10 + $0.50 = $1.50
    assert opus_cost == pytest.approx(1.50)
    assert tracker.total == pytest.approx(2.80)
    assert tracker.tokens["claude-sonnet-5-5"] == {
        "input": 100_000,
        "cache_write": 200_000,
        "cache_read": 1_000_000,
        "output": 50_000,
        "calls": 1,
    }

    # Older models keep the 0.10x cache-read factor; the 5.5 models keep 0.05x under a price override.
    reads = TokenUsage(cache_read_input_tokens=1_000_000)
    assert deep_eval.usage_cost("claude-sonnet-4-5", reads) == pytest.approx(0.30)
    assert deep_eval.usage_cost(
        "claude-sonnet-5-5", reads, custom_prices={"claude-sonnet-5-5": (2.0, 10.0)}
    ) == pytest.approx(0.10)
    assert deep_eval.usage_cost(
        "claude-opus-5-5", reads, custom_prices={"claude-opus-5-5": (4.0, 20.0)}
    ) == pytest.approx(0.20)
    assert deep_eval.usage_cost(
        "claude-sonnet-4-5", reads, custom_prices={"claude-sonnet-4-5": (5.0, 25.0)}
    ) == pytest.approx(0.50)

    # Verify summary.json and report.md record cache usage cleanly
    paths = _seed_synthetic_corpus(tmp_path)
    sc = _write_scenarios(
        paths["eval"] / "cache_usage.jsonl",
        [
            {
                "id": "cu-01",
                "title": "Cache usage scenario",
                "turns": ["Turn 1", "Turn 2"],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM(
        "claude-sonnet-5-5",
        [
            ModelResponse(
                text="Answer 1",
                usage=TokenUsage(
                    input_tokens=1000,
                    output_tokens=200,
                    cache_creation_input_tokens=4000,
                    cache_read_input_tokens=0,
                ),
            ),
            ModelResponse(
                text="Answer 2",
                usage=TokenUsage(
                    input_tokens=500,
                    output_tokens=300,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=4000,
                ),
            ),
        ],
    )
    jdg = StubLLM(
        "claude-opus-5-5",
        [
            ModelResponse(
                text=json.dumps(_valid_verdict()),
                usage=TokenUsage(
                    input_tokens=2000,
                    output_tokens=400,
                    cache_creation_input_tokens=1000,
                    cache_read_input_tokens=0,
                ),
            )
        ],
    )
    out_dir = tmp_path / "cache-usage-out"
    res = run_deep_eval(
        scenarios_path=sc,
        out_dir=out_dir,
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
    )
    row = json.loads((out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert "tokens_by_model" not in row
    assert res["summary"]["tokens_by_model"]["claude-sonnet-5-5"] == {
        "input": 1500,
        "cache_write": 4000,
        "cache_read": 4000,
        "output": 500,
        "calls": 2,
    }
    assert res["summary"]["tokens_by_model"]["claude-opus-5-5"] == {
        "input": 2000,
        "cache_write": 1000,
        "cache_read": 0,
        "output": 400,
        "calls": 1,
    }
    # Expected cost:
    # sonnet: (1500*2 + 4000*2*1.25 + 4000*2*0.05 + 500*10) / 1e6 = (3000 + 10000 + 400 + 5000) / 1e6 = 0.0184
    # opus: (2000*4 + 1000*4*1.25 + 400*20) / 1e6 = (8000 + 5000 + 8000) / 1e6 = 0.021
    assert row["cost_usd"] == pytest.approx(0.0394)
    assert res["summary"]["spend_usd"] == pytest.approx(0.0394)
    report_md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "4,000" in report_md


def test_tool_definitions_align_with_mcp_app_and_default_max_tokens_answer_is_8192(tmp_path):
    assert deep_eval.DEFAULT_MAX_TOKENS_ANSWER == 8192

    paths = _seed_synthetic_corpus(tmp_path)
    executor = RetrievalToolExecutor(
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        assets_dir=paths["assets"],
    )
    defs = {d["name"]: d for d in executor.tool_definitions()}

    mcp = build_mcp(
        Settings(
            _env_file=None,
            tool_profile="retrieval",
            concepts_dir=str(paths["concepts"]),
            records_dir=str(paths["records"]),
            assets_dir=str(paths["assets"]),
        ),
        None,
    )
    served = {t.name: t.input_schema for t in anyio.run(mcp.list_tools)}

    for name, schema in served.items():
        assert name in defs, name
        exposed = defs[name]["input_schema"]
        served_props = {k: v for k, v in schema.get("properties", {}).items() if k != "client"}
        assert set(exposed.get("properties", {})) == set(served_props), name
        assert set(exposed.get("required", [])) == set(schema.get("required", [])) - {"client"}, name
        for prop, spec in served_props.items():
            if "enum" in spec:
                assert exposed["properties"][prop].get("enum") == spec["enum"], (name, prop)

    # run_deep_eval passes max_tokens=8192 to answer_llm by default
    sc = _write_scenarios(
        paths["eval"] / "maxtok.jsonl",
        [
            {
                "id": "mt-01",
                "title": "Max tokens check",
                "turns": ["Summarize calibration."],
                "raw_source_refs": ["widget-core/doc/calibration-guide@v1"],
            }
        ],
    )
    ans = StubLLM("claude-sonnet-5-5", [ModelResponse(text="Calibration summary.")])
    jdg = StubLLM("claude-opus-5-5", [ModelResponse(text=json.dumps(_valid_verdict()))])
    run_deep_eval(
        scenarios_path=sc,
        out_dir=tmp_path / "maxtok-out",
        concepts_dir=paths["concepts"],
        records_dir=paths["records"],
        answer_llm=ans,
        judge_llm=jdg,
    )
    assert ans.calls[0]["max_tokens"] == 8192
