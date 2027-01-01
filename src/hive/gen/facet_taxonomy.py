"""The closed, code-enumerated facet taxonomy - the shared vocabulary bridge.

The whole point of facet alignment is that ingestion and query time classify against the
*same* fixed set of labels, so a query and the right card land in the same bucket even when
they share no surface words. That only holds if the label set is closed: the model may *choose*
among these options, never invent one. Adding a facet or an option is a reviewed change to the
taxonomy file, not a model whim, and each dimension stays within the Choice limit of 255
options.

The taxonomy is data, loaded from YAML, so it is calibratable without a code change and ships
empty by default (no taxonomy -> no facet classification, at either end). Shape:

    dimensions:
      - name: topic
        options:
          rate-control: "throttling, governors, rate limiting, flow limits"
          allocation: "assigning inventory or capacity to work"
      - name: applicability
        options:
          widget: "applies to the widget product line"
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

CHOICE_MAX_OPTIONS = 255  # a TypeSafe Choice accepts at most this many options


@dataclass(frozen=True)
class FacetDimension:
    name: str
    options: dict[str, str]  # option id -> human description, for the Choice criteria


class FacetTaxonomyError(ValueError):
    """A taxonomy file that would not classify safely (empty dimension, or over the Choice limit)."""


def parse_facet_taxonomy(data: dict) -> list[FacetDimension]:
    """Validate and build dimensions from already-loaded YAML data.

    Refuses a dimension with no options or more than 255 (a Choice cannot carry it), naming the
    dimension, rather than silently classifying against a broken taxonomy - the same
    fail-loud-on-config stance the rest of the engine takes."""
    out: list[FacetDimension] = []
    for dim in (data or {}).get("dimensions", []) or []:
        name = dim.get("name")
        options = dim.get("options") or {}
        if not name or not isinstance(options, dict) or not options:
            raise FacetTaxonomyError(f"facet dimension {name!r} has no options")
        if len(options) > CHOICE_MAX_OPTIONS:
            raise FacetTaxonomyError(
                f"facet dimension {name!r} has {len(options)} options, over the Choice limit "
                f"of {CHOICE_MAX_OPTIONS}")
        out.append(FacetDimension(name=name, options={str(k): str(v) for k, v in options.items()}))
    return out


def load_facet_taxonomy(path: str | Path | None) -> list[FacetDimension]:
    """Load the taxonomy, or return [] when unset/missing so both ends simply skip facet work.

    An unset path is a legitimate 'off', like CLIENTS_DIR; but a path that is *set* and does
    not exist is a misconfiguration and refuses, naming the path, rather than silently
    disabling the facet arm."""
    if path is None:
        return []
    text = str(path).strip()
    if not text:
        return []
    p = Path(text).expanduser()
    if not p.is_file():
        raise FacetTaxonomyError(f"FACET_TAXONOMY_PATH is set to {text!r}, which is not a file")
    return parse_facet_taxonomy(yaml.safe_load(p.read_text()) or {})
