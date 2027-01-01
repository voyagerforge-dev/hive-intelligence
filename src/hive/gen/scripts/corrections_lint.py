"""Lint OKF correction cards. Errors (exit 1): a card whose header cannot be read,
dangling corrects target, invalid typed link, bad supersedes, status inconsistency. Warning: >1 active
correction on one concept (potential conflict).
Usage: hive cards corrections-lint <concepts_dir>"""
import argparse
import glob
import os
from types import MappingProxyType

from hive.core.corpus import UNREADABLE, require_dir, split_card, unreadable_reason
from hive.gen.links import validate_link_entries


def _fm(p):
    with open(p) as _fh:
        return split_card(_fh.read())[0]


def lint(concepts_dir, known=MappingProxyType({}), unreadable=frozenset()):
    """`known.get(id)` gives the header of a card that exists outside `concepts_dir`, else None.
    `unreadable` holds the ids of cards that exist, but whose header the caller could not read."""
    concepts_dir = str(concepts_dir)
    cards = {}  # id -> fm
    errors, warnings = [], []
    unreadable = set(unreadable)
    for p in glob.glob(f"{concepts_dir}/**/*.md", recursive=True):
        if os.path.basename(p) in ("index.md", "log.md"):
            continue
        cid = os.path.relpath(p, concepts_dir)[:-3]
        try:
            cards[cid] = _fm(p)
        except UNREADABLE as error:
            unreadable.add(cid)
            errors.append(f"{cid}: its header cannot be read: {unreadable_reason(error)}")
    corrections = {cid: fm for cid, fm in cards.items() if fm.get("type") == "correction"}
    active_by_target = {}
    superseded_targets = set()

    def header(card_id):
        if not isinstance(card_id, str):
            return None
        return cards[card_id] if card_id in cards else known.get(card_id)

    def broken(card_id):
        return isinstance(card_id, str) and card_id in unreadable

    for cid, fm in corrections.items():
        errors.extend(validate_link_entries(fm.get("links"), label=cid)[1])
        tgt = fm.get("corrects")
        target = header(tgt)
        if broken(tgt):
            errors.append(f"{cid}: the header of corrects target '{tgt}' cannot be read")
        elif target is None or target.get("type") == "correction":
            errors.append(f"{cid}: dangling corrects target '{tgt}'")
        sup = fm.get("supersedes") or []
        if isinstance(sup, str):
            sup = [sup]
        for sid in sup:
            if broken(sid):
                errors.append(f"{cid}: the header of superseded card '{sid}' cannot be read")
            elif (header(sid) or {}).get("type") != "correction":
                errors.append(f"{cid}: supersedes unknown correction '{sid}'")
            elif fm.get("status") == "approved":
                superseded_targets.add(sid)
        if fm.get("status") == "approved" and target is not None and tgt in cards:
            active_by_target.setdefault(tgt, []).append(cid)
    for sid in superseded_targets:
        if corrections.get(sid, {}).get("status") == "approved":
            errors.append(f"{sid}: superseded by an active correction but still status: approved")
    for tgt, ids in active_by_target.items():
        live = [i for i in ids if i not in superseded_targets]
        if len(live) > 1:
            warnings.append(f"{tgt}: {len(live)} active corrections ({', '.join(live)}), review for conflict")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive cards corrections-lint",
        description="Lint correction cards for dangling targets, bad supersedes and conflicts.")
    ap.add_argument("concepts_dir", help="the corpus concepts/ tree")
    args = ap.parse_args(argv)
    errs, warns = lint(require_dir(args.concepts_dir, setting="concepts_dir",
                                   what="the correction cards to lint"))
    for w in warns:
        print(f"WARN  {w}")
    for e in errs:
        print(f"ERROR {e}")
    print(f"corrections_lint: {len(errs)} errors, {len(warns)} warnings")
    return 1 if errs else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
