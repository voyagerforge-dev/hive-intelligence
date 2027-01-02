"""A synthetic widget corpus with one course, for the course checks."""
from __future__ import annotations

from pathlib import Path

import yaml

from hive.learn.course import MAX_FILE_CHARS
from tests.corpus.builders import write

INTAKE = ("The intake tray holds 40 widgets. Empty the tray before its lamp turns red.\n\n"
          "Press **Reset** after you empty the tray.\n")
CAPACITY = "Since firmware 3.2 the intake tray holds 60 widgets.\n"
DRYING = "Dry widgets for 20 minutes at 45 degrees before you pack them.\n"
COURSE = "courses/widgets/line-basics"


def card(card_id: str, body: str, **header: object) -> str:
    parts = card_id.split("/")
    fields = {"type": "correction" if "corrections" in parts else "concept", "title": parts[-1],
              "description": "A widget fact", "status": "approved", **header}
    front = yaml.safe_dump({key: value for key, value in fields.items() if value is not None})
    return f"---\n{front}---\n{body}"


def put(root: Path, card_id: str, body: str, **header: object) -> None:
    folder = "" if card_id.startswith("clients/") else "concepts/"
    write(root, f"{folder}{card_id}.md", card(card_id, body, **header))


def cards(root: Path) -> None:
    put(root, "widgets/intake", INTAKE, tags=["intake"])
    put(root, "widgets/corrections/capacity", CAPACITY, corrects="widgets/intake")
    put(root, "widgets/drying", DRYING)
    put(root, "widgets/draft-rule", "Widgets may be stacked.\n", status="draft")
    put(root, "widgets/old-rule", "Widgets are counted by hand.\n", status="retired",
        until="2026-05-01")
    put(root, "widgets/odd-rule", "Labels face outward.\n", status=["approved"])
    put(root, "widgets/night-shift", "The night shift starts at ten.\n", type="memory")
    put(root, "widgets/jam", "A jam stopped line two.\n", type="issue")
    put(root, "widgets/orders", "The orders table.\n", type="dbobject", status=None)
    put(root, "widgets/db/tables/orders", "The orders table.\n", type="dbobject", status=None)
    put(root, "clients/acme/memory/bin-colour", "Acme uses blue bins.\n", type="memory",
        client="acme")


def course_files() -> dict[str, dict]:
    """The files of the course by path below its folder; fingerprints not yet stamped."""
    intake = {"card_id": "widgets/intake", "quote": "Empty the tray before its lamp turns red."}
    return {
        "course.yaml": {
            "schema": 1, "title": "Run the widget line", "scope": "Loading and drying widgets.",
            "modules": [{"id": "line", "title": "The line", "summary": "From tray to dryer.",
                         "lessons": ["intake", "drying"]}],
            "tour": [
                {"order": 1, "title": "Load the tray", "description": "Everything starts at intake.",
                 "lessons": ["intake"], "takeaway": "Empty before red.", "check": "tray-count"},
                {"order": 2, "title": "Dry", "description": "Then the dryer.",
                 "connects": "Widgets leave the tray for the dryer.", "lessons": ["drying"]},
            ],
        },
        "lessons/intake.yaml": {
            "title": "The intake tray", "minutes": 3,
            "overview": "Widgets wait in the intake tray.",
            "learn": [{"title": "Capacity", "body": "The tray holds 60 widgets."}],
            "deep": ["Reset the tray counter after you empty it."],
            "takeaway": "Empty before red.",
            "sources": [intake, {"card_id": "widgets/intake",
                                 "quote": "the intake tray holds 60 widgets."}],
        },
        "lessons/drying.yaml": {
            "title": "Drying", "overview": "Widgets are dried before packing.",
            "learn": [{"title": "Time", "body": "Twenty minutes."}],
            "deep": ["Heat matters as much as time."],
            "sources": [{"card_id": "widgets/drying", "quote": "Dry widgets for 20 minutes"}],
        },
        "practice/intake.yaml": {"questions": [
            {"id": "tray-count", "kind": "exact", "prompt": "How many widgets fit?", "answer": "60",
             "hints": ["Firmware changed it."],
             "sources": [{"card_id": "widgets/intake", "quote": "holds 60 widgets"}]},
            {"id": "tray-lamp", "kind": "choice", "prompt": "When do you empty the tray?",
             "answer": "Before the lamp turns red", "wrong": ["After it turns red", "At night"],
             "hints": ["Watch the lamp."], "sources": [intake]},
        ]},
        "practice/drying.yaml": {"questions": [
            {"id": "why-dry", "kind": "explain", "prompt": "Why dry widgets?",
             "answer": "So that they can be packed.", "hints": ["Think of the next step."],
             "sources": [{"card_id": "widgets/drying", "quote": "before you pack them."}]},
        ]},
    }


def nearly_full(files: dict) -> None:
    """Leave course.yaml inside its size limit by less than the fingerprints add to it."""
    manifest = files["course.yaml"]
    manifest["scope"] += "x" * (MAX_FILE_CHARS - len(yaml.safe_dump(manifest, sort_keys=False)) - 50)


def put_course(root: Path, files: dict, folder: str = COURSE) -> None:
    for name, data in files.items():
        write(root, f"{folder}/{name}", yaml.safe_dump(data, sort_keys=False))
