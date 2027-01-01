"""`hive corpus skills`: the four assistant skills, written for one corpus from its settings.

One template for each skill holds what every corpus shares; `corpus-skills.yaml` says which parts a
corpus uses, its own names, and the sections only it has.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Literal, get_args

import yaml
from pydantic import Field

from hive.core.corpus import within
from hive.corpus.manifest import (
    ROOT_HELP,
    Strict,
    corpus_root,
    read_file,
    read_mapping,
    refuse,
    validate,
)

SETTINGS_NAME = "corpus-skills.yaml"
Name = Literal["hive", "diagnose-an-issue", "learn-a-topic", "plan-an-implementation"]
NAMES: tuple[Name, ...] = get_args(Name)
# The limit of the Agent Skills format.
DESCRIPTION_LIMIT = 1024
TEMPLATES = Path(__file__).parent / "skill_templates"

BLOCK = re.compile(r"\{\{([#^])([a-z_]+)\}\}(.*?)\{\{/\2\}\}", re.DOTALL)
NUMBERED = re.compile(r"\d+\. ")


class SkillSettings(Strict):
    description: str = ""
    # Markdown files beside the settings file, added as this corpus's own sections.
    extra: list[str] = Field(default_factory=list)


class Examples(Strict):
    topic: str = '"how returns work" or "the intake architecture"'
    focus: str = '"just the intake flow"'
    learn: str = '"I want to learn intake"'
    source: str = "some-doc.md"
    symptom: str = '"the intake run stopped halfway - what would you check first?"'
    routine: str = "a scheduled run, a batch trigger"


class Settings(Strict):
    # The name the assistant knows the connector by.
    connector: str = "Hive"
    product: str
    product_short: str = ""
    # What the base skill is used for; by default the product.
    subject: str = ""
    # The sentence that names the configuration regimes that must never be blended. Empty for a
    # corpus whose cards carry no `regime`.
    regimes: str = ""
    issue_journal: bool = True
    records: bool = True
    schema_cards: bool = True
    # Diagrams and pictures that get_asset loads, which a server has only with ASSETS_DIR.
    assets: bool = False
    # notes: tracked courses, and short notes on diagnoses and plans. courses: tracked courses
    # when the tools are served. none: a read-only connector with no ledger.
    tracking: Literal["notes", "courses", "none"] = "notes"
    examples: Examples = Field(default_factory=Examples)
    skills: dict[Name, SkillSettings] = Field(default_factory=dict)


def load_settings(path: Path, flag: str = "") -> Settings:
    return validate(Settings, read_mapping(read_file(path, flag), path), path)


def _fill(template: str, flags: dict[str, bool], values: dict[str, str]) -> str:
    text = template

    def block(match: re.Match[str]) -> str:
        return match[3] if flags[match[2]] == (match[1] == "#") else ""

    while BLOCK.search(text):
        text = BLOCK.sub(block, text)
    return re.sub(r"\{\{([a-z_]+)\}\}", lambda match: values[match[1]], text)


def _renumber(body: str) -> str:
    """Number each list again: a step that a setting left out leaves a gap."""
    lines, number = [], 0
    for line in body.split("\n"):
        if line.startswith("#"):
            number = 0
        elif NUMBERED.match(line):
            number += 1
            line = NUMBERED.sub(f"{number}. ", line, count=1)
        lines.append(line)
    return "\n".join(lines)


def _extra(folder: Path, names: list[str], source: Path) -> str:
    parts = []
    for name in names:
        path = folder / name
        if not name.strip() or not path.is_file() or not within(path, folder.resolve()):
            refuse(source, f"extra: {name!r} is not a file beside the settings")
        parts.append(read_file(path).strip("\n"))
    return "".join(f"\n{part}\n" for part in parts)


def render(name: Name, settings: Settings, source: Path) -> str:
    """The SKILL.md of one skill. `source` is the settings file, beside which extras are found."""
    own = settings.skills.get(name, SkillSettings())
    flags = {"issue_journal": settings.issue_journal, "records": settings.records,
             "schema_cards": settings.schema_cards, "tracked": settings.tracking != "none",
             "assets": settings.assets, "regime": bool(settings.regimes.strip()),
             "tracking_notes": settings.tracking == "notes",
             "tracking_none": settings.tracking == "none"}
    examples = settings.examples
    values = {"connector": settings.connector, "product": settings.product,
              "product_short": settings.product_short or settings.product,
              "subject": settings.subject or settings.product, "regimes": settings.regimes,
              "topic_example": examples.topic, "focus_example": examples.focus,
              "learn_example": examples.learn, "source_example": examples.source,
              "symptom_example": examples.symptom, "routine_example": examples.routine,
              "extra": _extra(source.parent, own.extra, source)}
    _, front, body = (TEMPLATES / f"{name}.md").read_text(encoding="utf-8").split("---\n", 2)
    description = own.description or _fill(
        front.partition("description: ")[2].strip(), flags, values)
    if not description.strip() or len(description) > DESCRIPTION_LIMIT:
        refuse(source, f"skills.{name}: the description must hold 1 to {DESCRIPTION_LIMIT} "
                       f"characters, not {len(description)}")
    header = yaml.safe_dump({"name": name, "description": description}, allow_unicode=True,
                            sort_keys=False, width=10**9)
    text = _renumber(_fill(body, flags, values))
    return f"---\n{header}---\n" + text.rstrip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus skills",
        description="Write the assistant skills of a corpus, one folder each, into a folder that "
                    "SKILLS_DIR can name.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--root", help=f"{ROOT_HELP}, which holds {SETTINGS_NAME}")
    where.add_argument("--settings", metavar="FILE", help="a settings file alone")
    parser.add_argument("--out", required=True, metavar="DIR", help="where the skills are written")
    args = parser.parse_args(argv)
    if args.settings is not None and not args.settings.strip():
        parser.error("--settings is empty")
    source = (Path(args.settings) if args.settings is not None
              else corpus_root(args.root) / SETTINGS_NAME)
    if not args.out.strip():
        parser.error("--out is empty")
    settings = load_settings(source, "" if args.settings is None else "--settings")
    # Every skill is rendered before one is written, so a refusal leaves the folder as it was.
    skills = {name: render(name, settings, source) for name in NAMES}
    out = Path(args.out)
    try:
        for name in NAMES:
            (out / name).mkdir(parents=True, exist_ok=True)
        for name, text in skills.items():
            (out / name / "SKILL.md").write_text(text, encoding="utf-8")
    except OSError as error:
        refuse(f"--out {args.out}", f"the skills cannot be written: {error}")
    print(f"wrote {len(skills)} skills to {args.out}")
    return 0
