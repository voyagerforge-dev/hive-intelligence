"""Where every picture and edge stands, and the records and the ledger that say so.

Nothing here writes. The result follows from the sources, the transcriptions, the decisions of
the job and the decisions that earlier jobs made about the same pictures, so it can be built
again after any of them changes.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from hive.ingest.credentials import holds_credentials
from hive.ingest.diagram.model import (
    BOTH,
    DERIVATIONS,
    EXACT,
    FORWARD,
    GEOMETRIC,
    LABELS_ONLY,
    TRANSCRIBED,
    UNDIRECTED,
    mermaid,
)
from hive.ingest.diagram.state import DiagramState
from hive.ingest.jobs import Job
from hive.ingest.ladder import (
    CLAUDE,
    CODE,
    CONTENT_CHOICE,
    DECIDED,
    DECORATION_CHOICE,
    EDGE,
    HOLDS,
    REJECT,
    RULE_EDGE_DOUBTED,
    RULE_WITHHELD_PICTURE,
    TEXT,
    UNVERIFIED,
    WAITING_CLAUDE,
    WAITING_PERSON,
    WRONG,
    Decision,
)
from hive.ingest.ledger import GAP, LEFT_OUT, MASKED, RECORDED
from hive.ingest.names import shown

PICTURE_OPTIONS = {
    DECORATION_CHOICE: "A logo, an icon, a banner, a photograph or another ornament: it holds "
                       "nothing that the document says.",
    CONTENT_CHOICE: "A diagram, a screenshot, a table or another picture that holds information.",
}
EDGE_OPTIONS = {
    HOLDS: "The edge is right: its two ends, its direction and its label fit the drawing.",
    WRONG: "The edge is wrong: it joins other ends, points another way, or does not exist.",
}
TEXT_OPTIONS = {
    HOLDS: "The text is right: the picture shows it as it was read.",
    WRONG: "The text is wrong: it is misread, or the picture does not show it.",
}

# What became of a picture.
DECORATION, TRANSCRIPT, LABELS = "decoration", "transcribed", "labels only"
TABLE_READ, SCREENSHOT_READ = "read as table", "read as screenshot"
PREVIEW, UNREAD = "read from its drawing", "not read"
NOT_VERIFIED = "not verified"
WAIT_DECIDE = "waiting for decide"
WAIT_TRANSCRIPTION = "waiting for transcription"
WAIT_SECOND_LOOK = "waiting for second look"
WAIT_PERSON = "waiting for a person"
PICTURE_STATES = (DECORATION, TRANSCRIPT, LABELS, TABLE_READ, SCREENSHOT_READ, PREVIEW, UNREAD,
                  NOT_VERIFIED, WAIT_DECIDE, WAIT_TRANSCRIPTION, WAIT_SECOND_LOOK, WAIT_PERSON)
_WAITING = {
    WAIT_DECIDE: "waits for decide: whether it is content is not judged yet",
    WAIT_TRANSCRIPTION: "waits for transcription",
    WAIT_SECOND_LOOK: "waits for a second look",
    WAIT_PERSON: "waits for a person",
}
_PENDING_CHECK = "pending: a label check of its transcription failed and waits for a person"
_PENDING_SECOND_LOOK = (
    "pending: a label check of its transcription failed and waits for a second look"
)
_PENDING_PICTURE = "pending: its transcription waits for a person to settle what the picture is"
_PENDING_DISPUTE = "pending: Jev and Claude disagree on its transcription, which waits for a person"
_PENDING_JEV = "pending: Jev has not checked its transcription yet: run decide"

# Where the review of an edge or of a transcribed text stands.
NOT_NEEDED, UNCHECKED = "not needed", "unchecked"
REVIEW_CLAUDE, REVIEW_PERSON = "waiting-claude", "waiting-person"
CONFIRMED, REJECTED, REVIEW_UNVERIFIED = "confirmed", "rejected", "unverified"
SETTLED = (NOT_NEEDED, CONFIRMED, REJECTED, REVIEW_UNVERIFIED)
# How much of what Claude read goes into one question.
_SPOKEN = 1000

# A picture this small, in pixels, is an icon or a bullet.
_TINY_SIDE, _TINY_AREA = 16, 48 * 48
# At this confidence the class that Docling gives a picture settles what code can settle.
_SURE = 0.9
_ORNAMENTS = frozenset({"logo", "icon", "signature", "stamp", "bar_code", "qr_code"})
_INFORMATIVE = frozenset({
    "flow_chart", "table", "engineering_drawing", "bar_chart", "line_chart", "pie_chart",
    "scatter_plot", "box_plot", "screenshot_from_computer", "screenshot_from_manual"})
_TABLES = frozenset({"table"})
_ARROWS = {FORWARD: "->", BOTH: "<->", UNDIRECTED: "--"}
SECRET_WHY = "its text reads like it holds credentials: not sent to Jev"
_EVIDENCE_PLACES, _EVIDENCE_TEXTS = 4, 40


@dataclass
class Picture:
    """One picture, with every place that shows it, and what became of it."""

    sha256: str
    dhash: str | None = None
    places: list[dict[str, Any]] = field(default_factory=list)
    view: str | None = None
    format: str = "unknown"
    width: int = 0
    height: int = 0
    classes: dict[str, Any] | None = None
    furniture: bool = False
    preview: str | None = None
    page: dict[str, Any] | None = None
    credential: bool = False
    state: str = UNREAD
    actor: str | None = None
    reason: str = ""
    decision: Decision | None = None
    transcription: dict[str, Any] | None = None
    check: Decision | None = None
    reused: dict[str, Any] | None = None
    kind_hint: str = ""
    reading: dict[str, Any] | None = None
    # The id that cards cite, once the picture has a record.
    record: str | None = None

    @property
    def id(self) -> str:
        return f"pic-{self.sha256[:12]}"

    @property
    def paths(self) -> list[str]:
        return list(dict.fromkeys(str(p["path"]) for p in self.places))

    def texts(self) -> list[str]:
        """What the files say at the places of the picture."""
        found: list[str] = []
        for place in self.places:
            found += [str(place.get(k) or "") for k in ("section", "caption", "alt", "title")]
            found += [str(t) for k in ("context", "found") for t in place.get(k) or []]
        return [t for t in dict.fromkeys(found) if t.strip()]

    def evidence(self) -> dict[str, Any] | None:
        """What a judge is told about the picture, or None when no text says anything."""
        places = []
        for place in self.places:
            said = {"section": place.get("section"), "caption": place.get("caption"),
                    "alt": place.get("alt"), "title": place.get("title"),
                    "text_around": place.get("context"), "text_in_picture": place.get("found")}
            said = {k: v for k, v in said.items() if v}
            if set(said) - {"section"}:
                places.append({"file": shown(place["path"]), **said})
        if not places:
            return None
        about: dict[str, Any] = {"format": self.format, "width": self.width,
                                 "height": self.height}
        if self.classes:
            about["class"] = self.classes
        return {"picture": about, "places": places[:_EVIDENCE_PLACES]}

    @property
    def secret(self) -> bool:
        return self.credential or holds_credentials(self.texts())


@dataclass(frozen=True)
class Question:
    """An edge, or a text of a transcription, that no one has judged yet."""

    # The questions of one group share their evidence and go in one request.
    group: str
    ref: str
    # The decision kind: `EDGE` or `TEXT`.
    kind: str
    subjects: list[str]
    instructions: str
    evidence: dict[str, Any]
    secret: bool
    about: str
    # What Claude said, when Claude read the edge.
    claim: str | None = None
    view: str = ""


@dataclass
class Resolved:
    pictures: dict[str, Picture]
    records: list[dict[str, Any]]
    ledger: list[dict[str, Any]]
    questions: list[Question]
    drawings: list[dict[str, Any]]


def _gathered(sources: Mapping[str, Mapping[str, Any]]) -> dict[str, Picture]:
    entries = [e for source in sources.values() for e in source["pictures"]]
    # The record of a document says where its pictures stand better than the package does.
    recorded = {(e["place"]["path"], e["sha256"]) for e in entries if "record" in e["place"]}
    pictures: dict[str, Picture] = {}
    for entry in entries:
        place = entry["place"]
        picture = pictures.setdefault(entry["sha256"], Picture(entry["sha256"]))
        # Only the reading of the file itself may know that a picture previews a drawing.
        picture.preview = picture.preview or entry["preview"]
        if ((place["path"], entry["sha256"]) in recorded and "record" not in place
                and not entry["furniture"]):
            continue
        picture.places.append(place)
        picture.dhash = picture.dhash or entry.get("dhash")
        picture.view = picture.view or entry["view"]
        if picture.format == "unknown":
            picture.format = entry["format"]
        picture.width = picture.width or entry["width"]
        picture.height = picture.height or entry["height"]
        picture.classes = picture.classes or entry["classes"]
        picture.furniture = picture.furniture or entry["furniture"]
        picture.page = picture.page or entry["page"]
        picture.credential = picture.credential or entry["credential"]
    return pictures


def _classed(picture: Picture, names: frozenset[str]) -> str | None:
    classes = picture.classes
    if classes and classes["name"] in names and classes["confidence"] >= _SURE:
        return f"{classes['name']} ({classes['confidence']:.2f})"
    return None


def _is_table(picture: Picture) -> bool:
    return picture.kind_hint == "table" or _classed(picture, _TABLES) is not None


def _by_code(picture: Picture) -> bool:
    """Settle what code can settle. Returns whether it did."""
    ornament = _classed(picture, _ORNAMENTS)
    if picture.preview:
        picture.state, picture.actor = PREVIEW, CODE
        picture.reason = f"the preview of an embedded drawing, read exactly as {picture.preview}"
        picture.record = picture.preview
    elif picture.furniture:
        picture.state, picture.actor = DECORATION, CODE
        picture.reason = ("it stands in a page header, a page footer, a slide template or a "
                          "background")
    elif picture.page:
        picture.state, picture.actor = LABELS, CODE
        picture.reason = "code reads the text records of the picture"
    elif picture.width and (min(picture.width, picture.height) <= _TINY_SIDE
                            or picture.width * picture.height <= _TINY_AREA):
        picture.state, picture.actor = DECORATION, CODE
        picture.reason = f"too small to hold content: {picture.width} by {picture.height} pixels"
    elif ornament:
        picture.state, picture.actor = DECORATION, CODE
        picture.reason = f"Docling classes it as {ornament}"
    elif picture.view is None:
        picture.state = UNREAD
        picture.reason = (f"no session can open this {picture.format} picture, and code reads no "
                          "text of it")
    else:
        return False
    return True


def _kind_hint(decision: Decision | None) -> str:
    if decision is None:
        return ""
    for step in reversed(decision.steps):
        hint = step.get("kind_hint")
        if isinstance(hint, str) and hint.strip():
            return hint.strip()
    return ""


def _verdict(picture: Picture, decisions: Mapping[str, Decision],
             transcriptions: Mapping[str, dict[str, Any]],
             reused: Mapping[str, dict[str, Any]],
             readings: Mapping[str, dict[str, Any]] | None = None) -> None:
    own = decisions.get(picture.sha256)
    latest = transcriptions.get(picture.sha256)
    picture.decision = own
    picture.kind_hint = _kind_hint(own)
    earlier = reused.get(picture.sha256)
    if earlier and own is None and latest is None:
        picture.reused, picture.actor = earlier, earlier["actor"]
        picture.reason = f"{earlier['reason']} (decided in job {earlier['job']})"
        if earlier["outcome"] == DECORATION:
            picture.state = DECORATION
        else:
            picture.state, picture.transcription = TRANSCRIPT, earlier["transcription"]
        return
    if _by_code(picture):
        return
    check = decisions.get(f"{picture.sha256}:{latest['number']}") if latest else None
    if check is not None and check.choice == REJECT:
        latest = None
    if own is not None and own.status == WAITING_PERSON:
        picture.state, picture.transcription = WAIT_PERSON, latest
    elif own is not None and own.status == DECIDED and own.choice == DECORATION_CHOICE:
        picture.state, picture.actor, picture.reason = DECORATION, own.actor, own.why
        return
    elif own is not None and own.status == DECIDED and own.rule == RULE_WITHHELD_PICTURE:
        picture.state, picture.actor, picture.reason = NOT_VERIFIED, own.actor, own.why
        return
    elif latest is not None:
        picture.transcription, picture.check = latest, check
        if check is not None and check.status == WAITING_PERSON:
            picture.state = WAIT_PERSON
        elif check is not None and check.status == WAITING_CLAUDE:
            picture.state = WAIT_SECOND_LOOK
        else:
            picture.state, picture.actor, picture.reason = TRANSCRIPT, CLAUDE, latest["reason"]
            return
    elif readings and (reading := readings.get(picture.sha256)):
        picture.reading, picture.actor = reading, CODE
        if reading["kind"] == "table":
            picture.state, picture.reason = TABLE_READ, "table grid read locally by reader"
        elif reading["kind"] == "screenshot":
            picture.state = SCREENSHOT_READ
            picture.reason = "screenshot read locally by reader"
        else:
            picture.state = LABELS
            picture.reason = "labels only: machine-read flat raster diagram; edges are not read"
        return
    elif own is None and not _classed(picture, _INFORMATIVE) and picture.evidence():
        picture.state = WAIT_DECIDE
    elif own is None and picture.secret:
        picture.state, picture.actor, picture.reason = NOT_VERIFIED, CODE, "not verified"
        return
    else:
        picture.state = WAIT_TRANSCRIPTION
    picture.reason = _WAITING[picture.state]


def _review(derivation: str, decision: Decision | None) -> dict[str, Any]:
    if derivation == EXACT:
        return {"state": NOT_NEEDED}
    if decision is None:
        return {"state": UNCHECKED}
    if decision.status == WAITING_CLAUDE:
        return {"state": REVIEW_CLAUDE}
    if decision.status == WAITING_PERSON:
        return {"state": REVIEW_PERSON}
    if decision.choice == UNVERIFIED:
        return {"state": REVIEW_UNVERIFIED, "actor": decision.actor, "why": decision.why}
    result: dict[str, Any] = {
        "state": CONFIRMED if decision.choice == HOLDS else REJECTED,
        "actor": decision.actor, "why": decision.why}
    if decision.rule:
        result["rule"] = decision.rule
    if decision.rule == RULE_EDGE_DOUBTED:
        result["doubted_by_jev"] = True
    if decision.reused:
        result["reused"] = dict(decision.reused)
    return result


def _spoken(source: str, target: str, arrow: str, label: str) -> str:
    one_line = " ".join
    said = f"{one_line(source.split())} {_ARROWS[arrow]} {one_line(target.split())}"
    return f"{said}, label '{one_line(label.split())}'" if label else said


def _counted(elements: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    return {state: sum(1 for e in elements if e["state"] == state)
            for state in (RECORDED, LEFT_OUT, GAP)}


def _unique(elements: list[dict[str, Any]], element: dict[str, Any]) -> dict[str, Any]:
    stem, copy = element["id"], 2
    taken = {e["id"] for e in elements}
    while element["id"] in taken:
        element["id"], copy = f"{stem}~{copy}", copy + 1
    elements.append(element)
    return element


def _drawing(drawing: Mapping[str, Any], decisions: Mapping[str, Decision],
             questions: list[Question],
             ledger: list[dict[str, Any]]) -> dict[str, Any] | None:
    cite = f"{drawing['id']}@{drawing['version']}"
    path = drawing["paths"][0]
    secret = bool(drawing["credential"])
    metafile = drawing["format"] in ("emf", "wmf")
    nodes: list[dict] = []
    edges: list[dict] = []
    labels: list[dict] = []
    elements: list[dict[str, Any]] = []
    for page in drawing["pages"]:
        prefix = "" if page["number"] == 1 else f"p{page['number']}-"
        names = {n["key"]: n["label"] for n in page["nodes"]}
        nodes += [{"id": f"{prefix}n{n['key']}", "label": n["label"], "page": page["number"],
                   **({"detail": n["detail"]} if n["detail"] else {})} for n in page["nodes"]]
        rejected: dict[str, dict] = {}
        evidence = {
            "file": shown(path), "page": page["name"], "title": page["title"],
            "boxes": [n["label"] for n in page["nodes"]][:_EVIDENCE_TEXTS],
            "texts": [t["text"] for t in page["labels"]][:_EVIDENCE_TEXTS]}
        for edge in page["edges"]:
            identity = f"{prefix}e{edge['key']}"
            ref = f"{cite}#{identity}"
            review = _review(edge["derivation"], decisions.get(ref))
            edges.append({
                "id": identity, "from": f"{prefix}n{edge['source']}",
                "to": f"{prefix}n{edge['target']}", "label": edge["label"],
                "arrow": edge["arrow"], "derivation": edge["derivation"], "page": page["number"],
                **({"how": edge["how"]} if edge["how"] else {}),
                **({"detail": edge["detail"]} if edge["detail"] else {}), "review": review})
            if review["state"] == REJECTED:
                rejected[edge["key"]] = review
            if review["state"] != UNCHECKED:
                continue
            spoken = _spoken(names[edge["source"]], names[edge["target"]], edge["arrow"],
                             edge["label"])
            questions.append(Question(
                group=f"{cite}#{page['number']}", ref=ref, kind=EDGE,
                subjects=list(drawing["paths"]),
                instructions=f"Is this edge of the drawing right: {spoken}? Code read it from "
                             f"where the shapes lie ({edge['how']}). Judge by the texts of the "
                             "drawing.",
                evidence=evidence, secret=secret,
                about=(f"edge {identity} of page {page['number']}" if secret
                       else f"edge {identity} of page {page['number']}: {spoken}")))
        labels += [{"id": f"{prefix}{t['key']}", "text": t["text"], "role": t["role"],
                    "page": page["number"],
                    **({"x": t["x"], "y": t["y"]} if t["x"] is not None else {})}
                   for t in page["labels"]]
        for shape in page["elements"]:
            kind = ("slide" if shape["role"] == "slide" else "page" if shape["role"] == "page"
                    else "text" if metafile else "shape")
            element = {"id": f"{cite}#{prefix}{shape['key']}", "kind": kind,
                       "role": shape["role"], "state": shape["state"], "reason": shape["reason"],
                       "actor": shape["actor"], "text": shape["text"], "path": path}
            if secret and element["text"]:
                element["text"] = "withheld: the drawing reads like it holds credentials"
            if kind == "shape" and shape["key"] in rejected:
                why = rejected[shape["key"]]
                element.update(state=LEFT_OUT, actor=why["actor"],
                               reason=f"the edge is rejected: {why['why']}")
                if "rule" in why:
                    element["rule"] = why["rule"]
                if "reused" in why:
                    element["reused"] = why["reused"]
            _unique(elements, element)
    if metafile:
        read = ("labels only: code does not read the lines of a metafile, so no edge is known"
                if labels else "code reads no text of this picture, and does not read its drawing")
        _unique(elements, {"id": f"{cite}#edges", "kind": "edges", "state": GAP, "reason": read,
                           "actor": None, "path": path})
    record = None
    if nodes or edges or labels:
        derivation = (LABELS_ONLY if metafile else
                      GEOMETRIC if any(e["derivation"] == GEOMETRIC for e in edges) else EXACT)
        record = {
            "type": "diagram-record", "id": drawing["id"], "version": drawing["version"],
            "cite": cite, "kind": "labels" if metafile else "diagram", "derivation": derivation,
            "source": {"files": [shown(p) for p in drawing["paths"]],
                       "format": drawing["format"]},
            "shapes": _counted(elements), "nodes": nodes, "edges": edges, "labels": labels,
            "mermaid": mermaid(nodes, edges)}
    for element in elements:
        element["record"] = record and cite
    ledger.extend(elements)
    return record


def _identity(picture: Picture, namespace: str) -> tuple[str, str]:
    name = "/".join(p for p in (namespace, "diagram", picture.id) if p)
    return name, f"sha-{picture.sha256[:8]}"


def _source(picture: Picture) -> dict[str, Any]:
    return {"sha256": picture.sha256, "picture": picture.view,
            "files": [shown(p) for p in picture.paths],
            "places": [f"{p['record']}#{p['figure']}" for p in picture.places if "record" in p]}


def _label_record(picture: Picture, namespace: str,
                  ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """A metafile inside a document: what code reads of it."""
    identity, version = _identity(picture, namespace)
    cite = f"{identity}@{version}"
    page = picture.page or {}
    elements: list[dict[str, Any]] = []
    for shape in page.get("elements", []):
        _unique(elements, {
            "id": f"{cite}#{shape['key']}", "kind": "text", "role": shape["role"],
            "state": shape["state"], "reason": shape["reason"], "actor": shape["actor"],
            "text": ("withheld: the picture reads like it holds credentials"
                     if picture.credential and shape["text"] else shape["text"]),
            "path": picture.paths[0], "record": cite})
    _unique(elements, {
        "id": f"{cite}#edges", "kind": "edges", "state": GAP, "actor": None, "record": cite,
        "reason": "labels only: code does not read the lines of a metafile, so no edge is known",
        "path": picture.paths[0]})
    ledger.extend(elements)
    labels = [{"id": t["key"], "text": t["text"], "role": t["role"],
               **({"x": t["x"], "y": t["y"]} if t["x"] is not None else {})}
              for t in page.get("labels", [])]
    return {"type": "diagram-record", "id": identity, "version": version, "cite": cite,
            "kind": "labels", "derivation": LABELS_ONLY, "source": _source(picture),
            "shapes": _counted(elements), "nodes": [], "edges": [], "labels": labels,
            "mermaid": ""}


def reads_secret(picture: Picture, transcription: Mapping[str, Any], ocr: Sequence[str]) -> bool:
    """Whether the files, OCR or the transcription of a picture read like they hold
    credentials."""
    return picture.secret or holds_credentials([
        *(n["label"] for n in transcription["nodes"]),
        *(e["label"] for e in transcription["edges"]),
        *(cell for row in transcription["rows"] for cell in row),
        *transcription["labels"], *ocr])


def _said(text: str) -> str:
    said = " ".join(text.split())
    return said if len(said) <= _SPOKEN else f"{said[:_SPOKEN]}..."


def _transcribed_record(picture: Picture, namespace: str, decisions: Mapping[str, Decision],
                        questions: list[Question], ocr: Sequence[str]) -> dict[str, Any]:
    """The record of a transcription, and where the picture stands with it: its record is
    published only once every edge and text of it is reviewed."""
    transcription = picture.transcription or {}
    secret = reads_secret(picture, transcription, ocr)
    identity, version = _identity(picture, namespace)
    cite = f"{identity}@{version}"
    names = {n["id"]: n["label"] for n in transcription["nodes"]}
    ids = {key: f"n{number}" for number, key in enumerate(names, 1)}
    reused = (picture.reused or {}).get("reviews", {})
    labels_wait = picture.state in (WAIT_PERSON, WAIT_SECOND_LOOK)
    evidence = {**(picture.evidence() or {"picture": {"format": picture.format}}),
                **({"read_by_ocr": list(ocr)} if ocr else {})}
    reviews: list[dict[str, Any]] = []

    def reviewed(name: str, kind: str, what: str, said: str) -> dict[str, Any]:
        ref = f"{picture.sha256}:{transcription['number']}:{name}"
        review = reused.get(name) or _review(TRANSCRIBED, decisions.get(ref))
        reviews.append(review)
        if review["state"] == UNCHECKED and not labels_wait:
            about = f"{what} {name} of {picture.id}"
            questions.append(Question(
                group=cite, ref=ref, kind=kind, subjects=picture.paths,
                instructions=f"Claude read this {what} from a picture: {said}. Do the texts of "
                             "the file support it?",
                evidence=evidence, secret=secret,
                about=about if secret else f"{about}: {said}",
                claim=transcription["reason"], view=picture.view or ""))
        return review

    edges = [
        {"id": f"e{number}", "from": ids[edge["from"]], "to": ids[edge["to"]],
         "label": edge["label"], "arrow": FORWARD, "derivation": TRANSCRIBED,
         "review": reviewed(f"e{number}", EDGE, "edge", _said(_spoken(
             names[edge["from"]], names[edge["to"]], FORWARD, edge["label"])))}
        for number, edge in enumerate(transcription["edges"], 1)]
    nodes = [{"id": ids[key], "label": label,
              "review": reviewed(ids[key], TEXT, "node label", f"'{_said(label)}'")}
             for key, label in names.items()]
    labels = [{"id": f"l{number}", "text": label,
               "review": reviewed(f"l{number}", TEXT, "label", f"'{_said(label)}'")}
              for number, label in enumerate(transcription["labels"], 1)]
    rows = [{"id": f"r{number}", "cells": cells,
             "review": reviewed(f"r{number}", TEXT, "table row", f"'{_said(' | '.join(cells))}'")
             if any(cells) else {"state": NOT_NEEDED}}
            for number, cells in enumerate(transcription["rows"], 1)]
    states = {review["state"] for review in reviews}
    if labels_wait:
        if picture.check is not None:
            picture.reason = (_PENDING_SECOND_LOOK
                              if picture.check.status == WAITING_CLAUDE
                              else _PENDING_CHECK)
        else:
            picture.reason = _PENDING_PICTURE
    elif REVIEW_PERSON in states:
        picture.state, picture.reason = WAIT_PERSON, _PENDING_DISPUTE
    elif not states <= set(SETTLED):
        picture.state, picture.reason = WAIT_DECIDE, _PENDING_JEV
    if picture.reused:
        review = picture.reused["review"]
    elif picture.check is not None:
        review = {"state": CONFIRMED, "actor": picture.check.actor, "why": picture.check.why,
                  **({"rule": picture.check.rule} if picture.check.rule else {})}
    else:
        review = {"state": CONFIRMED, "actor": CODE, "why": "every label is found in the files"}
    record = {
        "type": "diagram-record", "id": identity, "version": version, "cite": cite,
        "kind": transcription["kind"], "derivation": TRANSCRIBED, "source": _source(picture),
        "nodes": nodes, "edges": edges, "labels": labels, "rows": rows,
        "checked": {"labels": transcription["checked"]}, "review": review,
        "mermaid": mermaid(nodes, edges)}
    if picture.reused:
        record["reused_from"] = picture.reused["job"]
    return record


def _raster_label_record(picture: Picture, reading: Mapping[str, Any], namespace: str,
                         ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """A machine-read flat raster diagram: saved as a `labels-only` record with `#edges` marked
    as a gap, matching metafile handling."""
    identity, version = _identity(picture, namespace)
    cite = f"{identity}@{version}"
    elements: list[dict[str, Any]] = []
    labels: list[dict[str, Any]] = []
    for number, item in enumerate(reading.get("labels") or [], 1):
        key = str(item.get("id") or number)
        text = str(item.get("text") or "")
        if not text:
            continue
        label_entry: dict[str, Any] = {"id": key, "text": text, "role": str(item.get("role", "text"))}
        if item.get("x") is not None and item.get("y") is not None:
            label_entry["x"] = item["x"]
            label_entry["y"] = item["y"]
        labels.append(label_entry)
        _unique(elements, {
            "id": f"{cite}#{key}", "kind": "text", "role": "label", "state": RECORDED,
            "reason": None, "actor": None, "text": text, "path": picture.paths[0], "record": cite})
    for number, masked in enumerate(reading.get("masked") or [], 1):
        _unique(elements, {
            "id": f"{picture.id}#mask-{number}", "kind": MASKED, "state": LEFT_OUT,
            "reason": f"a secret value is masked: {masked['detector']}", "actor": CODE,
            **masked, "path": picture.paths[0], "record": cite})
    _unique(elements, {
        "id": f"{cite}#edges", "kind": "edges", "state": GAP, "actor": None, "record": cite,
        "reason": ("labels only: flat raster diagram read locally without edge extraction, "
                   "so no edge is known"),
        "path": picture.paths[0]})
    ledger.extend(elements)
    record: dict[str, Any] = {
        "type": "diagram-record", "id": identity, "version": version, "cite": cite,
        "kind": "labels", "derivation": LABELS_ONLY, "source": _source(picture),
        "shapes": _counted(elements), "nodes": [], "edges": [], "labels": labels,
        "mermaid": "",
    }
    if reading.get("converter"):
        record["converter"] = dict(reading["converter"])
    return record


def _table_rows_from_grids(tables: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    row_number = 0
    for table in tables:
        by_row: dict[int, dict[int, str]] = {}
        for cell in table.get("cells") or []:
            row, col = cell.get("row"), cell.get("col")
            if not isinstance(row, int):
                continue
            placed = by_row.setdefault(row, {})
            if not isinstance(col, int):
                col = max(placed, default=-1) + 1
            placed[col] = str(cell.get("text") or "")
        width = max([table.get("num_cols") or 0,
                     *(col + 1 for placed in by_row.values() for col in placed)])
        for row in sorted(by_row):
            ordered = [by_row[row].get(col, "") for col in range(width)]
            if any(ordered):
                row_number += 1
                rows.append({"id": f"r{row_number}", "cells": ordered})
    return rows


def _table_read_record(picture: Picture, reading: Mapping[str, Any], namespace: str,
                       ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """A machine-read table picture: compact sorted `(row, col)` grids with converter metadata."""
    identity, version = _identity(picture, namespace)
    cite = f"{identity}@{version}"
    tables = list(reading.get("tables") or [])
    elements: list[dict[str, Any]] = []
    for number, table in enumerate(tables, 1):
        _unique(elements, {
            "id": f"{cite}#t{number}", "kind": "table", "role": "table", "state": RECORDED,
            "reason": None, "actor": None, "text": None, "path": picture.paths[0], "record": cite})
    for number, masked in enumerate(reading.get("masked") or [], 1):
        _unique(elements, {
            "id": f"{picture.id}#mask-{number}", "kind": MASKED, "state": LEFT_OUT,
            "reason": f"a secret value is masked: {masked['detector']}", "actor": CODE,
            **masked, "path": picture.paths[0], "record": cite})
    ledger.extend(elements)
    labels = [{"id": f"l{n}", "text": str(text), "role": "text"}
              for n, text in enumerate(reading.get("lines") or [], 1) if str(text).strip()]
    record: dict[str, Any] = {
        "type": "diagram-record", "id": identity, "version": version, "cite": cite,
        "kind": "table", "derivation": "ocr", "source": _source(picture),
        "nodes": [], "edges": [], "labels": labels,
        "tables": tables, "rows": _table_rows_from_grids(tables),
        "mermaid": "",
    }
    if reading.get("converter"):
        record["converter"] = dict(reading["converter"])
    return record


def _screenshot_read_record(picture: Picture, reading: Mapping[str, Any], namespace: str,
                            ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """A machine-read screenshot picture: cleaned labels, optional embedded table grids, and
    converter metadata, settled locally without transcription self-checks."""
    identity, version = _identity(picture, namespace)
    cite = f"{identity}@{version}"
    elements: list[dict[str, Any]] = []
    labels: list[dict[str, Any]] = []
    for number, item in enumerate(reading.get("labels") or [], 1):
        key = str(item.get("id") or f"l{number}")
        text = str(item.get("text") or "")
        if not text:
            continue
        label_entry: dict[str, Any] = {
            "id": key, "text": text, "role": str(item.get("role", "text")),
        }
        if item.get("x") is not None and item.get("y") is not None:
            label_entry["x"] = item["x"]
            label_entry["y"] = item["y"]
        labels.append(label_entry)
        _unique(elements, {
            "id": f"{cite}#{key}", "kind": "text", "role": "label", "state": RECORDED,
            "reason": None, "actor": None, "text": text, "path": picture.paths[0],
            "record": cite})
    tables = list(reading.get("tables") or [])
    for number, _table in enumerate(tables, 1):
        _unique(elements, {
            "id": f"{cite}#t{number}", "kind": "table", "role": "table", "state": RECORDED,
            "reason": None, "actor": None, "text": None, "path": picture.paths[0],
            "record": cite})
    for number, masked in enumerate(reading.get("masked") or [], 1):
        _unique(elements, {
            "id": f"{picture.id}#mask-{number}", "kind": MASKED, "state": LEFT_OUT,
            "reason": f"a secret value is masked: {masked['detector']}", "actor": CODE,
            **masked, "path": picture.paths[0], "record": cite})
    ledger.extend(elements)
    record: dict[str, Any] = {
        "type": "diagram-record", "id": identity, "version": version, "cite": cite,
        "kind": "screenshot", "derivation": "ocr", "source": _source(picture),
        "nodes": [], "edges": [], "labels": labels,
        "tables": tables, "rows": _table_rows_from_grids(tables),
        "mermaid": "",
    }
    if reading.get("converter"):
        record["converter"] = dict(reading["converter"])
    return record


def resolve(job: Job, state: DiagramState, namespace: str) -> Resolved:
    sources = state.sources()
    decisions = {d.ref: d for d in job.decisions if d.ref}
    transcriptions = {t["sha256"]: t for t in state.transcriptions()}
    reused = state.reused()
    readings = state.readings()
    records: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []
    questions: list[Question] = []
    drawings: list[dict[str, Any]] = []
    for source in sources.values():
        for gap in source["gaps"]:
            _unique(ledger, {"id": gap["id"], "kind": "file", "state": GAP,
                             "reason": gap["reason"], "actor": None, "path": gap["path"],
                             "record": None})
        for entry in source.get("left_out", []):
            _unique(ledger, {**entry, "state": LEFT_OUT, "actor": CODE, "record": None})
        for drawing in source["drawings"]:
            record = _drawing(drawing, decisions, questions, ledger)
            drawings.append({"path": drawing["paths"][0], "record": record})
            if record:
                records.append(record)
    pictures = _gathered(sources)
    for picture in pictures.values():
        _verdict(picture, decisions, transcriptions, reused, readings)
        if picture.state == LABELS:
            if picture.page:
                records.append(_label_record(picture, namespace, ledger))
            else:
                assert picture.reading is not None
                records.append(_raster_label_record(picture, picture.reading, namespace, ledger))
            picture.record = records[-1]["cite"]
        elif picture.state == TABLE_READ:
            assert picture.reading is not None
            records.append(_table_read_record(picture, picture.reading, namespace, ledger))
            picture.record = records[-1]["cite"]
        elif picture.state == SCREENSHOT_READ:
            assert picture.reading is not None
            records.append(_screenshot_read_record(picture, picture.reading, namespace, ledger))
            picture.record = records[-1]["cite"]
        elif picture.transcription is not None:
            record = _transcribed_record(picture, namespace, decisions, questions,
                                         state.ocr(picture.sha256) or [])
            if picture.state == TRANSCRIPT:
                records.append(record)
                picture.record = record["cite"]
            for number, masked in enumerate(picture.transcription["masked"], 1):
                _unique(ledger, {
                    "id": f"{picture.id}#mask-{number}", "kind": MASKED, "state": LEFT_OUT,
                    "reason": f"a secret value is masked: {masked['detector']}", "actor": CODE,
                    **masked, "path": picture.paths[0], "record": picture.record})
        state_of = {DECORATION: LEFT_OUT, TRANSCRIPT: RECORDED, LABELS: RECORDED,
                    TABLE_READ: RECORDED, SCREENSHOT_READ: RECORDED, PREVIEW: RECORDED}.get(
                        picture.state, GAP)
        reason = {LEFT_OUT: f"decoration: {picture.reason}", GAP: picture.reason}.get(state_of)
        rule = ((picture.check.rule if picture.check and picture.check.rule else None)
                or (picture.decision.rule if picture.decision and picture.decision.rule else None))
        reused_info = (
            dict(picture.decision.reused)
            if picture.decision and picture.decision.reused
            else None
        )
        _unique(ledger, {
            "id": picture.id, "kind": "picture", "state": state_of, "reason": reason,
            "actor": picture.actor if state_of == LEFT_OUT else None,
            **({"rule": rule} if rule else {}),
            **({"reused": reused_info} if reused_info else {}),
            "sha256": picture.sha256, "path": picture.paths[0], "places": len(picture.places),
            "record": picture.record})
    return Resolved(pictures, records, ledger, questions, drawings)


def picture_counts(resolved: Resolved) -> dict[str, object]:
    pictures = resolved.pictures.values()
    outcomes = Counter(p.state for p in pictures)
    return {
        "unique": len(resolved.pictures),
        "places": sum(len(p.places) for p in pictures),
        "outcomes": dict(sorted(outcomes.items())),
        "waiting": {"decide": outcomes[WAIT_DECIDE], "transcription": outcomes[WAIT_TRANSCRIPTION],
                    "second_look": outcomes[WAIT_SECOND_LOOK], "person": outcomes[WAIT_PERSON]},
    }


def edge_counts(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    found = [e["derivation"] for r in records for e in r["edges"]]
    return {derivation: found.count(derivation) for derivation in DERIVATIONS}
