"""Ingestion facet pass: classify a card against the closed taxonomy (System One), stamp the labels.

At ingestion Hive has the whole card, so it can classify it against each closed facet
dimension - one Choice per dimension, validated against the enumerated options - exactly the
'choose from a fixed set, never invent a label' discipline `assign.py` uses for concepts. The
labels are written into frontmatter (`facets.stamp_facets_mapping`) and then indexed
deterministically by serving, which is the no-model recall floor: a paraphrase that shares a
synonym with the card matches it even with the semantic service entirely offline at query
time. The model id is opaque and passed through as-is; whether a given id may stamp labels at
all is a calibration-posture decision the `hive cards facet-pass` command enforces (see
`hive.gen.systemone.model_has_calibration_posture`).

OFF unless a key is configured and a taxonomy is loaded. A dimension whose Choice fails
transiently, is malformed, ambiguous or under-confident is left UNLABELLED rather than guessed.
This is the same fail-closed stance the query router takes: a bad signal never fabricates a facet. A
permanent failure (bad key, malformed request) propagates loudly instead of silently passing
every card through unstamped.
"""
from __future__ import annotations

from hive.gen.facet_taxonomy import FacetDimension
from hive.gen.facets import stamp_facets_mapping
from hive.gen.systemone import SystemOne, SystemOneTransient, choice_question, parse_choice


def classify_card_facets(title: str, description: str, taxonomy: list[FacetDimension],
                         systemone: SystemOne, *, model: str,
                         confidence_floor: float = 0.6) -> dict[str, str]:
    """The facet labels for one card: {dimension: chosen_option}, only for dimensions the model
    settled confidently on a real option. Empty when the taxonomy is empty (pass is off)."""
    if not taxonomy:
        return {}
    state = {"title": title or "", "description": description or ""}
    facets: dict[str, str] = {}
    for dim in taxonomy:
        options = dict(dim.options)
        options.setdefault("none", "none of these options clearly applies")
        try:
            resp = systemone.ask(
                state, {dim.name: choice_question(
                    f"Which {dim.name} best describes this card?", options)}, model=model)
        except SystemOneTransient:
            continue  # leave this dimension unlabelled rather than guessing
        answers = resp.get("answers", {}) if isinstance(resp, dict) else {}
        if not isinstance(answers, dict):
            continue
        parsed = parse_choice(answers.get(dim.name), options=options)
        if parsed is None:
            continue
        choice, _probs, confidence = parsed
        if choice != "none" and confidence >= confidence_floor:
            facets[dim.name] = choice
    return facets


def stamp_card(card_text: str, title: str, description: str, taxonomy: list[FacetDimension],
               systemone: SystemOne, *, model: str, confidence_floor: float = 0.6) -> str:
    """Classify one card and return it with a `facets:` block stamped, or unchanged when the
    pass produced nothing (off, all-uncertain, or a `facets` block already present)."""
    facets = classify_card_facets(title, description, taxonomy, systemone,
                                  model=model, confidence_floor=confidence_floor)
    return stamp_facets_mapping(card_text, facets)
