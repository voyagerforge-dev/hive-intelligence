"""Calibrate the relevance floor on held-out labelled data, before any retrieval-quality claim.

    python -m hive.serve.calibrate <qa-set> [--records PATH] [--seed N] [--heldout-fraction F]
    python -m hive.serve.calibrate --replay PATH [--seed N]

`SYSTEMONE_RELEVANCE_FLOOR` ships as a placeholder, and the floor decides whether a relevance
model helps at all: `semantic.reorder` promotes only candidates judged at or above it, so a
floor set too high leaves a good model's ranking mostly unused and one set too low lets a weak
model reshuffle the deterministic order. This measures instead of assuming, in two steps.

1. RECORD (the only step that calls the model). For each labelled question the candidate union
   is built exactly as `find_concepts` builds it - facet routing, `build_union` with the
   layer's widths and the row's client and product scope - and judged ONCE through
   `SemanticLayer.judge_relevance`, the batched, privacy-projected path serving uses. Remote
   calls and their request-body bytes are counted per logical request (`CountingClient`); the
   wall time of each read is measured from facet routing through the judgment, so it includes
   building the union. A request's own HTTP retries
   (429/529, timeout, transport error) re-send the same body and are not counted separately,
   and their time is inside that wall time. Those are measurements of this run, never
   estimates.

2. EVALUATE (offline, repeatable with `--replay`). The floor is swept over `FLOORS`; the one
   with the best MRR on the calibration split is chosen, ties going to the deterministic order
   and then to the highest floor, which changes that order the least. The held-out split is
   then reported at the chosen floor against the deterministic order, with a seeded, paired
   bootstrap interval on the difference.

The verdict abstains unless the evidence is unambiguous: `calibrated_gain` only when the
held-out interval lies above zero on at least `MIN_SPLIT` JUDGED queries per split - a
degraded read (transient/permanent failure, open breaker) counts nothing, and one anywhere in
the trial withholds the verdict, because a run interrupted mid-way is not a measurement.
Structural fallbacks (no egress-eligible candidate, none fitting the request budget) are
reported as counts but do not disqualify a trial, being properties of the corpus rather than
of the run. Everything else - `no_calibrated_gain`, `insufficient_data`, `degraded_trial`,
`no_judgments` - means: do not assert retrieval quality for this model on this corpus, and do
not declare its posture on this evidence.

The configured model is measured AS THOUGH its posture were declared (`assume_posture`), because
calibrating is how a model earns a posture; the serving configuration is not changed. Standard
output carries aggregates only - no query, card id, case id or client name - so a run over a
private corpus prints nothing private. `--records` writes the per-case judgments (case id,
split, gold ids, union ids, scores; never the query text) to a file the operator chooses and
git could not track (`require_safe_records_path`), and that file is as private as the corpus
it came from.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple

from hive.gen.systemone import HttpSystemOne, SystemOne, encode_request
from hive.serve.candidates import build_union
from hive.serve.config import Settings, get_settings
from hive.serve.eval import load_qa
from hive.serve.resolver import clients_base, load_index
from hive.serve.run_eval import corpus_cards, needs_client_memory, qa_set_path, required_clients
from hive.serve.semantic import RANKING_FALLBACK, RANKING_MODEL, SemanticLayer, reorder

#: The floors swept: 0.00 promotes every judged candidate (a pure sort by the model's score);
#: 0.95 promotes almost none. The deterministic order (no floor) is always compared as well.
FLOORS: tuple[float, ...] = tuple(round(i * 0.05, 2) for i in range(20))
#: The fewest queries per split on which any verdict other than `insufficient_data` is given.
MIN_SPLIT = 30
SPLITS = ("calibration", "heldout")
_HITS_AT = (1, 5, 10)
_BOOTSTRAP_RESAMPLES = 2000


class Case(NamedTuple):
    """One labelled query's recorded judgment. Never carries the query text."""
    case: str
    split: str
    gold: tuple[str, ...]
    union: tuple[str, ...]          # candidate ids in deterministic union order
    scores: dict[str, float]        # judged candidates only; empty when the read degraded
    ranking: str                    # RANKING_MODEL | RANKING_FALLBACK
    reason: str
    calls: int                      # logical System One requests this query made
    request_bytes: int              # bytes of those logical requests' bodies, as sent
    wall_ms: float | None           # the semantic read's wall time; None if never measured


