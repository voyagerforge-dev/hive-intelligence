"""Local synthetic retrieval experiment, not a production corpus or model benchmark.

Run from the repository root with ``python -m tests.serve.retrieval_evaluation``.
The fixture is the oracle; every measured rank comes from the public search tool.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import tempfile
import time
from pathlib import Path

import yaml

from hive.serve import tools
from hive.serve.resolver import _INDEX_CACHE

FIXTURE = Path(__file__).parent / "fixtures" / "body_recall" / "cases.json"
CATEGORIES = ("body", "title", "paraphrase")
NEGATIVES = ("neutrino axolotl", "???", "what is it in the and for")


def write_card(root: Path, cid: str, title: str, description: str, body: str) -> None:
    path = root / f"{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"title": title, "description": description, "product": "reference"}
    path.write_text("---\n" + yaml.safe_dump(fm) + "---\n" + body, encoding="utf-8")


def seed(root: Path, families: list[dict]) -> int:
    for row in families:
        write_card(root, f"guide-{row['id']}", row["title"], row["description"], row["body"])
        # More topical nonanswers than the served limit expose candidate starvation.
        for i in range(24):
            write_card(root, f"background-{row['id']}-{i:02}", f"{row['topic']} overview",
                       f"A catalogue of introductory {row['topic']} topics.",
                       "This page lists a topic but gives no instructions or measurements.")
        # Repeating a title in a long body must not displace its own reference card.
        write_card(root, f"archive-{row['id']}", "Reading archive", "A collection of headings.",
                   (row["title"] + ". ") * 1000)
    return len(families) * 26


def metrics(rows: list[dict]) -> dict:
    if not rows:
        raise ValueError("cannot score an empty category or split")
    ranks = [r["rank"] for r in rows]
    return {"n": len(rows),
            **{f"hit@{k}": sum(r is not None and r <= k for r in ranks) / len(rows)
               for k in (1, 5, 20)},
            "mrr@20": sum(1 / r for r in ranks if r is not None) / len(rows)}


def evaluate(fixture: Path, split: str) -> dict:
    raw = fixture.read_bytes()
    families = json.loads(raw)["families"]
    selected = [r for r in families if r["split"] == split]
    if not selected:
        raise ValueError("cannot evaluate an empty split")
    rows = []
    elapsed = []
    with tempfile.TemporaryDirectory(prefix="hive-recall-") as directory:
        root = Path(directory)
        cards = seed(root, families)
        try:
            started = time.perf_counter()
            tools.find_concepts(root, NEGATIVES[0])
            cold_ms = (time.perf_counter() - started) * 1000
            resolved = 0
            for family in selected:
                gold = f"guide-{family['id']}"
                bundle = tools.resolve_cards(root, [gold], depth=0)
                if bundle["card_ids"] != [gold] or family["body"] not in bundle["bundle"]:
                    raise ValueError("fixture answer does not resolve")
                resolved += 1
                for category in CATEGORIES:
                    started = time.perf_counter()
                    hits = tools.find_concepts(root, family[f"{category}_query"], limit=20)
                    elapsed.append((time.perf_counter() - started) * 1000)
                    ids = [hit["id"] for hit in hits]
                    rows.append({"id": f"{family['id']}-{category}", "family": family["id"],
                                 "category": category,
                                 "rank": ids.index(gold) + 1 if gold in ids else None})
            negative_hits = sum(len(tools.find_concepts(root, query)) for query in NEGATIVES)
        finally:
            _INDEX_CACHE.pop((str(root), "None"), None)
    return {"dataset_sha256": hashlib.sha256(raw).hexdigest(), "split": split,
            "provenance": "synthetic; not real-user distribution", "cards": cards,
            "resolved_answers": resolved, "rows": rows, "negative_hits": negative_hits,
            "categories": {category: metrics([r for r in rows if r["category"] == category])
                           for category in CATEGORIES},
            "timing_ms": {"cold": cold_ms, "warm_median": statistics.median(elapsed),
                          "warm_max": max(elapsed)}}


def compare(baseline: dict, candidate: dict) -> dict:
    if baseline["dataset_sha256"] != candidate["dataset_sha256"]:
        raise ValueError("dataset changed after the baseline")
    if baseline["split"] != candidate["split"]:
        raise ValueError("cannot compare different splits")
    before = {r["id"]: r for r in baseline["rows"]}
    after = {r["id"]: r for r in candidate["rows"]}
    if before.keys() != after.keys() or len(before) != len(baseline["rows"]) or len(after) != len(candidate["rows"]):
        raise ValueError("cases changed or duplicate case ids")
    for cid, row in before.items():
        if any(row[k] != after[cid][k] for k in ("category", "family")):
            raise ValueError("cases changed family or category")
    body = [cid for cid, row in before.items() if row["category"] == "body"]
    if not body:
        raise ValueError("empty body category")
    deltas = [(1 / after[cid]["rank"] if after[cid]["rank"] else 0)
              - (1 / before[cid]["rank"] if before[cid]["rank"] else 0) for cid in body]
    # One body question per family makes the paired resampling unit the topic, not a paraphrase.
    if len({before[cid]["family"] for cid in body}) != len(body):
        raise ValueError("body cases must have distinct families")
    rng = random.Random(73)
    means = sorted(statistics.mean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
    interval = [means[49], means[1949]]
    controls = [cid for cid, row in before.items() if row["category"] in ("title", "paraphrase")]
    regressions = [cid for cid in controls
                   if (after[cid]["rank"] or 21) > (before[cid]["rank"] or 21)]
    body_hit_delta = sum(after[cid]["rank"] is not None for cid in body) - sum(
        before[cid]["rank"] is not None for cid in body)
    accepted = (candidate["split"] == "heldout" and len(body) >= 20
                and len(controls) == 2 * len(body) and not regressions
                and body_hit_delta > 0 and interval[0] > 0 and candidate["negative_hits"] == 0)
    return {"accepted": accepted, "body_hit20_count_delta": body_hit_delta,
            "body_mrr20_delta": statistics.mean(deltas), "body_mrr20_delta_95ci": interval,
            "control_regressions": regressions,
            "limit": "Synthetic lexical retrieval only; not production retrieval quality."}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--split", choices=("development", "heldout"), default="development")
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if not args.fixture.is_file():
        parser.error("fixture must name an existing JSON file")
    result = evaluate(args.fixture, args.split)
    if args.baseline:
        result["comparison"] = compare(json.loads(args.baseline.read_text()), result)
    print(json.dumps(result, indent=2))
    if args.baseline and not result["comparison"]["accepted"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
