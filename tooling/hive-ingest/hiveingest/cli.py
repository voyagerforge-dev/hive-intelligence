"""The `hiveingest` command: the operations of the MCP tools for scripted runs, and the two that
only a person runs: `settle` answers an item of the person queue, and `restore` brings back a
left-out element."""
from __future__ import annotations

import argparse
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path

from hiveapispec.model import SpecError
from hiveapispec.run import RunError

from hiveingest import queues
from hiveingest.apispec import ApiSpecError, run_apispec
from hiveingest.bloat.restore import restore
from hiveingest.diagram.extract import DiagramError, extract_diagrams, list_diagram_elements
from hiveingest.diagram.transcribe import (
    PENDING_LIMIT,
    TranscriptionError,
    pending_pictures,
    transcribe_pictures,
)
from hiveingest.docling import URL_SETTING, ConverterUnavailable, DoclingReader
from hiveingest.document.extract import extract_documents
from hiveingest.extraction import ExtractError, list_elements
from hiveingest.jev import connect
from hiveingest.jobs import JobError, JobStore
from hiveingest.ladder import MODEL, LadderBug, LadderError, LadderStopped
from hiveingest.ledger import LedgerGateError
from hiveingest.links import LinkBuildError, build_links
from hiveingest.local_ml import (
    EMBEDDER_MODES,
    VERIFIER_MODES,
    LocalMlError,
    resolve_embedder,
    resolve_verifier,
)
from hiveingest.pins import RoutingError
from hiveingest.placement.changes import PENDING_LIMIT as CHANGES_LIMIT
from hiveingest.placement.changes import pending_changes, write_changes
from hiveingest.placement.corpus import PlacementError
from hiveingest.placement.gaps import find_gaps
from hiveingest.placement.place import place_record
from hiveingest.placement.split import DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD, plan_corpus_splits
from hiveingest.reader import READER_URL_SETTING, ReaderClient
from hiveingest.reference import ReferenceError, build_reference
from hiveingest.registry import ClaimConflictError
from hiveingest.replay import (
    DEFAULT_MAX_SPEND,
    replay_calibrate,
)
from hiveingest.routing import decide
from hiveingest.rules import apply_standing_rules
from hiveingest.scan import ScanError, scan_folder
from hiveingest.sheets.extract import extract_sheets
from hiveingest.summary import coverage
from hiveingest.verify import VerifyError, format_verify_report, verify_corpus_cards

REFUSALS = (JobError, LedgerGateError, RoutingError, ClaimConflictError, ScanError,
            LadderError, LadderStopped, LadderBug, ReferenceError, ConverterUnavailable,
            ExtractError, DiagramError, TranscriptionError, ApiSpecError, RunError, SpecError,
            PlacementError, LinkBuildError, LocalMlError, VerifyError)