class CountingClient:
    """The configured System One client, counting one logical request per `ask()` and the
    bytes of its body - `encode_request`'s, which is exactly what `HttpSystemOne` sends on
    each attempt. A transient retry re-sends that same body and is not counted again."""

    def __init__(self, inner: SystemOne) -> None:
        self._inner = inner
        self.requests = 0
        self.bytes = 0

    def ask(self, state: Any, questions: dict[str, dict], *, model: str) -> dict:
        self.requests += 1
        self.bytes += len(encode_request(state, questions, model))
        return self._inner.ask(state, questions, model=model)


def assume_posture(settings: Settings) -> Settings:
    """A copy of `settings` declaring the configured model calibrated, for this measurement
    only. The original, and so the serving configuration, is left untouched."""
    declared = ",".join(filter(None, (settings.systemone_calibrated_models,
                                      settings.systemone_model)))
    return settings.model_copy(update={"systemone_calibrated_models": declared})


def check_rows(rows: list[Any]) -> None:
    """Refuse the whole set, before anything is sent, unless every row can be recorded as
    written: a question, gold card ids as a list of ids, string scopes and a known split. Found
    halfway through, a bad row would end a run whose earlier judgments were already paid for,
    and a string of gold ids would be scored one character at a time. A refusal names the
    row's line, never its content."""
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise SystemExit(f"row {n} is not a JSON object")
        question = row.get("question")
        if not isinstance(question, str) or not question.strip():
            raise SystemExit(f"row {n} has no question")
        gold = row.get("expected_card_ids")
        if gold is not None and not (isinstance(gold, list)
                                     and all(isinstance(g, str) and g for g in gold)):
            raise SystemExit(f"row {n}: expected_card_ids must be a list of card ids")
        for field in ("client", "product"):
            if row.get(field) is not None and not isinstance(row[field], str):
                raise SystemExit(f"row {n}: {field} must be a string")
        if row.get("split") is not None and row["split"] not in SPLITS:
            raise SystemExit(f"row {n}: split must be one of {', '.join(SPLITS)}")


def assign_split(row: dict, heldout_fraction: float) -> str:
    """The row's own `split` when it names one, else a split derived from a hash of its id (or
    question): deterministic, independent of row order, and stable as a set grows."""
    explicit = row.get("split")
    if explicit is not None:
        if explicit not in SPLITS:
            raise SystemExit(f"a row's split must be one of {', '.join(SPLITS)}, "
                             f"not {explicit!r}")
        return str(explicit)
    key = str(row.get("id") or row.get("question") or "")
    bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) / 0x1_0000_0000
    return "heldout" if bucket < heldout_fraction else "calibration"


def record_cases(rows: list[dict], index: list[dict], layer: SemanticLayer,
                 client: CountingClient, *, heldout_fraction: float,
                 records_dir=None, clients_dir=None) -> list[Case]:
    """One relevance judgment per labelled row, through serving's own union and judgment.
    Every row is checked and its split settled first, so a malformed set is refused before
    anything is sent."""
    check_rows(rows)
    splits = [assign_split(row, heldout_fraction) for row in rows]
    cases = []
    for row, split in zip(rows, splits):
        question = row["question"]
        calls, sent = client.requests, client.bytes
        failures = layer.request_failures
        start = time.perf_counter()
        facets = layer.route_facets(question)
        routing_failed = layer.request_failures != failures
        union = build_union(index, question, product=row.get("product"),
                            client=row.get("client"), query_facets=facets,
                            keyword_limit=layer.keyword_limit,
                            max_candidates=layer.max_candidates,
                            records_dir=records_dir, clients_dir=clients_dir)
        judged = layer.judge_relevance(question, union)
        wall_ms = (time.perf_counter() - start) * 1000
        ranking, reason, scores = judged.ranking, judged.reason, dict(judged.scores)
        if routing_failed and (ranking == RANKING_MODEL
                               or reason.startswith("no egress-eligible")):
            # the only failed request was facet routing: the union was built without the
            # facet arm serving would have used, so the read is degraded even when the
            # judgment then succeeded or fell back structurally
            ranking, reason, scores = RANKING_FALLBACK, "facet routing failed", {}
        cases.append(Case(case=str(row.get("id") or ""), split=split,
                          gold=tuple(row.get("expected_card_ids") or ()),
                          union=tuple(c["id"] for c in union), scores=scores,
                          ranking=ranking, reason=reason,
                          calls=client.requests - calls, request_bytes=client.bytes - sent,
                          wall_ms=wall_ms))
    return cases


