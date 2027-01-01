"""Orchestrate the OKF card pipeline (gate-aware) + detached entrypoint.

Deprecated, see `hive.gen.deprecation`: every stage it runs is a deprecated model stage.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from hive.gen.assign import assign_docs
from hive.gen.card import distill_concept
from hive.gen.deprecation import model_stage
from hive.gen.llm import ChatLLM
from hive.gen.load import Doc
from hive.gen.taxonomy import Concept


@model_stage
def generate_drafts(docs: list[Doc], concepts: list[Concept], assign_llm: ChatLLM,
                    distill_llm: ChatLLM, *, drafts_dir, max_chars: int, today: str,
                    pipeline_dir=None, failures: Counter[str] | None = None) -> list[str]:
    drafts_dir = Path(drafts_dir)
    drafts_dir.mkdir(parents=True, exist_ok=True)
    assignments, excluded = assign_docs(docs, concepts, assign_llm)
    if pipeline_dir is not None:
        import yaml
        pdir = Path(pipeline_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "assignments.yaml").write_text(
            yaml.safe_dump({"assignments": assignments, "excluded": excluded}, sort_keys=False))
    by_id = {c.id: c for c in concepts}
    docs_by_id = {d.id: d for d in docs}
    written: list[str] = []
    for cid, doc_ids in assignments.items():
        concept = by_id.get(cid)
        if not concept:
            continue
        draft_path = drafts_dir / f"{cid}.md"
        if draft_path.exists():
            continue  # idempotency: never overwrite an existing draft
        try:
            card = distill_concept(
                concept, [docs_by_id[i] for i in doc_ids], distill_llm,
                max_chars=max_chars, today=today,
                related_ids=[c.id for c in concepts if c.id != cid],
            )
            if card is None:
                if failures is not None:
                    failures["distill_failed"] += 1
                continue
            draft_path.write_text(card)
            written.append(f"{cid}.md")
        except Exception as exc:  # noqa: BLE001 - one bad concept must not end the batch
            if failures is not None:
                failures["draft_failed"] += 1
            print(f"[hive] skipping concept {cid!r}: {exc}", flush=True)
            continue
    return sorted(written)


@model_stage
def main() -> None:
    from hive.core.corpus import require_dir
    from hive.gen.config import get_settings
    from hive.gen.load import load_area_local, load_docs, load_docs_local, load_subarea_local
    from hive.gen.profile import load_profile, missing_profile_error

    s = get_settings()
    # Configured, never derived. This was `Path(__file__).parents[3]`, which stopped being
    # the corpus when the corpus became its own repository and started being the engine
    # checkout, where no approved taxonomy has ever lived.
    root = require_dir(s.card_corpus_root, setting="CARD_CORPUS_ROOT",
                       what="the card corpus this pass generates into")
    # Validated before load_profile, not after: load_profile looks for corpus-profile.yaml
    # beside ATOMIC_DIR, so a typo there surfaces one step later as "no corpus profile
    # found" and sends the operator after CORPUS_PROFILE, which is not the setting that is
    # wrong. Local input is required unless R2 was explicitly selected.
    atomic = (require_dir(s.atomic_dir, setting="ATOMIC_DIR",
                          what="the atomic documents to generate from")
              if s.atomic_source == "local" else None)
    # None makes load_profile consult ATOMIC_DIR from the environment again. An empty
    # string prevents R2 mode from discovering a profile beside an ignored local source.
    profile = load_profile(explicit=s.corpus_profile or None,
                           atomic_dir=str(atomic) if atomic is not None else "")
    area = s.slice_area.strip()
    is_sub = area in profile.subareas
    if area and not is_sub and area not in profile.areas:
        if profile.is_empty:
            raise SystemExit(missing_profile_error("functional areas", area,
                                                   local_source=atomic is not None))
        raise SystemExit(
            f"unknown SLICE_AREA '{area}'; {profile.path} defines "
            f"areas: {sorted(profile.areas)}; sub-areas: {sorted(profile.subareas)}")
    if atomic is None:
        # Refuse missing R2 locations before botocore's "Invalid endpoint:" error,
        # which gives the operator no setting to correct.
        for value, setting, what in (
            (s.r2_bucket, "R2_BUCKET", "the bucket the atomic documents are in"),
            (s.r2_prefix, "R2_PREFIX",
             "the prefix they sit under, since a bucket holds more than one dataset"),
            (s.r2_endpoint, "R2_ENDPOINT",
             ("the account the bucket is reached through - unset, botocore raises "
              '"Invalid endpoint:" several frames down instead of naming this setting')),
        ):
            if not value.strip():
                raise SystemExit(
                    f"ATOMIC_SOURCE=r2, but {setting} is not set and there is no way to "
                    f"find {what}. Set {setting}, or use ATOMIC_SOURCE=local with ATOMIC_DIR "
                    "to read local atomic markdown. See .env.example.")
    source = f"ATOMIC_DIR={atomic}" if atomic is not None else f"R2 {s.r2_bucket}/{s.r2_prefix}"
    failures: Counter[str] = Counter()
    inputs: dict = {"source": source, "slice": area or None, "item_count": None}
    record: dict = {"schema_version": 1, "job": "documents", "started_at": datetime.now(UTC).isoformat(),
              "input": inputs,
              "cards_written": 0, "failures": failures}
    phase = "load_documents"
    try:
        if atomic is None:
            import boto3
            s3 = boto3.client("s3", endpoint_url=s.r2_endpoint,
                              aws_access_key_id=s.r2_access_key_id,
                              aws_secret_access_key=s.r2_secret_access_key)
            docs = load_docs(s3, s.r2_bucket, s.r2_prefix)
        elif is_sub:
            docs = load_subarea_local(atomic, area, profile)
        elif area:
            docs = load_area_local(atomic, area, profile)
        else:
            docs = load_docs_local(atomic)
        inputs["item_count"] = len(docs)
        phase = "generate_cards" if docs else "empty_input"
        written = _generate(s, root, area, is_sub, docs, source, failures)
        record["cards_written"] = len(written) if written is not None else 0
        record["outcome"] = ("awaiting_approval" if written is None else
                             "partial" if failures else "ok")
    except (Exception, SystemExit):
        failures[phase] += 1
        record["outcome"] = "failed"
        try:
            _write_record(root / "drafts", area, record)
        except OSError:
            logging.getLogger(__name__).exception("Could not write document run record")
        raise
    else:
        try:
            _write_record(root / "drafts", area, record)
        except OSError:
            logging.getLogger(__name__).warning("Could not write document run record", exc_info=True)


def _write_record(drafts: Path, area: str, record: dict) -> None:
    drafts.mkdir(parents=True, exist_ok=True)
    suffix = f".{quote(area, safe='')}" if area else ""
    path = drafts / f".hive-documents{suffix}.run.json"
    with TemporaryDirectory(dir=drafts) as temp:
        pending = Path(temp) / path.name
        pending.write_text(json.dumps({**record, "finished_at": datetime.now(UTC).isoformat()},
                                      indent=2) + "\n", encoding="utf-8")
        pending.replace(path)


def _generate(s, root: Path, area: str, is_sub: bool, docs: list[Doc], source: str,
              failures: Counter[str]) -> list[str] | None:
    from hive.gen.taxonomy import load_taxonomy, propose_taxonomy, write_taxonomy

    label = area or "the whole corpus"
    stem = f"taxonomy.{area}" if area else "taxonomy"  # per-area taxonomy, areas never clobber
    print(f"loaded {len(docs)} {label} docs from {source}", flush=True)
    if not docs:
        # Before gate 1, because gate 1 is where zero documents stops being empty and
        # starts being wrong: propose_taxonomy hands an empty inventory to a prompt that
        # asks for 25-45 concepts, so the model invents them and write_taxonomy persists
        # the invention as though it had been derived from documents.
        which = (f"the sub-area filter SLICE_AREA={area!r}" if is_sub else
                 f"the area filter SLICE_AREA={area!r}" if area else
                 "no SLICE_AREA filter, so every document under it")
        raise SystemExit(
            f"{source} yielded no documents for {label} ({which}). There is nothing to "
            "generate from, and a taxonomy proposed from an empty inventory is invented "
            f"rather than derived - it would have been written into {root}. Either the "
            "source holds no atomic markdown, or the filter matches none of it.")

    taxonomy_path = root / f"{stem}.yaml"
    if not taxonomy_path.exists():
        from hive.gen.llm import BifrostChat
        tx_llm = BifrostChat(s.bifrost_base, s.bifrost_api_key, s.taxonomy_model,
                             timeout_s=s.bifrost_timeout_s,
                             temperature=s.bifrost_temperature)
        concepts = propose_taxonomy(docs, tx_llm)
        draft_path = root / f"{stem}.draft.yaml"
        write_taxonomy(draft_path, concepts)
        # Name the full paths, not bare filenames. Proposing a taxonomy while an approved
        # one sits in a directory nobody looked at is the failure this whole lookup is
        # about, and a bare filename is the one thing that cannot show you it happened.
        print(f"GATE 1 [{label}]: no {taxonomy_path}, so proposed {len(concepts)} concepts "
              f"→ {draft_path}. Review, then save as {stem}.yaml and re-run.", flush=True)
        return None

    from hive.gen.llm import BifrostChat
    concepts = load_taxonomy(taxonomy_path)
    assign_llm = BifrostChat(s.bifrost_base, s.bifrost_api_key, s.assign_model,
                             timeout_s=s.bifrost_timeout_s,
                             temperature=s.bifrost_temperature)
    distill_llm = BifrostChat(s.bifrost_base, s.bifrost_api_key, s.distill_model,
                              timeout_s=s.bifrost_timeout_s,
                              temperature=s.bifrost_temperature)
    written = generate_drafts(docs, concepts, assign_llm, distill_llm,
                              drafts_dir=root / "drafts", max_chars=s.max_chars,
                              today=datetime.now(UTC).date().isoformat(),
                              pipeline_dir=root / ".pipeline" / (area or "wave-replen"),
                              failures=failures)
    print(f"GATE 2 [{label}]: distilled {taxonomy_path} into {len(written)} draft cards "
          f"→ {root / 'drafts'}. Review, flip status: approved, then run promote.",
          flush=True)
    return written


if __name__ == "__main__":
    main()
