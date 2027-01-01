"""Lint OKF client-memory cards. Structural errors (exit 1): a card whose header cannot be
read, bad client/product, dangling link target, invalid typed link, bad supersedes, status
inconsistency. Also emits conflict CANDIDATES (same client + shared link target/tag) for the LLM conflict scorer to judge, candidates do NOT fail.
Usage: hive cards memory-lint <clients_dir> <concepts_dir>"""
import argparse
import glob
import os
import re
from datetime import date
from types import MappingProxyType

import yaml

from hive.core.corpus import MEMORY, UNREADABLE, require_dir, split_card, unreadable_reason
from hive.gen.links import extract_link_targets, validate_link_entries
from hive.gen.profile import load_profile

# Valid `product:` facet values, from the corpus profile. An empty set means the profile
# does not declare them, and the check is skipped: a hardcoded list rejects every product
# that exists in some other corpus, which is a validator that fails closed on valid data.
ALLOWED_PRODUCTS = set(load_profile().card_products)


class _TextDates(yaml.SafeLoader):
    """Leaves an unquoted date as text, so the lint sees what the author wrote."""


_TextDates.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def _fm(p):
    with open(p) as _fh:
        return split_card(_fh.read(), _TextDates)[0]


# The repository-relative prefix client memory lives under. Card ids are built from it
# here, and `pr_conflict_gate.pr_touches_memory` decides whether a PR needs scoring by
# matching it. Those are the same fact and must not be two strings: pr_conflict_gate.py
# used to hardcode `knowledge/okf/clients/`, a stale monorepo-era prefix that never
# matches the `clients/` corpora this tooling runs against, so the gate matched nothing
# and posted `okf/memory-conflict` success on every memory PR without ever scoring one.
# A gate that reports green on every memory PR is worse than one switched off, because
# the green is evidence of nothing and reads as evidence of something. Import this
# constant instead of restating the string.
CLIENTS_PREFIX = "clients/"


def _memory_files(clients_dir):
    for p in glob.glob(f"{clients_dir}/**/*.md", recursive=True):
        if os.path.basename(p) in ("index.md", "log.md"):
            continue
        rel = os.path.relpath(p, clients_dir)
        parts = rel[:-3].split(os.sep)
        if len(parts) < 3 or parts[1] != MEMORY:
            continue
        yield CLIENTS_PREFIX + "/".join(parts), p


def _memories(clients_dir):
    """{memory id: its header}. One that cannot be read stops this: the conflict gate reports
    success for what it scored, and must not pass a memory that nobody could score."""
    return {cid: _fm(p) for cid, p in _memory_files(clients_dir)}


def _concept_ids(concepts_dir):
    ids = set()
    for p in glob.glob(f"{concepts_dir}/**/*.md", recursive=True):
        if os.path.basename(p) in ("index.md", "log.md"):
            continue
        ids.add(os.path.relpath(p, concepts_dir)[:-3])
    return ids


def _as_list(v):
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


def _link_targets(fm):
    typed = extract_link_targets({"links": fm.get("links")})
    return list(dict.fromkeys(_as_list(fm.get("related")) + typed))


def _valid_optional_day(value: object) -> bool:
    if value in (None, ""):
        return True
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def lint(clients_dir, concepts_dir, known=MappingProxyType({}), unreadable=frozenset()):
    """`known.get(id)` gives the type and client of a card outside these folders, else None.
    `unreadable` holds the ids of cards that exist, but whose header the caller could not read."""
    mems, errors = {}, []
    unreadable = set(unreadable)
    for cid, path in _memory_files(str(clients_dir)):
        try:
            mems[cid] = _fm(path)
        except UNREADABLE as error:
            unreadable.add(cid)
            errors.append(f"{cid}: its header cannot be read: {unreadable_reason(error)}")
    concept_ids = _concept_ids(str(concepts_dir))
    superseded = set()
    for cid, fm in mems.items():
        for field in ("since", "until"):
            if not _valid_optional_day(fm.get(field)):
                errors.append(f"{cid}: {field} must be empty or a valid YYYY-MM-DD date")
        if ALLOWED_PRODUCTS and fm.get("product") not in ALLOWED_PRODUCTS:
            errors.append(f"{cid}: bad or missing product '{fm.get('product')}'")
        errors.extend(validate_link_entries(fm.get("links"), label=cid)[1])
        for rid in _link_targets(fm):
            if rid in concept_ids:
                continue
            if rid in unreadable and not rid.startswith(CLIENTS_PREFIX):
                errors.append(f"{cid}: the header of link target '{rid}' cannot be read")
                continue
            # Outside these folders a link may name a shared card, never another client's.
            outside = known.get(rid)
            if outside is None or outside.get("client"):
                errors.append(f"{cid}: dangling link target '{rid}'")
        # An unreadable header cannot say whose memory it is, so its id must.
        own_memory = f"{CLIENTS_PREFIX}{fm.get('client')}/{MEMORY}/"
        for sid in _as_list(fm.get("supersedes")):
            if isinstance(sid, str) and sid.startswith(own_memory) and sid in unreadable:
                errors.append(f"{cid}: the header of superseded card '{sid}' cannot be read")
                continue
            sup = mems.get(sid)
            if sup is None:
                outside = known.get(sid) or {}
                sup = outside if outside.get("type") == "memory" else None
            if sup is None:
                errors.append(f"{cid}: supersedes unknown memory '{sid}'")
            elif sup.get("client") != fm.get("client"):
                errors.append(f"{cid}: supersedes a different client's memory '{sid}'")
            elif fm.get("status") == "approved":
                superseded.add(sid)
    for sid in superseded:
        if mems.get(sid, {}).get("status") == "approved":
            errors.append(f"{sid}: superseded by an active memory but still status: approved")
    # conflict candidates over ACTIVE memories, grouped by client
    active = {cid: fm for cid, fm in mems.items()
              if fm.get("status") == "approved" and cid not in superseded}
    by_client = {}
    for cid, fm in active.items():
        by_client.setdefault(fm.get("client"), []).append((cid, fm))
    candidates = []
    for items in by_client.values():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                (a, fa), (b, fb) = items[i], items[j]
                shared_rel = set(_link_targets(fa)) & set(_link_targets(fb))
                shared_tag = set(_as_list(fa.get("tags"))) & set(_as_list(fb.get("tags")))
                if shared_rel or shared_tag:
                    candidates.append((a, b))
    return errors, candidates


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive cards memory-lint",
        description="Lint client-memory cards and list same-client conflict candidates.")
    ap.add_argument("clients_dir", help="the corpus clients/ tree")
    ap.add_argument("concepts_dir", help="the corpus concepts/ tree the memories relate to")
    args = ap.parse_args(argv)
    clients = require_dir(args.clients_dir, setting="clients_dir",
                          what="the memory cards to lint")
    concepts = require_dir(args.concepts_dir, setting="concepts_dir",
                           what="the concepts the memories relate to")
    errs, cands = lint(clients, concepts)
    for a, b in cands:
        print(f"CANDIDATE {a} <> {b} (same client, shared subject), score for conflict")
    for e in errs:
        print(f"ERROR {e}")
    print(f"memory_lint: {len(errs)} errors, {len(cands)} conflict candidates")
    return 1 if errs else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