def first_gold_rank(order: list[str], gold: set[str]) -> int | None:
    """The 1-based rank of the first gold card in `order`, or None if none is there."""
    return next((i for i, cid in enumerate(order, 1) if cid in gold), None)


def _order(case: Case, floor: float | None) -> list[str]:
    """The ranked ids serving would return for this case at `floor`; None is the
    deterministic order, which is also what a degraded read returns at any floor."""
    if floor is None or case.ranking != RANKING_MODEL:
        return list(case.union)
    return [c["id"] for c in reorder([{"id": cid} for cid in case.union], case.scores, floor)]


def _reciprocal_rank(case: Case, floor: float | None) -> float:
    rank = first_gold_rank(_order(case, floor), set(case.gold))
    return 0.0 if rank is None else 1.0 / rank


def evaluate(cases: list[Case], floor: float | None) -> dict[str, float]:
    """MRR over the whole union and hit@k, at `floor` (None: the deterministic order)."""
    if not cases:
        return {"mrr": 0.0, **{f"hit@{k}": 0.0 for k in _HITS_AT}}
    ranks = [first_gold_rank(_order(c, floor), set(c.gold)) for c in cases]
    out = {"mrr": statistics.fmean(0.0 if r is None else 1.0 / r for r in ranks)}
    for k in _HITS_AT:
        out[f"hit@{k}"] = statistics.fmean(1.0 if r is not None and r <= k else 0.0
                                           for r in ranks)
    return out


def choose_floor(calibration: list[Case]) -> float | None:
    """The floor with the best calibration MRR, or None when no floor beats the deterministic
    order. Ties go to the deterministic order, then to the highest floor: the choice that
    changes serving's order the least is preferred whenever the evidence cannot tell."""
    best: float | None = None
    best_mrr = evaluate(calibration, None)["mrr"]
    for floor in sorted(FLOORS, reverse=True):
        mrr = evaluate(calibration, floor)["mrr"]
        if mrr > best_mrr:
            best, best_mrr = floor, mrr
    return best


def bootstrap_delta_ci(cases: list[Case], floor: float | None, *, seed: int,
                       resamples: int = _BOOTSTRAP_RESAMPLES) -> tuple[float, float]:
    """The 95% paired-bootstrap interval of MRR(floor) - MRR(deterministic), resampling
    queries with a seeded generator so a replay reproduces it exactly."""
    if floor is None or not cases:
        return (0.0, 0.0)
    deltas = [_reciprocal_rank(c, floor) - _reciprocal_rank(c, None) for c in cases]
    rng = random.Random(seed)
    n = len(deltas)
    means = sorted(statistics.fmean(deltas[rng.randrange(n)] for _ in range(n))
                   for _ in range(resamples))
    return (means[int(0.025 * resamples)], means[int(0.975 * resamples) - 1])


_VERDICT_NOTES = {
    "no_judgments": "the model judged no query (see fallback_reasons), so nothing was "
                    "calibrated",
    "insufficient_data": f"fewer than {MIN_SPLIT} JUDGED queries in a split; label more "
                         "held-out questions before calibrating",
    "degraded_trial": "a transient/permanent request failure or an open breaker degraded at "
                      "least one recorded read, so the trial is not a clean measurement; "
                      "clear the outage and record again (see degraded_queries and "
                      "fallback_reasons)",
    "calibrated_gain": "the chosen floor beat the deterministic order on held-out queries; "
                       "the evidence holds for this corpus and this model only",
    "no_calibrated_gain": "no floor beat the deterministic order on held-out queries beyond "
                          "noise; do not assert retrieval quality for this model on this "
                          "corpus",
}


def _degraded(case: Case) -> bool:
    """A read that FAILED for a transient/permanent or breaker reason, as opposed to a
    structural fallback (no egress-eligible candidate, or none fitting the request budget),
    which is a property of the corpus/union, not of the model or the service. A trial any
    read degraded is not a clean measurement, whatever its size."""
    return case.ranking != RANKING_MODEL and not case.reason.startswith("no egress-eligible")


