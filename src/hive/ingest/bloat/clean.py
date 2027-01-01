"""Apply the standing removals to the records of a job, and check what they leave.

A record keeps its text as its handler read it in `blocks.jsonl`. A pass first undoes every
change that an earlier pass made to the element ledger, and then applies the removals that stand
now: those of the code rules, those that the ladder decided, and the corrections that restore an
element. So a second pass changes nothing, and every removal can be undone.

A removal is a `left out` entry of the element, with its rule, its reason, its actor and, where
Jev decided, the probability. The entry keeps what it was under `was`. Before anything is
written, a check refuses each removal that would take a table row of a recorded table, or the
last copy in the text of a name with an underscore. Such an element stays recorded, and its
entry says so under `check`.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import yaml

from hive.gen.records import extract_record_anchors
from hive.ingest import ledger
from hive.ingest import records as records_store
from hive.ingest.bloat import rules
from hive.ingest.document import render
from hive.ingest.document.record import CONTENTS
from hive.ingest.jobs import Job
from hive.ingest.ladder import BLOAT, CODE, DECIDED, JEV, PERSON, REMOVE, RESTORE, Decision
from hive.ingest.ledger import FURNITURE, GAP, LEFT_OUT, RECORDED, Entry
from hive.ingest.records import Records

# The keys of an entry that a pass sets, and gives back when it undoes itself.
_OWN = ("state", "reason", "actor", "text", "rule", "probability", "decision", "same_as",
        "restored", "check", "reused")
# A cut line of a passage is an element of its own, which only a pass makes.
_LINE = "line"
_FRONT_END = "\n---\n\n"
_ROWS = frozenset({"table", "column row", "table row"})
_FIGURE_MARK = re.compile(r"\[\[figure [^\]]+\]\]\n?")


@dataclass(frozen=True)
class Removal:
    rule: str
    actor: str
    reason: str
    probability: float | None = None
    decision: str | None = None
    # The element that holds the content that this one repeats.
    same_as: str | None = None
    reused: dict[str, object] | None = None


@dataclass
class Loaded:
    """A record as its files hold it, with the changes of earlier passes undone."""

    version: Path
    header: dict
    elements: list[Entry]
    blocks: list[dict]
    rows: list[dict]
    by_id: dict[str, Entry] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_id = {str(e["id"]): e for e in self.elements}

    @property
    def cite(self) -> str:
        return str(self.header["cite"])

    @property
    def file(self) -> str:
        return str(self.header["source"]["files"][0])


def undone(elements: Iterable[Entry]) -> list[Entry]:
    """The elements as their handler read them."""
    out: list[Entry] = []
    for entry in elements:
        if "cut_of" in entry:
            continue
        if "was" in entry:
            was = cast(Entry, entry.pop("was"))
            for key in _OWN:
                entry.pop(key, None)
            entry.update(was)
        out.append(entry)
    return out


def _set(entry: Entry, **changes: object) -> None:
    entry["was"] = {k: entry[k] for k in _OWN if k in entry}
    for key, value in changes.items():
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value


def load(records: Records) -> list[Loaded]:
    """Every record that a pass can rewrite. A record made before the pass existed holds no
    blocks, and stays as it is."""
    return [Loaded(version, records.header(version), undone(records.elements(version)),
                   records_store.read_lines(version / records_store.BLOCKS),
                   records_store.read_lines(version / records_store.ROWS))
            for version in records.all() if (version / records_store.BLOCKS).is_file()]


# -- what stands ----------------------------------------------------------------------------------

def jev_probability(decision: Decision) -> float | None:
    """The probability that Jev gave to the choice of a decision that it made."""
    if decision.actor != JEV:
        return None
    step = next((s for s in reversed(decision.steps) if s["actor"] == JEV), None)
    if step is None:
        return None
    probs = step.get("probabilities")
    if isinstance(probs, dict) and decision.choice in probs:
        return round(float(probs[decision.choice]), 4)
    conf = step.get("confidence")
    return round(float(conf), 4) if isinstance(conf, int | float) else None


def _judged(decisions: Sequence[Decision]) -> dict[str, Removal]:
    """{element: removal} of the grey-zone decisions that stand at `remove`."""
    found: dict[str, Removal] = {}
    for decision in decisions:
        if decision.kind != BLOAT or decision.status != DECIDED or decision.choice != REMOVE:
            continue
        for element in decision.elements:
            rule = decision.rules[element]
            why = (f"Jev says that it carries no product or design content ({rule})"
                   if decision.actor == JEV
                   else f"{decision.actor} left it out ({rule}): {decision.why}")
            found[element] = Removal(
                rule, str(decision.actor), why, jev_probability(decision), decision.id,
                reused=dict(decision.reused) if decision.reused else None,
            )
    return found


def _restores(decisions: Sequence[Decision]) -> dict[str, dict]:
    """{element: what its entry says of the correction that restores it}."""
    return {element: {"by": PERSON, "correction": decision.steps[-1]["correction"],
                      "decision": decision.id}
            for decision in decisions if decision.kind == RESTORE
            for element in decision.elements}


def _logos(loaded: Sequence[Loaded]) -> dict[str, str]:
    """{hash: element} of the pictures on the furniture layer of any record: header logos."""
    found: dict[str, str] = {}
    for record in loaded:
        for entry in record.elements:
            if entry.get("rule") == FURNITURE and entry.get("sha256"):
                found.setdefault(str(entry["sha256"]), str(entry["id"]))
    return found


# -- the code rules -------------------------------------------------------------------------------

def _passage_rules(record: Loaded) -> tuple[dict[str, Removal], dict[str, dict[int, str]]]:
    """({element: removal}, {element: {line number: rule}}) of the rules that read text."""
    whole: dict[str, Removal] = {}
    cut: dict[str, dict[int, str]] = {}
    fmt = str(record.header["source"]["format"])
    for block in record.blocks:
        entry = record.by_id[block["element"]]
        plain = str(block["plain"])
        if (entry["state"] != RECORDED or not rules.is_passage(entry) or rules.changed(plain)):
            continue
        element = str(entry["id"])
        if block.get("role") == CONTENTS:
            whole[element] = Removal(rules.CONTENTS_ENTRY, CODE,
                                     rules.REASONS[rules.CONTENTS_ENTRY])
            continue
        lines = plain.split("\n")
        hits = {n: rule for n, line in enumerate(lines) if (rule := rules.line_rule(line, fmt))}
        if not hits:
            continue
        if all(n in hits for n, line in enumerate(lines) if line.strip()):
            rule = next(iter(hits.values()))
            whole[element] = Removal(rule, CODE, rules.REASONS[rule])
        elif entry["kind"] in rules.SPLITTABLE:
            cut[element] = hits
    return whole, cut


def _repeats(record: Loaded, logos: Mapping[str, str]) -> dict[str, Removal]:
    """A picture of the body that is a header logo, or that an earlier figure already shows. A
    figure that the diagram run left out as decoration is still the earlier figure of its
    copies."""
    shown = {f"{record.cite}#{figure['id']}" for figure in record.header["figures"]}
    own = _logos([record])
    first: dict[str, str] = {}
    found: dict[str, Removal] = {}
    for entry in record.elements:
        digest = str(entry.get("sha256") or "")
        element = str(entry["id"])
        if element not in shown or not digest:
            continue
        logo = own.get(digest) or logos.get(digest)
        same = logo or first.get(digest)
        if same:
            what = "a page header or footer picture" if logo else "an earlier figure"
            found[element] = Removal(rules.REPEATED_PICTURE, CODE,
                                     f"the same picture as {what} (SHA-256)", same_as=same)
        else:
            first[digest] = element
    return found


# -- the record text ------------------------------------------------------------------------------

def _restored_block(entry: Entry) -> str:
    """How the record shows an element that it never held, and that a person restored."""
    if entry.get("text"):
        return render.note(f"restored {entry['kind']}", str(entry["text"]))
    anchor = str(entry["id"]).partition("#")[2]
    return f"[[{entry['kind']} {anchor}]] restored from the left-out list"


def _kept(plain: str, cut: Mapping[int, str]) -> str:
    return "\n".join(line for n, line in enumerate(plain.split("\n")) if n not in cut)


def _markdown(record: Loaded, out: Mapping[str, Removal], cut: Mapping[str, Mapping[int, str]],
              added: Sequence[str]) -> str:
    blocks: list[tuple[str, bool]] = []
    for block in record.blocks:
        element, text = block["element"], str(block["text"])
        entry = record.by_id[element]
        if element in out:
            # What a picture that repeats says in words stays: its caption and its texts.
            rest = _FIGURE_MARK.sub("", text) if entry["kind"] == "figure" else ""
            if not rest:
                continue
            text = rest
        elif element in cut:
            text = render.paragraph(str(entry["kind"]), _kept(str(block["plain"]), cut[element]))
        elif entry.get("diagram"):
            text = render.marked(text, str(element).partition("#")[2], entry["diagram"])
        blocks.append((text, bool(block["listed"])))
    blocks += [(text, False) for text in added]
    return render.document(blocks)


def _lost(removed: str, names: AbstractSet[str]) -> list[str]:
    """The names with an underscore that `removed` holds and that are not among `names`."""
    return sorted(rules.identifiers(removed) - names)


def _check(record: Loaded, out: dict[str, Removal], cut: dict[str, dict[int, str]],
           added: Sequence[str]) -> dict[str, tuple[Removal, str]]:
    """Take back each removal that must not happen. Returns {element: (removal, why)}."""
    plain = {b["element"]: str(b["plain"]) for b in record.blocks}
    taken_back: dict[str, tuple[Removal, str]] = {}
    while True:
        left = rules.accepted(_markdown(record, out, cut, added))
        names = rules.identifiers(left)
        bad: dict[str, str] = {}
        for element in out:
            if record.by_id[element]["kind"] in _ROWS:
                bad[element] = "it is a table or a row of a recorded table"
            elif lost := _lost(plain.get(element, ""), names):
                bad[element] = f"the text would lose {', '.join(lost[:5])}"
        for element, lines in cut.items():
            held = plain[element].split("\n")
            if lost := _lost("\n".join(held[n] for n in lines), names):
                bad[element] = f"the text would lose {', '.join(lost[:5])}"
        if not bad:
            break
        for element, why in bad.items():
            removal = out.pop(element, None)
            if removal is None:
                rule = next(iter(cut.pop(element).values()))
                removal = Removal(rule, CODE, rules.REASONS[rule])
            taken_back[element] = (removal, why)
    # The proof of the result itself, however the removals were made.
    for row in record.rows:
        anchor = str(row["id"]).partition("#")[2]
        missing = _lost("\n".join(map(str, row["cells"])), names)
        if f"| {anchor} |" not in left or missing:
            raise ledger.LedgerGateError(
                f"the bloat pass would take the table row {row['id']} out of the record")
    return taken_back


# -- one record -----------------------------------------------------------------------------------

def _apply(record: Loaded, logos: Mapping[str, str], judged: Mapping[str, Removal],
           restores: Mapping[str, dict]) -> tuple[str, dict[str, dict[int, str]]]:
    """Set the standing removals on the elements of one record. Returns its text and the
    lines that were cut from its passages."""
    out, cut = _passage_rules(record)
    out.update(_repeats(record, logos))
    for element, removal in judged.items():
        entry = record.by_id.get(element)
        if entry is not None and entry["state"] != LEFT_OUT and element not in out:
            out[element] = removal
    overruled: dict[str, str] = {}
    for element in restores:
        if element in out:
            overruled[element] = out.pop(element).rule
            cut.pop(element, None)
        whole, _, line = element.partition("~l")
        if line:
            # A line stands only in its passage, so no judge takes the passage.
            out.pop(whole, None)
            if rule := cut.get(whole, {}).pop(int(line) - 1, None):
                overruled[element] = rule
    cut = {element: lines for element, lines in cut.items() if lines}
    # What a person restored and no rule removed: it was left out before this pass.
    brought = [record.by_id[e] for e in restores
               if e in record.by_id and e not in overruled
               and record.by_id[e]["state"] == LEFT_OUT]
    marked = {b["element"] for b in record.blocks if str(b["text"]).startswith("[[figure ")}
    added = [_restored_block(entry) for entry in brought if entry["id"] not in marked]
    taken_back = _check(record, out, cut, added)
    # A passage that goes whole takes its lines with it: no line of it is listed twice.
    cut = {element: lines for element, lines in cut.items() if element not in out}
    plain = {b["element"]: str(b["plain"]) for b in record.blocks}
    markdown = _markdown(record, out, cut, added)

    for element, removal in out.items():
        entry = record.by_id[element]
        _set(entry, state=LEFT_OUT, rule=removal.rule, reason=removal.reason,
             actor=removal.actor, probability=removal.probability, decision=removal.decision,
             same_as=removal.same_as, reused=removal.reused,
             text=None if entry["kind"] == "figure" else plain.get(element, ""))
    for element, (removal, why) in taken_back.items():
        _set(record.by_id[element],
             check={"rule": removal.rule, "actor": removal.actor, "why": why})
    for element, rule in overruled.items():
        if "~l" not in element:
            _set(record.by_id[element], actor=PERSON,
                 restored={**restores[element], "rule": rule})
    for entry in brought:
        picture = not entry.get("text")
        _set(entry, state=GAP if picture else RECORDED, actor=PERSON,
             reason="restored by a person: its content is not read" if picture else None,
             rule=None, restored={**restores[str(entry["id"])], "rule": entry.get("rule")})
    _add_lines(record, cut, {e: r for e, r in overruled.items() if "~l" in e}, restores)
    return markdown, cut


def _add_lines(record: Loaded, cut: Mapping[str, Mapping[int, str]],
               overruled: Mapping[str, str], restores: Mapping[str, dict]) -> None:
    """An element for each line that was cut from a passage, or restored to it."""
    plain = {b["element"]: str(b["plain"]) for b in record.blocks}
    lines = {(element, n): (rule, False) for element, found in cut.items()
             for n, rule in found.items()}
    for element, rule in overruled.items():
        whole, _, line = element.partition("~l")
        lines[whole, int(line) - 1] = (rule, True)
    for (element, number), (rule, back) in sorted(lines.items(), reverse=True):
        holder = record.by_id[element]
        entry: Entry = {"id": f"{element}~l{number + 1}", "kind": _LINE, "cut_of": element,
                        "text": plain[element].split("\n")[number]}
        if "section" in holder:
            entry["section"] = holder["section"]
        if back:
            entry.update(state=RECORDED, actor=PERSON,
                         restored={**restores[str(entry["id"])], "rule": rule})
        else:
            entry.update(state=LEFT_OUT, rule=rule, actor=CODE, reason=rules.REASONS[rule])
        record.elements.insert(record.elements.index(holder) + 1, entry)


def _write(records: Records, record: Loaded, markdown: str) -> None:
    """Write the record, if the pass changed it."""
    ledger.verify_elements(record.elements)
    held = (record.version / records_store.TEXT).read_text(encoding="utf-8")
    text = held.partition(_FRONT_END)[0] + _FRONT_END + markdown
    elements = "".join(records_store.lines(record.elements))
    header = record.header
    size, anchors = len(markdown.encode("utf-8")), extract_record_anchors(
        markdown, record.rows, max_anchors=8)
    if (text == held
            and elements == (record.version / records_store.LEDGER).read_text(encoding="utf-8")
            and header.get("text_bytes") == size and header.get("anchors") == anchors):
        return
    states = Counter(str(e["state"]) for e in record.elements)
    header["elements"] = {state: states[state] for state in ledger.ELEMENT_STATES}
    header["text_bytes"] = size
    header["anchors"] = anchors
    by_id = {str(e["id"]): e for e in record.elements}
    for figure in header["figures"]:
        entry = by_id[f"{record.cite}#{figure['id']}"]
        figure.update(state=entry["state"], reason=entry.get("reason"))
        for key in ("actor", "same_as"):
            figure.pop(key, None)
            if key in entry:
                figure[key] = entry[key]
    records.update(record.version, {
        records_store.LEDGER: elements,
        records_store.TEXT: text,
        records_store.RECORD: yaml.safe_dump(header, sort_keys=False, allow_unicode=True,
                                             width=100),
    })


def clean(job: Job) -> None:
    """Bring every record of a job in line with the removals that stand. The caller holds the
    lock of the job."""
    records = Records(job.ledger_path.parent)
    loaded = load(records)
    logos = _logos(loaded)
    judged, restores = _judged(job.decisions), _restores(job.decisions)
    for record in loaded:
        markdown, _ = _apply(record, logos, judged, restores)
        _write(records, record, markdown)


def unjudged(records: Records, decisions: Sequence[Decision]) -> list[Loaded]:
    """Every record as the code rules and the corrections leave it, before any judge: the
    grey zone is nominated from this. Nothing is written."""
    loaded = load(records)
    logos = _logos(loaded)
    restores = _restores(decisions)
    for record in loaded:
        _, cut = _apply(record, logos, {}, restores)
        for block in record.blocks:
            if block["element"] in cut:
                block["plain"] = _kept(str(block["plain"]), cut[block["element"]])
    return loaded


def counts(elements: Iterable[Mapping[str, object]]) -> dict[str, object]:
    """The removals by rule and by actor, what a person restored and what the check kept."""
    held = list(elements)
    removed = [e for e in held if e["state"] == LEFT_OUT and "rule" in e]
    return {
        "removed": len(removed),
        "rules": dict(sorted(Counter(str(e["rule"]) for e in removed).items())),
        "actors": dict(sorted(Counter(str(e["actor"]) for e in removed).items())),
        "restored": sum("restored" in e for e in held),
        "kept_by_check": sum("check" in e for e in held),
    }
