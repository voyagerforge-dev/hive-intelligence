"""Ingestion facet pass (`hive cards facet-pass`): stamp closed-taxonomy facet labels on concept cards.

Classifies each concept card against the closed facet taxonomy - one System One Choice per
dimension, validated against the enumerated options - and writes a `facets:` block into
frontmatter, which serving then indexes deterministically for recall (the no-model recall
floor: a paraphrase that shares a synonym with the card reaches it with the semantic service
entirely offline at query time).

OFF unless BOTH `TYPESAFE_API_KEY` and `FACET_TAXONOMY_PATH` are set: with either unset the pass
changes nothing and says so, so a build pipeline can call it unconditionally. A model without
a declared calibration posture is also OFF, clearly, so thresholds tuned for one model are
never silently reused to label a corpus. Idempotent and non-destructive: a card that already
carries a `facets` block is left untouched, and a dimension the model cannot settle
confidently is left unlabelled rather than guessed. In place over the concepts tree, the same
shape as the other post-promote passes.

Usage: hive cards facet-pass <concepts_dir>
"""
from __future__ import annotations

import argparse
from pathlib import Path

from hive.core.corpus import require_dir
from hive.gen.classify_facets import stamp_card
from hive.gen.config import FacetPassSettings
from hive.gen.facet_taxonomy import FacetDimension, load_facet_taxonomy
from hive.gen.facets import read_facets
from hive.gen.systemone import (
    HttpSystemOne,
    SystemOne,
    model_has_calibration_posture,
    parse_declared_models,
)


def process(concepts_dir, taxonomy: list[FacetDimension], systemone: SystemOne, *,
            model: str, confidence_floor: float) -> tuple[int, int]:
    """Stamp facets on every concept card under `concepts_dir`, in place and idempotently.

    Returns (stamped, scanned). Only `type: concept` cards are candidates - they are what
    `find_concepts` searches, and stamping corrections or the on-demand db-object tier would
    spend Jev calls on cards serving never indexes. A card already carrying a `facets` block is
    left untouched, so a re-run never overwrites a curated or prior block."""
    root = Path(concepts_dir)
    stamped = scanned = 0
    for p in sorted(root.rglob("*.md")):
        if p.name in ("index.md", "log.md"):
            continue
        rel = p.relative_to(root)
        if "db" in rel.parts[:-1]:   # concepts/<product>/db/** is the on-demand tier, not searched
            continue
        text = p.read_text()
        fm = read_facets(text)
        if fm.get("type", "concept") != "concept":
            continue
        scanned += 1
        if "facets" in fm:
            continue  # idempotent: never overwrite an existing block
        new_text = stamp_card(text, fm.get("title", ""), fm.get("description", ""),
                              taxonomy, systemone, model=model, confidence_floor=confidence_floor)
        if new_text != text:
            p.write_text(new_text)
            stamped += 1
    return stamped, scanned


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive cards facet-pass",
        description="Classify concept cards against the closed facet taxonomy (System One) and stamp "
                    "the labels into frontmatter, in place and idempotently. OFF unless both "
                    "TYPESAFE_API_KEY and FACET_TAXONOMY_PATH are set.")
    ap.add_argument("concepts_dir", help="the corpus concepts/ tree, rewritten in place")
    args = ap.parse_args(argv)

    settings = FacetPassSettings()
    if not settings.enabled:
        print("facet pass is OFF: set both TYPESAFE_API_KEY and FACET_TAXONOMY_PATH to enable. "
              "No cards changed.")
        return 0

    # Calibration posture gate: a model without a declared posture must not stamp facet
    # labels (which become the no-model recall floor) on unproven thresholds. The validated
    # default is always postured; anything else must be declared after calibrating on
    # held-out in-domain data, otherwise the pass stamps nothing, clearly and loudly.
    # Declared ids are trimmed the same way the serve-side layer trims its comma-separated
    # settings, so an operator's whitespace is never a mismatch between the two packages.
    if not model_has_calibration_posture(
            settings.systemone_model, parse_declared_models(settings.systemone_calibrated_models)):
        print(f"facet pass is OFF: model '{settings.systemone_model}' has no declared "
              "calibration posture. Pin SYSTEMONE_MODEL to a validated model (default "
              "jev-1.13.0), or declare one via SYSTEMONE_CALIBRATED_MODELS after calibrating "
              "the thresholds on held-out in-domain data. No cards changed.")
        return 0

    concepts_dir = require_dir(args.concepts_dir, setting="concepts_dir",
                              what="the concept cards to stamp with facets")
    taxonomy = load_facet_taxonomy(settings.facet_taxonomy_path)
    client = HttpSystemOne(settings.typesafe_api_key, timeout_s=settings.systemone_timeout_s)
    stamped, scanned = process(concepts_dir, taxonomy, client,
                               model=settings.systemone_model,
                               confidence_floor=settings.systemone_confidence_floor)
    print(f"facet pass: stamped {stamped} of {scanned} concept card(s)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