def _git(args: list[str], *, cwd: Path | None = None
         ) -> subprocess.CompletedProcess | None:
    """Run git under a pinned environment, or None when the git binary is missing - an
    inability to prove safety that every boundary here refuses rather than treats as proof.
    Git is given nothing it could be steered by: a translated message, a discovery ceiling,
    a foreign work tree, or a stop at a filesystem boundary would each make it answer about
    the wrong repository or in the wrong language."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_CEILING_DIRECTORIES", "GIT_DIR", "GIT_WORK_TREE",
                        "LANGUAGE")}
    env["LC_ALL"] = "C"
    env["GIT_DISCOVERY_ACROSS_FILESYSTEM"] = "1"
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True,
                              check=False, env=env,
                              cwd=str(cwd) if cwd is not None else None)
    except FileNotFoundError:
        return None


def require_safe_records_path(path: Path) -> None:
    """Refuse a `--records` destination that a git work tree could track, before any paid
    call: the file holds gold and union card ids, so it must never land where `git add -A`
    would commit it. The destination's own nearest existing ancestor directory is asked
    which work tree it belongs to - not the process's working directory - and a destination
    inside a work tree passes only when git-ignored there, and from the working directory
    too when that is the same tree. A destination outside every work tree passes only on
    git's exact plain discovery answer, 'not a git repository (or any of the parent
    directories)'; a dangling `.git` pointer answers 'not a git repository: <path>' instead,
    which is git failing to open the work tree the caller expects, not proof that no work
    tree exists, and anything else git cannot prove - no git binary, or a tree it cannot
    read - is refused rather than treated as safe. A destination one of whose path parts,
    as given and before resolution, already exists and is not a directory (a regular-file
    ancestor, a dangling symlink, or a `..` that runs through one) is refused too: no
    `mkdir` could ever build such a path, so the paid run would end without the archive."""
    resolved = path.resolve()
    if resolved.is_dir():
        raise SystemExit(
            f"--records refuses {path}: it is an existing directory, and the records are "
            "written to one file, never into a directory. Name a file path.")
    given = path.absolute()
    probe = Path(given.parts[0])
    for part in given.parts[1:-1]:
        probe = probe / part
        if not probe.is_dir() and (probe.is_symlink() or probe.exists()):
            raise SystemExit(
                f"--records refuses {path}: a part of the path exists and is not a "
                "directory, so the records file could never be written there. Choose "
                "another destination.")
    probe = resolved.parent
    while not probe.is_dir():
        probe = probe.parent
    top = _git(["-C", str(probe), "rev-parse", "--show-toplevel"])
    if top is None:
        raise SystemExit(
            "--records refuses a path it cannot prove safe: git is not available, so it "
            f"cannot be shown that {path} lies outside a git work tree or is ignored by "
            f"one. --records needs git to make that proof: install git and retry, or "
            "omit --records.")
    if top.returncode != 0:
        if "not a git repository (or any of the parent directories)" not in top.stderr:
            raise SystemExit(
                f"--records refuses {path}: git could not verify the repository metadata "
                "around it - a Git pointer (a .git file) that leads nowhere, or a repository "
                "git will not read - so it cannot be shown that the file would stay out of a "
                "commit. Repair the Git pointer or repository, choose another destination, or "
                "omit --records.")
        return  # git's own answer: no work tree reaches here, so nothing git could track
    root = Path(top.stdout.strip())
    checks = [_git(["-C", str(root), "check-ignore", "-q", "--", str(resolved)])]
    here = _git(["-C", str(Path.cwd()), "rev-parse", "--show-toplevel"])
    if here is not None and here.returncode == 0 and Path(here.stdout.strip()) == root:
        checks.append(_git(["-C", str(Path.cwd()), "check-ignore", "-q", "--",
                            str(resolved)]))
    if any(c is None or c.returncode != 0 for c in checks):
        raise SystemExit(
            f"--records refuses {path}: it lies inside a git work tree that git does not "
            "ignore, so the private card ids it would hold could be committed and published. "
            "Write it outside the repository or add the target path to .gitignore.")


def _verdict(cases: list[Case], by_split: dict[str, list[Case]], chosen: float | None,
             ci: tuple[float, float]) -> str:
    if not any(c.ranking == RANKING_MODEL for c in cases):
        return "no_judgments"
    judged = {s: sum(1 for c in by_split[s] if c.ranking == RANKING_MODEL) for s in SPLITS}
    if any(_degraded(c) for c in cases):
        return "degraded_trial"
    if any(judged[s] < MIN_SPLIT for s in SPLITS):
        return "insufficient_data"
    if chosen is not None and ci[0] > 0:
        return "calibrated_gain"
    return "no_calibrated_gain"


def _rounded(metrics: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 4) for k, v in metrics.items()}


def summarize(header: dict, cases: list[Case], *, seed: int) -> dict:
    """The aggregate-only report. Nothing here names a query, a card, a case or a client."""
    by_split = {s: [c for c in cases if c.split == s] for s in SPLITS}
    chosen = choose_floor(by_split["calibration"])
    heldout = by_split["heldout"]
    ci = bootstrap_delta_ci(heldout, chosen, seed=seed)
    configured = header.get("configured_floor")
    verdict = _verdict(cases, by_split, chosen, ci)
    walls = sorted(c.wall_ms for c in cases if c.wall_ms is not None)
    fallbacks: dict[str, int] = {}
    for c in cases:
        if c.ranking != RANKING_MODEL:
            fallbacks[c.reason] = fallbacks.get(c.reason, 0) + 1
    calls = [c.calls for c in cases] or [0]
    sent = [c.request_bytes for c in cases] or [0]
    return {
        "model": header.get("model"),
        "posture": "assumed for this measurement only; the serving configuration is unchanged",
        "queries": {s: len(by_split[s]) for s in SPLITS},
        "rows_without_gold_skipped": header.get("rows_without_gold_skipped", 0),
        "judged_queries": sum(1 for c in cases if c.ranking == RANKING_MODEL),
        "degraded_queries": sum(1 for c in cases if _degraded(c)),
        "fallback_reasons": fallbacks,
        "union_recall": {s: round(statistics.fmean(
            1.0 if set(c.gold) & set(c.union) else 0.0 for c in by_split[s]), 4)
            if by_split[s] else 0.0 for s in SPLITS},
        "remote_calls_per_query": {"mean": round(statistics.fmean(calls), 2), "max": max(calls)},
        "request_bytes_per_query": {"mean": round(statistics.fmean(sent)), "max": max(sent)},
        "judge_wall_ms": ({"p50": round(walls[len(walls) // 2], 1),
                           "p95": round(walls[int(0.95 * (len(walls) - 1))], 1)}
                          if walls else "not measured"),
        "sweep": {s: {"deterministic": _rounded(evaluate(by_split[s], None)),
                      **{f"{f:.2f}": _rounded(evaluate(by_split[s], f)) for f in FLOORS}}
                  for s in SPLITS},
        "chosen_floor": chosen,
        "configured_floor": configured,
        "heldout": {
            "deterministic": _rounded(evaluate(heldout, None)),
            "chosen": _rounded(evaluate(heldout, chosen)),
            "configured": (_rounded(evaluate(heldout, configured))
                           if isinstance(configured, (int, float)) else None),
            "delta_mrr": round(evaluate(heldout, chosen)["mrr"]
                               - evaluate(heldout, None)["mrr"], 4),
            "delta_mrr_ci95": [round(ci[0], 4), round(ci[1], 4)],
        },
        "verdict": verdict,
        "verdict_note": _VERDICT_NOTES[verdict],
    }


def write_records(path: Path, header: dict, cases: list[Case]) -> None:
    """Per-case judgments for `--replay`: as private as the corpus they came from."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "header", **header}) + "\n")
        for c in cases:
            fh.write(json.dumps({"kind": "case", **c._asdict()}) + "\n")