def default_jobs_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME", "")
    base = Path(state) if os.path.isabs(state) else Path.home() / ".local" / "state"
    return base / "hive-ingest" / "jobs"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hiveingest", description=__doc__)
    parser.add_argument("--version", action="version",
                        version=f"hiveingest {version('vf-hive-ingest')}")
    parser.add_argument("--jobs-dir", default=None,
                        help=f"directory that holds ingest jobs (default {default_jobs_dir()})")
    parser.add_argument("--reader-url", default="",
                        help="URL of the unified reader service; falls back to legacy "
                             "docling-serve or local Docling")
    parser.add_argument("--reader-api-key-file",
                        help="file that holds the API key of the unified reader service")
    parser.add_argument("--docling-url", default="",
                        help="URL of docling-serve (legacy alias for --reader-url); without it, "
                             "or when it fails, the local Docling converts")
    parser.add_argument("--docling-api-key-file",
                        help="file that holds the API key of docling-serve")
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan", help="inventory every file of a folder into a new job")
    scan.add_argument("folder")
    scan.add_argument("--routing", help="routing file that replaces the folder's own")
    report = commands.add_parser("coverage", help="the summary of a job; fails if it has a hole")
    report.add_argument("job")
    extract = commands.add_parser("extract", help="make document records from the files of a job")
    extract.add_argument("job")
    extract.add_argument("paths", nargs="*", help="ledger paths; without any, every waiting file")
    extract.add_argument("--namespace", help="client or product that starts every document id")
    sheets = commands.add_parser(
        "extract-sheets", help="make mapping records and table records from the spreadsheets")
    sheets.add_argument("job")
    sheets.add_argument("paths", nargs="*", help="ledger paths; without any, every waiting file")
    sheets.add_argument("--namespace", help="client or product that starts every record id")
    elements = commands.add_parser("elements", help="a page of the elements of one record")
    elements.add_argument("job")
    elements.add_argument("document")
    elements.add_argument("--state", help="'recorded', 'left out' or 'gap'")
    elements.add_argument("--offset", type=int, default=0)
    elements.add_argument("--limit", type=int, default=20)
    diagrams = commands.add_parser("diagrams", help="read the drawings and pictures of a job")
    diagrams.add_argument("job")
    diagrams.add_argument("paths", nargs="*", help="ledger paths; without any, every new file")
    diagrams.add_argument("--namespace", help="client or product that starts every record id")
    diagrams.add_argument(
        "--reference", default=None,
        help="compiled reference index, published decisions.jsonl, or corpus directory with "
             "ingest-runs/ for cross-run decision reuse")
    diagrams.add_argument(
        "--flat-diagrams", action=argparse.BooleanOptionalAction, default=None,
        help="save machine-read flat raster diagrams as labels-only records with #edges as a gap "
             "(default: with a unified reader, only pictures identified as diagrams; the flag "
             "reads every picture that is not a table; with paddleocr_vl, an identified "
             "screenshot is still read as a screenshot)")
    shapes = commands.add_parser("diagram-elements", help="a page of the shapes and pictures")
    shapes.add_argument("job")
    shapes.add_argument("--state", help="'recorded', 'left out' or 'gap'")
    shapes.add_argument("--offset", type=int, default=0)
    shapes.add_argument("--limit", type=int, default=20)
    pictures = commands.add_parser("pictures", help="the pictures that wait for transcription")
    pictures.add_argument("job")
    pictures.add_argument("--limit", type=int, default=PENDING_LIMIT)
    transcribe = commands.add_parser("transcribe", help="give what was read in waiting pictures")
    transcribe.add_argument("job")
    transcribe.add_argument("file", help="JSON file with a list of transcriptions")
    ladder = commands.add_parser(
        "decide", help="settle the open questions of a job with code, then Jev")
    ladder.add_argument("job")
    ladder.add_argument("--model", default=MODEL,
                        help=f"exact calibrated Jev model id (default {MODEL})")
    ladder.add_argument(
        "--reference", default=None,
        help="compiled reference index, published decisions.jsonl, or corpus directory with "
             "ingest-runs/ for cross-run decision reuse")
    ladder.add_argument(
        "--prewriting-llm", action=argparse.BooleanOptionalAction, default=None,
        help="with --no-prewriting-llm, route unsure handler and sheet questions to the person "
             "queue and mark unsure geometric edges unverified instead of escalating to Claude "
             "(default: --no-prewriting-llm when --reader-url is given)")
    waiting = commands.add_parser("pending", help="the decisions that wait for Claude")
    waiting.add_argument("job")
    waiting.add_argument("--limit", type=int, default=queues.PENDING_LIMIT)
    queue = commands.add_parser("queue", help="the items that wait for a person")
    queue.add_argument("job")
    for name, text in (("answer", "give Claude's answer to a waiting decision"),
                       ("settle", "record a person's answer to an item of the person queue")):
        given = commands.add_parser(name, help=text)
        given.add_argument("job")
        given.add_argument("decision")
        given.add_argument("choice")
        given.add_argument("--reason", required=True)
        if name == "answer":
            given.add_argument(
                "--confirmed", action="append", default=None,
                help="flagged label confirmed by a second look at a picture check (repeatable)")
    rules = commands.add_parser(
        "apply-rules",
        help="settle the items of a job that the standing disagreement rules cover, from the "
             "answers already kept, with no model call")
    rules.add_argument("job")
    rules.add_argument("--dry-run", action="store_true",
                       help="report what would settle and change nothing")
    back = commands.add_parser(
        "restore", help="a person restores a left-out element of a record with a correction")
    back.add_argument("job")
    back.add_argument("element", help="id of the element")
    back.add_argument("--reason", required=True, help="why it belongs in the record")
    api = commands.add_parser(
        "apispec", help="build API records from the files the api handler claimed in a job")
    api.add_argument("job")
    api.add_argument("--out", required=True, help="folder that receives the db/ record tier")
    api.add_argument("--product", required=True, help="product the specifications belong to")
    api.add_argument("--id-prefix", help="record id of --out below concepts/ (default "
                                         "<product>/api)")
    api.add_argument("--plugin", help="Python file with the rules of one corpus")
    gaps = commands.add_parser("gaps", help="the gap map of a corpus, with no model")
    gaps.add_argument("corpus", help="root folder of the corpus")
    gaps.add_argument("--scope", help="a client or a product; without it, the whole corpus")
    gaps.add_argument("--eval-reports", help="folder of eval reports (default .data/eval of "
                                             "the corpus)")
    links = commands.add_parser(
        "build-links",
        help="propose deterministic cross-tier typed links across a corpus, with no model")
    links.add_argument("corpus", help="root folder of the corpus")
    links.add_argument("--apply", action="store_true",
                       help="write the proposed links into the links: front-matter block of each "
                            "card; without it nothing is written")
    place = commands.add_parser("place", help="place elements of records in a corpus")
    place.add_argument("job")
    place.add_argument("elements", nargs="+", help="ids of rows, sections, figures, tables or "
                                                   "sheets")
    place.add_argument("--corpus", required=True, help="root folder of the corpus")
    place.add_argument("--scope", required=True, help="the client or product to place in")
    place.add_argument("--model", default=MODEL,
                       help=f"exact calibrated Jev model id (default {MODEL})")
    place.add_argument(
        "--reference", default=None,
        help="compiled reference index, published decisions.jsonl, or corpus directory with "
             "ingest-runs/ for cross-run decision reuse")
    splits = commands.add_parser(
        "plan-splits",
        help="plan hub-and-child sub-concept splits for cards over the source fan-in cap")
    splits.add_argument("corpus", help="root folder of the corpus")
    splits.add_argument("--scope", help="a client or a product; without it, the whole corpus")
    splits.add_argument("--job", help="optional ingest job id to include placed documents from")
    splits.add_argument("--card", help="optional concept card id to plan splits for")
    splits.add_argument(
        "--max-docs", type=int, default=DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
        help="maximum substantive source documents per card "
             f"(default {DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD})")
    splits.add_argument(
        "--embedder", choices=EMBEDDER_MODES, default="auto",
        help="embedding backend for sub-topic clustering: auto (reader -> cached local-ml "
             "weights -> tfidf), reader, local-ml (downloads the pinned ONNX weights into the "
             "Hugging Face cache on first use), or tfidf (default auto)")
    verify = commands.add_parser(
        "verify-cards",
        help="verify corpus cards against cited raw source records (Exact-ID gate + optional NLI)")
    verify.add_argument("corpus", help="root folder of the corpus")
    verify.add_argument("--records", metavar="DIR", default=None,
                        help="shared records folder (default <corpus>/sources)")
    verify.add_argument("--card", metavar="ID", action="append", default=None,
                        help="card id to verify (repeatable)")
    verify.add_argument("--prefix", metavar="PREFIX", default=None,
                        help="card id prefix filter (e.g. product/ or clients/<client>/)")
    verify.add_argument(
        "--verifier", choices=VERIFIER_MODES, default="auto",
        help="NLI verifier backend: auto (reader -> cached local-ml weights -> none), reader, "
             "local-ml (downloads pinned ONNX weights into the Hugging Face cache on first use), "
             "or none (Exact-ID gate only; default auto)")
    verify.add_argument("--reader-url", dest="verify_reader_url", metavar="URL", default=None,
                        help="URL of the unified reader service for /v1/text/verify")
    verify.add_argument("--reader-api-key-file", dest="verify_reader_api_key_file",
                        metavar="PATH", default=None,
                        help="file that holds the API key of the unified reader service")
    verify.add_argument("--json", action="store_true",
                        help="emit structured JSON output instead of plain-text summary")
    ref_build = commands.add_parser(
        "build-reference",
        help="compile published decisions.jsonl files into a compact per-kind reference index")
    ref_build.add_argument(
        "sources", nargs="+",
        help="published decisions.jsonl files, existing reference indices, or corpus directories "
             "containing ingest-runs/")
    ref_build.add_argument(
        "--out", required=True,
        help="output JSON path for the compiled per-kind reference index")
    replay = commands.add_parser(
        "replay-calibrate",
        help="replay person/Claude decisions from decisions.jsonl against a candidate Jev model",
        description="Replay the person and Claude answers of a decisions.jsonl file against a "
                    "candidate Jev model. Boilerplate is keep-only, so new runs hold no person or "
                    "Claude answer on it: calibrate boilerplate from decision records published "
                    "before keep-only. A model with no boilerplate measurement gets "
                    "insufficient_data for it and is refused, which is the safe result.")
    replay.add_argument("decisions", help="path to a published decisions.jsonl file")
    replay.add_argument("--model", required=True, help="exact Jev model id to measure")
    replay.add_argument("--out", required=True, help="local JSON file for metrics and proposal")
    replay.add_argument("--cache", default=None,
                        help="JSONL cache file for Jev answers (default: <out>.cache.jsonl)")
    replay.add_argument("--max-spend", type=float, default=DEFAULT_MAX_SPEND,
                        help=f"maximum new Jev spend in USD (default {DEFAULT_MAX_SPEND})")
    replay.add_argument("--max-items", type=int, default=None,
                        help="optional cap on total decisions replayed")
    replay.add_argument("--max-items-per-kind", type=int, default=None,
                        help="optional cap on decisions replayed per decision kind")
    changes = commands.add_parser(
        "changes", help="the placements that wait for a target or a change")
    changes.add_argument("job")
    changes.add_argument("--limit", type=int, default=CHANGES_LIMIT)
    write = commands.add_parser(
        "write", help="give the changes (and deferred targets) of placements")
    write.add_argument("job")
    write.add_argument("file", help="JSON file with a list of changes")
    commands.add_parser("serve", help="run the MCP server over stdio")
    return parser


