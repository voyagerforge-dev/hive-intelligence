import json
import subprocess
import sys

import pytest

from tests.serve import retrieval_evaluation as evaluation


def test_metrics_count_misses_and_rank_before_rounding():
    rows = [{"rank": rank} for rank in (1, 2, 6, 20, None)]
    assert evaluation.metrics(rows) == {
        "n": 5, "hit@1": 0.2, "hit@5": 0.4, "hit@20": 0.8,
        "mrr@20": pytest.approx((1 + 0.5 + 1 / 6 + 0.05) / 5),
    }
    with pytest.raises(ValueError, match="empty"):
        evaluation.metrics([])


def test_evaluation_uses_search_and_resolution(tmp_path):
    fixture = tmp_path / "cases.json"
    fixture.write_text(json.dumps({"families": [{
        "id": "example", "split": "development", "topic": "telescope",
        "title": "Telescope alignment", "description": "astronomy reflector setup",
        "body": "Cover the finder with a felt sleeve.",
        "body_query": "felt sleeve", "title_query": "Telescope alignment",
        "paraphrase_query": "astronomy reflector setup",
    }]}))
    result = evaluation.evaluate(fixture, "development")
    assert result["categories"]["title"]["hit@1"] == 1
    assert result["categories"]["paraphrase"]["hit@1"] == 1
    assert result["negative_hits"] == 0
    assert result["resolved_answers"] == 1
    assert result["dataset_sha256"]
    assert result["cards"] == 26
    assert len(result["rows"]) == 3
    assert all("question" not in row and "body" not in row for row in result["rows"])
    with pytest.raises(ValueError, match="empty"):
        evaluation.evaluate(fixture, "heldout")


def test_comparison_rejects_changed_cases_and_title_regression():
    rows = [{"id": f"h{i}-{category}", "family": f"h{i}", "category": category,
             "rank": None if category == "body" else 1} for i in range(20)
            for category in ("body", "title", "paraphrase")]
    baseline = {"dataset_sha256": "same", "split": "heldout", "rows": rows,
                "negative_hits": 0}
    improved = {**baseline, "rows": [{**r, "rank": 1} for r in rows]}
    assert evaluation.compare(baseline, improved)["accepted"] is True
    improved["rows"][1]["rank"] = 2
    assert evaluation.compare(baseline, improved)["accepted"] is False
    with pytest.raises(ValueError, match="dataset"):
        evaluation.compare(baseline, {**improved, "dataset_sha256": "changed"})
    with pytest.raises(ValueError, match="cases"):
        evaluation.compare(baseline, {**improved, "rows": improved["rows"][:-1]})


def test_cli_refuses_absent_fixture_without_scanning_cwd(tmp_path):
    result = subprocess.run([sys.executable, "-m", "tests.serve.retrieval_evaluation",
                             "--fixture", str(tmp_path / "absent.json")],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 2
    assert "fixture must name an existing JSON file" in result.stderr
    assert "Traceback" not in result.stderr