def read_records(path: Path) -> tuple[dict, list[Case]]:
    header: dict = {}
    cases = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        kind = row.pop("kind", None)
        if kind == "header":
            header = row
        elif kind == "case":
            cases.append(Case(**{**row, "gold": tuple(row["gold"]),
                                 "union": tuple(row["union"])}))
    return header, cases


def _record(args: argparse.Namespace, settings: Settings) -> tuple[dict, list[Case]]:
    if not settings.semantic_enabled:
        raise SystemExit("TYPESAFE_API_KEY is not set, so there is no model to calibrate. "
                         "Use --replay to re-analyse judgments recorded earlier.")
    concepts = corpus_cards(settings.concepts_dir)
    labelled = load_qa(qa_set_path(args.qa_set, settings.eval_dir))
    check_rows(labelled)
    rows = [row for row in labelled if row.get("expected_card_ids")]
    clients = clients_base(settings.clients_dir)
    if clients is not None and not clients.is_dir():
        given = str(settings.clients_dir).strip()
        # By 1-based position, as check_rows names rows: a case id is free text that can
        # carry a client's name.
        involved = [str(n) for n, row in enumerate(labelled, 1)
                    if row.get("expected_card_ids")
                    and (row.get("client") or needs_client_memory(row))]
        if involved:
            raise SystemExit(
                f"CLIENTS_DIR={given} is not a directory, but {len(involved)} recorded "
                f"row(s) select a client or expect client cards "
                f"(row{'s' if len(involved) > 1 else ''} {', '.join(involved[:5])}"
                f"{', ...' if len(involved) > 5 else ''}). "
                "Serving puts the selected clients' memory cards in those rows' unions, "
                "so without them the run would measure unions serving would not build. "
                "Point CLIENTS_DIR at the corpus's client memory, or record a set that "
                "does not need it.")
        print(f"[calibrate] CLIENTS_DIR={given} is not a directory, so client memory is "
              "off for this run; the unions match serving only because no recorded row "
              "selects a client or expects client cards.", file=sys.stderr, flush=True)
    needed = set().union(*(required_clients(row) for row in rows)) if rows else set()
    if needed and not needed <= {c["client"] for c in load_index(concepts, clients)
                                 if c["client"]}:
        raise SystemExit(
            "the set expects client cards, but CLIENTS_DIR is unset, not a directory, or its "
            "index serves no client whose memory the set needs, so those gold cards can never "
            "enter the union and would score zero as though the model had missed them.")
    measuring = assume_posture(settings)
    client = CountingClient(HttpSystemOne(settings.typesafe_api_key,
                                          timeout_s=settings.systemone_timeout_s))
    layer = SemanticLayer.from_settings(measuring, client=client)
    if layer is None:  # unreachable with a key, and a key was checked above
        raise SystemExit("the semantic layer is off")
    cases = record_cases(rows, load_index(concepts, settings.clients_dir), layer, client,
                         heldout_fraction=args.heldout_fraction,
                         records_dir=settings.records_dir or None,
                         clients_dir=settings.clients_dir)
    header = {"model": settings.systemone_model,
              "configured_floor": settings.systemone_relevance_floor,
              # a row with no gold card cannot be scored; counted so a mislabelled set shows
              "rows_without_gold_skipped": len(labelled) - len(rows)}
    return header, cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hive.serve.calibrate",
        description="Calibrate SYSTEMONE_RELEVANCE_FLOOR on held-out labelled questions. "
                    "Prints aggregates only.")
    parser.add_argument("qa_set", nargs="?",
                        help="a bare set name resolved under EVAL_DIR, or a .jsonl path")
    parser.add_argument("--records", type=Path,
                        help="write per-case judgments here (private, like the corpus)")
    parser.add_argument("--replay", type=Path,
                        help="re-analyse recorded judgments; calls no model, reads no corpus")
    parser.add_argument("--seed", type=int, default=20260923,
                        help="bootstrap seed (default: %(default)s)")
    parser.add_argument("--heldout-fraction", type=float, default=0.5,
                        help="share of rows without an explicit split held out "
                             "(default: %(default)s)")
    args = parser.parse_args(argv)
    if not 0.0 < args.heldout_fraction < 1.0:   # NaN fails this too
        # outside (0, 1) every unsplit row lands in one split: a paid-for insufficient_data
        parser.error("--heldout-fraction must lie strictly between 0 and 1")
    if args.replay and args.records:
        parser.error("--records writes a recording's judgments; --replay reads them, so "
                     "the two cannot be combined")
    recorded = False
    if args.replay:
        header, cases = read_records(args.replay)
    elif args.qa_set:
        if args.records:
            require_safe_records_path(args.records)
        header, cases = _record(args, get_settings())
        recorded = True
    else:
        parser.error("name a qa-set to record, or --replay a records file")
    print(json.dumps(summarize(header, cases, seed=args.seed), indent=1))
    if recorded and args.records:
        write_records(args.records, header, cases)
    return 0


if __name__ == "__main__":
    sys.exit(main())