def _reader(reader_url: str, reader_key_file: str | None,
            docling_url: str = "", docling_key_file: str | None = None) -> DoclingReader:
    r_url, d_url = reader_url.strip(), docling_url.strip()
    if r_url and d_url:
        raise ConverterUnavailable("pass either --reader-url or --docling-url, not both")
    if reader_key_file and docling_key_file:
        raise ConverterUnavailable(
            "pass either --reader-api-key-file or --docling-api-key-file, not both")
    url, setting = (r_url, READER_URL_SETTING) if r_url else (d_url, URL_SETTING)
    key_file, key_setting = (
        (reader_key_file, "--reader-api-key-file")
        if reader_key_file
        else (docling_key_file, "--docling-api-key-file")
    )
    key = None
    if key_file:
        try:
            key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise ConverterUnavailable(
                f"{key_setting} {key_file!r} cannot be read: {error}") from error
        if not key:
            raise ConverterUnavailable(f"{key_setting} {key_file!r} is empty")
    return DoclingReader(ReaderClient(url, key, setting=setting) if url else None)


def _listed(file: str, what: str, refusal: type[ValueError]) -> list[dict]:
    try:
        given = json.loads(Path(file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise refusal(f"{file}: not a JSON file that can be read: {error}") from error
    if not isinstance(given, list) or not all(isinstance(item, dict) for item in given):
        raise refusal(f"{file}: must hold a list of {what}")
    return given


def _configured_reader(args: argparse.Namespace) -> DoclingReader:
    return _reader(
        args.reader_url, args.reader_api_key_file,
        args.docling_url, args.docling_api_key_file,
    )


def _verify_reader_client(args: argparse.Namespace) -> ReaderClient | None:
    global_url = args.reader_url.strip()
    sub_url = (args.verify_reader_url or "").strip()
    if global_url and sub_url and global_url != sub_url:
        raise ConverterUnavailable("pass --reader-url only once with one value")
    reader_url = sub_url or global_url
    global_key = args.reader_api_key_file
    sub_key = args.verify_reader_api_key_file
    if global_key and sub_key and global_key != sub_key:
        raise ConverterUnavailable("pass --reader-api-key-file only once with one value")
    reader_key = sub_key if sub_key is not None else global_key
    has_url = bool(reader_url or args.docling_url.strip())
    if not has_url:
        if reader_key or args.docling_api_key_file:
            _reader(reader_url, reader_key, args.docling_url, args.docling_api_key_file)
        return None
    configured = _reader(
        reader_url, reader_key, args.docling_url, args.docling_api_key_file
    ).serve
    return configured if isinstance(configured, ReaderClient) else None


def _run(args: argparse.Namespace, store: JobStore) -> dict[str, object]:
    if args.command == "scan":
        return scan_folder(args.folder, store, args.routing)
    if args.command == "extract":
        reader = _configured_reader(args)
        return extract_documents(store, args.job, reader, args.namespace, args.paths or None)
    if args.command == "extract-sheets":
        return extract_sheets(store, args.job, args.namespace, args.paths or None)
    if args.command == "elements":
        return list_elements(
            store, args.job, args.document, args.state, args.offset, args.limit)
    if args.command == "diagrams":
        has_url = bool(args.reader_url.strip() or args.docling_url.strip())
        diagram_reader = _configured_reader(args) if (has_url or args.flat_diagrams) else None
        return extract_diagrams(
            store, args.job, args.namespace, args.paths or None,
            reference=args.reference, reader=diagram_reader, flat_diagrams=args.flat_diagrams)
    if args.command == "diagram-elements":
        return list_diagram_elements(store, args.job, args.state, args.offset, args.limit)
    if args.command == "pictures":
        return pending_pictures(store, args.job, args.limit)
    if args.command == "transcribe":
        reader = _configured_reader(args)
        given = _listed(args.file, "transcriptions", TranscriptionError)
        return transcribe_pictures(store, args.job, reader, given)
    if args.command == "coverage":
        return coverage(store, args.job)
    if args.command == "apispec":
        return run_apispec(store, args.job, args.out, args.product, args.id_prefix, args.plugin)
    if args.command == "decide":
        has_url = bool(args.reader_url.strip() or args.docling_url.strip())
        decide_reader = _configured_reader(args) if has_url else None
        no_llm = None if args.prewriting_llm is None else not args.prewriting_llm
        return decide(
            store, args.job, connect, model=args.model, reference=args.reference,
            reader=decide_reader, no_prewriting_llm=no_llm)
    if args.command == "pending":
        return queues.pending(store, args.job, args.limit)
    if args.command == "queue":
        return queues.person_queue(store, args.job)
    if args.command == "answer":
        payload: dict[str, object] = {
            "id": args.decision, "choice": args.choice, "reason": args.reason}
        if args.confirmed is not None:
            payload["confirmed"] = args.confirmed
        return queues.answer(store, args.job, [payload])
    if args.command == "apply-rules":
        return apply_standing_rules(store, args.job, args.dry_run)
    if args.command == "gaps":
        return find_gaps(args.corpus, args.scope, args.eval_reports)
    if args.command == "build-links":
        return build_links(args.corpus, apply=args.apply)
    if args.command == "place":
        return place_record(store, args.job, args.corpus, args.scope, args.elements, connect,
                            model=args.model, reference=args.reference)
    if args.command == "plan-splits":
        has_url = bool(args.reader_url.strip() or args.docling_url.strip())
        reader_client: ReaderClient | None = None
        if has_url:
            configured = _configured_reader(args).serve
            if isinstance(configured, ReaderClient):
                reader_client = configured
        resolved = resolve_embedder(args.embedder, reader=reader_client)
        return plan_corpus_splits(
            args.corpus,
            scope=args.scope,
            store=store if args.job else None,
            job_id=args.job,
            card=args.card,
            max_docs=args.max_docs,
            embedder=resolved.embedder,
            embedder_label=resolved.label,
            embedder_fallback_errors=resolved.fallback_errors,
        )
    if args.command == "verify-cards":
        verify_reader = _verify_reader_client(args)
        resolved_ver = resolve_verifier(args.verifier, reader=verify_reader)
        return verify_corpus_cards(
            args.corpus,
            records_dir=args.records,
            cards=args.card,
            prefix=args.prefix,
            resolved_verifier=resolved_ver,
            verifier_mode=args.verifier,
        )
    if args.command == "build-reference":
        return build_reference(args.sources, args.out)
    if args.command == "replay-calibrate":
        return replay_calibrate(
            args.decisions, args.model, args.out, connect,
            cache_path=args.cache, max_spend=args.max_spend,
            max_items=args.max_items, max_items_per_kind=args.max_items_per_kind,
        )
    if args.command == "changes":
        return pending_changes(store, args.job, args.limit)
    if args.command == "write":
        return write_changes(store, args.job, _listed(args.file, "changes", PlacementError))
    if args.command == "restore":
        return restore(store, args.job, args.element, args.reason)
    return queues.settle(store, args.job, args.decision, args.choice, args.reason)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        store = JobStore(default_jobs_dir() if args.jobs_dir is None else args.jobs_dir)
        if args.command == "serve":
            from hiveingest.server import build_server

            reader = _configured_reader(args)
            build_server(store, reader).run("stdio")
            return 0
        summary = _run(args, store)
    except (*REFUSALS, OSError) as refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    if args.command == "verify-cards":
        if args.json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            print(format_verify_report(summary))
        blocking = summary.get("blocking_count")
        return 1 if isinstance(blocking, int) and blocking > 0 else 0
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
