"""The Learn section: a course's overview, guided tour, lessons, practice and private progress.

Learners meet training made from cards, never a list or map of the cards. Every page is rendered
here and works without script; answers are graded here, so a page never holds one before a try.
"""

from collections.abc import Callable
from datetime import datetime
from secrets import token_hex
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from psycopg import Connection
from psycopg.rows import DictRow

from hive.serve.retrieval import Corpus

from . import app_pages, courses, learning
from .db import Identity, Store
from .review import Review

SECTION = ("Learn", "Courses made from reviewed cards, with progress only you can see.",
           "No courses yet", "A course appears here after a reviewer approves it.")
LENSES = {"overview": "Overview", "learn": "Learn", "deep": "Deep dive"}
Token = Annotated[str, Form(max_length=128)]
Value = Annotated[str, Form(max_length=400)]
# FastAPI reads Form() only from the outermost Annotated: a bare Literal, or `Value | None`, would
# silently be read from the query string instead of the posted form.
Posted = Annotated[str | None, Form(max_length=400)]
YesNo = Annotated[Literal["yes", "no"], Form()]
HadIt = Annotated[Literal["yes", "no"] | None, Form()]
Lens = Annotated[Literal["overview", "learn", "deep"], Form()]


def register_learn_pages(app: FastAPI, store: Store, corpus: Corpus | None, *,
                         reader: Callable, shell: Callable, csrf_matches: Callable) -> None:

    def both(method: str, path: str) -> Callable:
        """Serve a page for the workspace and under a project, as the other sections are."""
        def register(handler: Callable) -> Callable:
            for prefix in ("", "/projects/{project}"):
                app.add_api_route(prefix + path, handler, methods=[method])
            return handler
        return register

    def render(request: Request, user: Identity, context: dict, template: str,
               **more: Any) -> Response:
        return shell(request, user, template, section="learn", **context, **more)

    def on_course(request: Request, product: str, course: str,
                  work: Callable[[Connection[DictRow], learning.Published], dict | Response],
                  template: str = "", csrf: str | None = None) -> Response:
        """Run one page, or one press with its form token, against a published course as the
        signed-in learner."""
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, _ = found
        if csrf is not None and not csrf_matches(request, csrf):
            return Response(status_code=403)
        with store.scope(user) as conn:
            catalogue = learning.catalogue(conn, corpus)
            published = catalogue.courses.get(f"{product}/{course}")
            if published is None:
                return Response(status_code=404)
            result = work(conn, published)
            if isinstance(result, Response):
                return result
            learn_due = learning.due_count(conn, corpus, catalogue)
        return render(request, user, context, template, course=published, learn_due=learn_due,
                      base=f"{context['prefix']}/learn/{published.course_id}",
                      several=len(catalogue.courses) > 1, **result)

    def back(request: Request, published: learning.Published, where: str) -> Response:
        project = request.path_params.get("project")
        prefix = f"/projects/{project}" if project else ""
        return RedirectResponse(f"{prefix}/learn/{published.course_id}/{where}", status_code=303)

    @both("GET", "/learn")
    def index(request: Request) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, _ = found
        with store.scope(user) as conn:
            catalogue = learning.catalogue(conn, corpus)
            now = learning.clock()
            rows = [(each, learning.standing(each, learning.progress(conn, each), now))
                    for each in catalogue.courses.values()]
            learn_due = learning.due_count(conn, corpus, catalogue)
        if len(rows) == 1 and not catalogue.held:
            return RedirectResponse(f"{context['prefix']}/learn/{rows[0][0].course_id}", status_code=303)
        return render(request, user, context, "learn_index.html", rows=rows, held=catalogue.held,
                      info=SECTION, learn_due=learn_due)

    @both("GET", "/learn/export")
    def export(request: Request) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        with store.scope(found[0]) as conn:
            data = learning.export(conn)
        return JSONResponse(data, headers={
            "Content-Disposition": 'attachment; filename="hive-learning.json"'})

    @both("POST", "/learn/delete")
    def delete(request: Request, csrf: Token) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        if not csrf_matches(request, csrf):
            return Response(status_code=403)
        with store.scope(found[0]) as conn:
            learning.delete(conn)
        return RedirectResponse(f"{found[1]['prefix']}/learn", status_code=303)

    @both("GET", "/learn/{product}/{course}")
    def course_view(request: Request, product: str, course: str) -> Response:
        def work(conn, published):
            own = learning.progress(conn, published)
            now = learning.clock()
            modules = [(module, learning.standing(published, own, now, module.lessons))
                       for module in published.course.manifest.modules]
            lesson_rows = {}
            for slug in published.course.lessons:
                part = learning.standing(published, own, now, [slug])
                lesson_rows[slug] = (published.course.lessons[slug], part, slug in own.lessons)
            total = learning.standing(published, own, now)
            reviewable = [row for row in app_pages.visible_queue(Review.waiting_queue(conn))
                          if row["proposed_type"] == "course" and row["is_reviewer"]]
            return {"tab": "course", "standing": total, "modules": modules, "lessons": lesson_rows,
                    "stop": learning.resume_stop(published, own),
                    "new": total.questions - total.practiced,
                    "drafts": courses.new_titles(conn, reviewable)}
        return on_course(request, product, course, work, "learn_course.html")

    def tour_page(conn, published, order: int, check: dict | None = None) -> dict:
        tour = published.course.manifest.tour
        stop = tour[order - 1]
        own = learning.progress(conn, published)
        question = None
        if stop.check and stop.check not in published.paused:
            _, question = published.question(stop.check)
        check = check or {"seed": token_hex(4), "tried": [], "outcome": None, "message": "",
                          "revealed": False}
        return {"tab": "tour", "stop": stop, "tour": tour, "visited": own.visited,
                "question": question, "check": check,
                "choices": learning.options(question, check["seed"])
                if question and question.kind == "choice" else [],
                "right_id": learning.option_id(question.answer) if question else "",
                "sources": learning.sources(published, question) if question else []}

    @both("GET", "/learn/{product}/{course}/tour")
    def tour_view(request: Request, product: str, course: str,
                  stop: Annotated[int | None, Query(ge=1, le=10000)] = None) -> Response:
        def work(conn, published):
            order = stop or learning.resume_stop(published, learning.progress(conn, published))
            if order > len(published.course.manifest.tour):
                return Response(status_code=404)
            learning.visit(conn, published, order)
            return tour_page(conn, published, order)
        return on_course(request, product, course, work, "learn_tour.html")

    @both("POST", "/learn/{product}/{course}/tour")
    def tour_check(request: Request, product: str, course: str, csrf: Token,
                   stop: Annotated[int, Form(ge=1, le=10000)],
                   seed: Value = "", tried: Annotated[list[str] | None, Form()] = None,
                   choice: Posted = None, typed: Posted = None, had_it: HadIt = None,
                   reveal: Posted = None) -> Response:
        def work(conn, published):
            if stop > len(published.course.manifest.tour):
                return Response(status_code=404)
            check_id = published.course.manifest.tour[stop - 1].check
            if not check_id or check_id in published.paused:
                return back(request, published, f"tour?stop={stop}")
            _, question = published.question(check_id)
            wrong = [each[:32] for each in (tried or [])[:learning.WRONG_TRIES]]
            check = {"seed": seed[:32], "tried": wrong, "outcome": None, "message": "",
                     "revealed": question.kind == "explain" and bool(reveal or had_it)}
            if not reveal:
                result = learning.attempt(question, wrong, 0, choice=choice, typed=typed,
                                          had_it=None if had_it is None else had_it == "yes",
                                          scored=False)
                check.update(tried=result.tried, outcome=result.outcome, message=result.message)
            return tour_page(conn, published, stop, check)
        return on_course(request, product, course, work, "learn_tour.html", csrf)

    @both("GET", "/learn/{product}/{course}/lessons")
    def lessons_view(request: Request, product: str, course: str,
                     lesson: Annotated[str, Query(max_length=64)] = "",
                     lens: Literal["overview", "learn", "deep"] = "learn") -> Response:
        def work(conn, published):
            own = learning.progress(conn, published)
            slugs = list(published.course.lessons)
            slug = lesson or next((each for each in slugs if each not in own.lessons), slugs[0])
            if slug not in published.course.lessons:
                return Response(status_code=404)
            index = slugs.index(slug)
            module = next(module for module in published.course.manifest.modules
                          if slug in module.lessons)
            part = published.course.lessons[slug]
            return {"tab": "lessons", "slug": slug, "lesson": part, "module": module,
                    "module_number": published.course.manifest.modules.index(module) + 1,
                    "done": own.lessons, "previous": slugs[index - 1] if index else None,
                    "next": slugs[index + 1] if index + 1 < len(slugs) else None,
                    "lens": lens, "lenses": LENSES, "questions": len(published.live([slug])),
                    "flagged": ("lesson", slug) in own.flags,
                    "sources": learning.sources(published, part)}
        return on_course(request, product, course, work, "learn_lessons.html")

    @both("POST", "/learn/{product}/{course}/lessons")
    def lesson_press(request: Request, product: str, course: str, csrf: Token,
                     lesson: Value, done: YesNo, lens: Lens = "learn") -> Response:
        def work(conn, published):
            if lesson not in published.course.lessons:
                return Response(status_code=404)
            learning.set_lesson(conn, published, lesson, done == "yes")
            return back(request, published, f"lessons?lesson={lesson}&lens={lens}#lesson-actions")
        return on_course(request, product, course, work, csrf=csrf)

    @both("POST", "/learn/{product}/{course}/flag")
    def flag(request: Request, product: str, course: str, csrf: Token,
             kind: Annotated[Literal["lesson", "question"], Form()], item: Value,
             on: YesNo, lens: Lens = "learn") -> Response:
        def work(conn, published):
            try:
                learning.set_flag(conn, published, kind, item, on == "yes")
            except ValueError:
                return Response(status_code=404)
            if kind == "lesson":
                return back(request, published, f"lessons?lesson={item}&lens={lens}#lesson-actions")
            return back(request, published, "practice#question")
        return on_course(request, product, course, work, csrf=csrf)

    @both("GET", "/learn/{product}/{course}/practice")
    def practice_view(request: Request, product: str, course: str,
                      focus: Annotated[str | None, Query(max_length=80)] = None) -> Response:
        def work(conn, published):
            now = learning.clock()
            try:
                if focus is not None:
                    learning.focus_lessons(published, focus)
                state = learning.practice_round(conn, published, focus, now)
                lessons = learning.focus_lessons(published, state["focus"])
            except ValueError:
                # A module or lesson of an earlier version of the course.
                return back(request, published, "practice?focus=due")
            own = learning.progress(conn, published)
            data: dict[str, Any] = {
                "tab": "practice", "round_size": learning.ROUND_SIZE, "state": state,
                "standing": learning.standing(published, own, now),
                "focus_lesson": published.course.lessons[lessons[0]].title
                if state["focus"].startswith("lesson:") and lessons else None,
                "question": None,
                "answered": [each for each in state["results"] if each],
            }
            if state["index"] < len(state["queue"]):
                slug, question = published.question(state["queue"][state["index"]])
                due = state["due"] and datetime.fromisoformat(state["due"])
                data.update(
                    question=question, slug=slug, lesson=published.course.lessons[slug],
                    choices=learning.options(question, state["id"])
                    if question.kind == "choice" else [],
                    right_id=learning.option_id(question.answer),
                    sources=learning.sources(published, question),
                    next_review=learning.until(due, now) if due else "",
                    flagged=("question", question.id) in own.flags)
            return data
        return on_course(request, product, course, work, "learn_practice.html")

    @both("POST", "/learn/{product}/{course}/practice")
    def practice_press(request: Request, product: str, course: str, csrf: Token,
                       round_id: Value, index: Annotated[int, Form(ge=0, le=10000)],
                       action: Annotated[Literal["answer", "hint", "reveal", "next"], Form()],
                       choice: Posted = None, typed: Posted = None,
                       had_it: HadIt = None) -> Response:
        def work(conn, published):
            answer = {} if action != "answer" else {
                "choice": choice, "typed": typed,
                "had_it": None if had_it is None else had_it == "yes"}
            learning.act(conn, published, round_id, index, action, learning.clock(), **answer)
            return back(request, published, "practice#question")
        return on_course(request, product, course, work, csrf=csrf)

    @both("GET", "/learn/{product}/{course}/progress")
    def progress_view(request: Request, product: str, course: str) -> Response:
        def work(conn, published):
            own = learning.progress(conn, published)
            now = learning.clock()
            total = learning.standing(published, own, now)
            return {"tab": "progress", "standing": total,
                    "first_try": round(100 * total.right / total.practiced)
                    if total.practiced else None,
                    "modules": [(module, learning.standing(published, own, now, module.lessons))
                                for module in published.course.manifest.modules]}
        return on_course(request, product, course, work, "learn_progress.html")
