"""Which picture of a source each picture of the reader is, and which ones the reader missed.

Docling misses some pictures, such as a picture of the old Word format alone in a table cell. A
raster picture that the reader returned has the pixels of its source, so what is missing is
known by content, not by place. A drawing that the reader renders (EMF, WMF) has other pixels:
it is known by its place, which is the heading or the slide that it stands under and its order
among the raster pictures there. Where the reader returned another number of drawings than the
source holds in such a place, which is which is not known, and none of them is paired. If such a
place holds nothing but metafiles whose text code reads from the source, each picture of the
reader there is a rendering of one of them. If it holds another picture too, such as a raster
picture that the reader did not return as it is or a metafile with no readable text, a picture of
the reader there may be the only view of that one.
"""
from __future__ import annotations

from collections.abc import Hashable, Sequence
from dataclasses import dataclass

from hive.ingest.images import Pixels


@dataclass(frozen=True)
class Unsure:
    """A place where the drawings cannot be told apart."""

    # The drawings of the source there.
    drawings: tuple[int, ...]
    # How many of them the reader surely did not return.
    missing: int
    # The pictures of the reader there, if each of them renders a metafile of the place that
    # code reads. Empty if the place also holds another picture.
    renderings: tuple[int, ...]


@dataclass(frozen=True)
class Match:
    # {picture of the reader: picture of the source}
    pairs: dict[int, int]
    # Pictures of the source that the reader surely did not return.
    missing: tuple[int, ...]
    unsure: tuple[Unsure, ...]


def match(source: Sequence[Pixels | None], returned: Sequence[tuple[bool, Pixels | None]],
          source_places: Sequence[Hashable], returned_places: Sequence[Hashable],
          metafiles: Sequence[bool]) -> Match:
    """`source` holds the pixels of each source picture, None where it is no raster picture.
    `returned` holds, for each picture of the reader, whether it has an image and its pixels.
    The places say where each picture of either side stands, in the same terms. `metafiles`
    says which source pictures are metafiles whose text code reads."""
    pairs: dict[int, int] = {}
    # Pictures of the reader that render a metafile that code reads, though which one is not
    # known.
    copies: set[int] = set()
    free = list(range(len(source)))

    def pair(accepts) -> None:
        for number, (has_image, found) in enumerate(returned):
            if number in pairs or number in copies:
                continue
            at = next((s for s in free if accepts(source[s], has_image, found)), None)
            if at is not None:
                pairs[number] = at
                free.remove(at)

    pair(lambda wanted, _, found: wanted is not None and found is not None
         and wanted.digest == found.digest)
    # The same size: a reader that decodes with another library gives other pixels.
    pair(lambda wanted, _, found: wanted is not None and found is not None
         and (wanted.width, wanted.height) == (found.width, found.height))
    rasters = dict(pairs)

    def segment(places: Sequence[Hashable], at: int, paired) -> tuple[Hashable, int]:
        """The place of a picture, and how many paired raster pictures stand before it there."""
        return places[at], sum(1 for other in paired if other < at and places[other] == places[at])

    drawings: dict[tuple[Hashable, int], list[int]] = {}
    # Places with a raster picture of the source that no picture of the reader answers for.
    unanswered: set[tuple[Hashable, int]] = set()
    for at in free:
        place = segment(source_places, at, rasters.values())
        if source[at] is None:
            drawings.setdefault(place, []).append(at)
        else:
            unanswered.add(place)
    renderings: dict[tuple[Hashable, int], list[int]] = {}
    for number in range(len(returned)):
        if number not in pairs:
            renderings.setdefault(segment(returned_places, number, rasters), []).append(number)
    missing: list[int] = []
    unsure: list[Unsure] = []
    for key, wanted in drawings.items():
        found = renderings.get(key, [])
        if len(found) == len(wanted):
            pairs.update(zip(found, wanted, strict=True))
        elif found:
            only = key not in unanswered and all(metafiles[at] for at in wanted)
            rendered = tuple(found) if only else ()
            copies.update(rendered)
            unsure.append(Unsure(tuple(wanted), max(0, len(wanted) - len(found)), rendered))
        else:
            missing += wanted
    free = [at for at in free if source[at] is not None]
    # A picture with no image is one the reader saw and could not load.
    pair(lambda _, has_image, __: not has_image)
    return Match(pairs, tuple(sorted(missing + free)), tuple(unsure))
