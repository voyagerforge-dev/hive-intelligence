"""`hive learn check`: every course of a corpus against the cards it quotes, with no model."""
from __future__ import annotations

import argparse
import sys

from .corpus import open_folder
from .course import COURSES, Report, check, parse


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _stale(name: str, report: Report) -> list[str]:
    changed = ", ".join(f"{card_id} ({why})" for card_id, why in sorted(report.stale.items()))
    return [f"{name}: cards changed since the course was stamped: {changed}",
            f"{name}: paused questions: {', '.join(report.paused) or 'none'}",
            f"{name}: updating lessons: {', '.join(report.updating) or 'none'}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive learn check",
        description=f"Check the courses of a corpus, in {COURSES}/<product>/<course-slug>/, "
                    "against the reviewed shared cards they quote.")
    parser.add_argument("corpus_dir", help="the corpus folder, which holds concepts/ and courses/")
    parser.add_argument("--allow-stale", action="store_true",
                        help="report what a changed or retired card pauses, and do not fail on it; "
                             "for the corpus's own checks, where a card fix must not wait for "
                             "its courses")
    args = parser.parse_args(argv)
    folder = open_folder(args.corpus_dir)
    errors = list(folder.errors)
    stale = 0
    for course_id, files in sorted(folder.courses.items()):
        name = f"{COURSES}/{course_id}"
        course, problems = parse(files)
        if course is None:
            errors += [f"{name}/{problem}" for problem in problems]
            continue
        report = check(course, folder.cards)
        errors += [f"{name}: {problem}" for problem in report.errors]
        if report.stale:
            stale += 1
            for line in _stale(name, report):
                print(f"{'PAUSED' if args.allow_stale else 'FAIL'}: {line}", file=sys.stderr)
        elif not report.errors:
            questions = sum(1 for _ in course.questions())
            print(f"{name}: ok, {_counted(len(course.lessons), 'lesson')}, "
                  f"{_counted(questions, 'question')}, "
                  f"{_counted(len(course.manifest.tour), 'tour stop')}")
    for error in errors:
        print(f"FAIL: {error}", file=sys.stderr)
    print(f"learn check: {_counted(len(folder.courses), 'course')}, {stale} paused in part, "
          f"{_counted(len(errors), 'error')}", flush=True)
    return int(bool(errors or (stale and not args.allow_stale)))
