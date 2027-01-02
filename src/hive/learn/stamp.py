"""`hive learn stamp`: record in course.yaml what each quoted card says now."""
from __future__ import annotations

import argparse
import sys

from .corpus import open_folder
from .course import COURSE_FILE, COURSES, check, parse, stamp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive learn stamp",
        description=f"Write the fingerprints of the quoted cards into a course's {COURSE_FILE}. "
                    "Stamp only what you have read against the cards as they are now: a stamp "
                    "ends the pause a changed card set. Comments in the file are not kept.")
    parser.add_argument("corpus_dir", help="the corpus folder, which holds concepts/ and courses/")
    parser.add_argument("course", help="the course, as <product>/<course-slug>")
    args = parser.parse_args(argv)
    folder = open_folder(args.corpus_dir)
    files = folder.courses.get(args.course)
    if files is None:
        raise SystemExit(f"There is no course {COURSES}/{args.course}/ in {folder.root}.")
    name = f"{COURSES}/{args.course}"
    course, errors = parse(files)
    if course is not None:
        report = check(course, folder.cards, stamped=False)
        errors = report.errors
    for error in errors:
        print(f"FAIL: {name}: {error}", file=sys.stderr)
    if course is None or errors:
        return 1
    (folder.root / name / COURSE_FILE).write_text(stamp(files[COURSE_FILE], report.fingerprints),
                                                  encoding="utf-8")
    print(f"{name}: stamped {len(report.fingerprints)} source cards")
    return 0
