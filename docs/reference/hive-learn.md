# hive learn

A course is training made from reviewed shared cards: a guided tour, lessons at three depths and
practice questions. `hive learn` checks courses in a corpus. [Hive App](#review-and-publication-in-hive-app)
reviews, publishes and [teaches](#study-in-hive-app) them. No model takes part in any of these.

| Command | What it does |
|---|---|
| `hive learn check <corpus_dir> [--allow-stale]` | Check every course against the cards it quotes |
| `hive learn stamp <corpus_dir> <product>/<course-slug>` | Write the course's card fingerprints |

`pip install vf-hive` is enough for both. The
[author-a-course skill](../../skills/author-a-course/SKILL.md) tells an assistant how to design a
course.

## Where courses live

```text
<corpus>/
  concepts/                          the cards
  courses/<product>/<course-slug>/
    course.yaml                      title, scope, modules, tour, fingerprints
    lessons/<slug>.yaml              one lesson
    practice/<slug>.yaml             the questions of the lesson with the same slug
```

A course is beside `concepts/`, never inside it, and is not a card type: search never returns one.
`<product>`, `<course-slug>` and lesson slugs are lowercase words joined by single hyphens.
A course folder holds no links and no other files; hidden files are ignored.

## Format

An unknown key refuses. YAML aliases, anchors and tags refuse, and so does a key given twice. Every
title is one line of at most 240 characters. A course holds at most 500 files and 500,000
characters, and one file at most 200,000.

### course.yaml

| Key | Holds |
|---|---|
| `schema` | `1` |
| `title`, `scope` | What the course is called and what it covers |
| `modules` | A list of `id`, `title`, `summary` and `lessons` (slugs). Each lesson is in exactly one module |
| `tour` | Ordered stops: `order` (1, 2, 3 in the listed order), `title`, `description`, and optionally `lessons`, `connects`, `takeaway` and `check` (a question id) |
| `fingerprints` | Card id to SHA-256, written by `hive learn stamp` or Hive App |

### lessons/<slug>.yaml

| Key | Holds |
|---|---|
| `title`, `minutes` | The title, and optionally the reading time |
| `overview` | The short depth |
| `learn` | The default depth: a list of sections with `title` and `body` |
| `deep` | The expert depth: a list of paragraphs |
| `takeaway` | Optionally, what to remember |
| `sources` | At least one `card_id` and `quote` |

### practice/<slug>.yaml

`questions` lists `id` (unique in the course), `kind`, `prompt`, `answer`, `hints` (at least one)
and `sources` (at least one).

| `kind` | `answer` | Also |
|---|---|---|
| `choice` | The right option | `wrong`: 1 to 5 other options |
| `exact` | The value to type, which must appear in a quote | `accept`: other spellings |
| `explain` | A model explanation | |

The [skill](../../skills/author-a-course/SKILL.md#4-the-files) shows an example of each file.

## Checks

`hive learn check` and Hive App refuse:

- a source that is not an approved shared `concept` or `correction` card: an unknown card, a draft,
  a client card, a `memory`, `issue` or database object card, or a card whose header cannot be read;
- a quote that is not, word for word, in the card's body or in the body of an approved correction of
  it. Line breaks and runs of spaces count as one space;
- a retired or replaced card in a lesson or question that is new;
- an `exact` answer that no quote holds;
- a tour whose order has a gap, a link to a lesson or question that does not exist, a lesson in no
  module and a practice file with no lesson.

The check reads card text only as data. It does not judge whether a lesson claims more than its
quotes; the person who reviews the course does.

## When a card changes

A fingerprint is the SHA-256 of a card's body and of the bodies of its approved corrections. It
leaves out the card's header, so a change of tags or related links pauses nothing.

When a card's body or approved corrections change, or the card is retired or replaced:

- every question that quotes it is **paused**;
- every lesson that quotes it is **updating**;
- all other lessons and questions stay active.

Nothing rewrites the course. Update the affected parts and stamp or file it again.

`hive learn check` reports this and exits 1. With `--allow-stale` it prints `PAUSED:` lines and
exits 0 when there is no error, for a corpus CI that must not block a card fix on a course rewrite.

```text
$ hive learn check . --allow-stale
PAUSED: courses/widgets/line-basics: cards changed since the course was stamped: widgets/drying (changed)
PAUSED: courses/widgets/line-basics: paused questions: why-dry
PAUSED: courses/widgets/line-basics: updating lessons: drying
learn check: 1 course, 1 paused in part, 0 errors
```

`hive learn stamp` writes fingerprints only when the course has no errors. Run it after you have read
every quoted card again: it states that the course still holds. It rewrites `course.yaml` and drops
its comments.

## Review and publication in Hive App

A course is not a card, and it has its own draft and version history. The connector has three
tools for it:

| Tool | Purpose |
|---|---|
| `submit_course(project, product, course, files, reason)` | File a new course, or a new version of one, for review; asks to confirm in a form where the assistant can show one |
| `list_courses()` | List published courses with the questions and lessons paused or updating now |
| `get_course(course, version?)` | Open a course by `product/slug`: its versions with who changed and approved each, its files, and what is paused |

`submit_course` takes every file of the course, runs [the checks](#checks) against the cards as Hive
App has them now, writes the fingerprints and puts one item in the review queue. A file that the draft
leaves out is removed.

- A person must approve each new course and each new version at level 1. A reviewer reads the
  change of every file with `get_review_card`, then approves or declines it. The only other
  decision is `change`, to clear a wrong private data finding.
- Publication stops, and the course must be filed again, when a newer version of the course was
  published after the draft was filed, or a card that it quotes changed.
- The runtime role can add course versions but cannot change or remove them. Every signed-in person
  can read a published course.
- When a card that a course quotes changes or is retired, the course stays published. `list_courses`
  and `get_course` name the paused questions and the lessons that are updating.

Hive App compares a course with its own card history first. A card that it has no version of is read
from the served corpus. An edit made to a recorded card directly in Git takes effect on courses only
after an [import](hive-app.md#import-a-corpus-from-git). An import adds no version of a course
while Git holds a file in it that Hive cannot read.

Publication writes only the files that a new version adds, changes or removes, under
`courses/<product>/<course-slug>/`, to the app's one
[destination](hive-app.md#publish-reviewed-cards). The outbox `manifest.json` lists written files in
`files` and, when there are any, removed files in `removed`. An import script must delete those.
With GitHub, publication fails when a file it would change differs in the repository from Hive App's
current version.

## Study in Hive App

Hive App has a **Learn** section beside Knowledge and Ask. Each published course has five views:

| View | Holds |
|---|---|
| Course | Overall progress, the button that starts or resumes the guided tour, and each module with its lessons |
| Tour | The stops in order, with their lessons and an optional quick check. A visit is saved; the check is not scored |
| Lessons | One lesson at three depths, its takeaway, a completion mark, the quotes it rests on and a button to flag a problem |
| Practice | Rounds of up to six due and new questions, or one module or lesson, with hints, the quote after an answer and a flag button |
| Progress | Lessons read, questions mastered and due by module, a JSON export and deletion of the learner's own record |

Below the modules, the Course view names each new course that waits in review, only to a person who
holds an approver role for it in that course's project. An update to a published course is not
listed. Notes opened from a Learn page has a **Back to Learn** button.

Practice questions are graded on the server. A choice or exact question closes after two wrong
tries. For an `explain` question the learner writes a private draft that is never sent, reads the
model answer and says whether they had it.

### Scheduling

[FSRS](https://github.com/open-spaced-repetition/py-fsrs) with its default settings sets each
question's next review from the result:

| Result | Meaning | FSRS rating |
|---|---|---|
| `first_try` | Right at once, with no hint | Good |
| `with_help` | Right at once after a hint | Hard |
| `missed` | Any wrong try, or "Not yet" | Again |

A question counts as **mastered** when FSRS moves it into its review state. A question whose text,
answer or options change starts again. A paused question is never asked and never due.

### Study tools

The Hive App connector has four tools for the same record, so the
[learn-a-topic](../../skills/learn-a-topic/SKILL.md) skill resumes what a person began on the web.

| Tool | Purpose |
|---|---|
| `get_learning_progress(course?)` | The caller's own progress: every published course with where to resume, or one course with its modules and lessons |
| `get_due_practice(course, focus?)` | The questions to ask now, with their answers, hints and quotes: `due`, `module:<id>` or `lesson:<slug>` |
| `record_practice_mark(course, question, result)` | Schedule the next review from `first_try`, `with_help` or `missed`; takes no answer text |
| `record_lesson_progress(course, lesson?, tour_stop?)` | Mark a lesson read or a tour stop visited |

### Privacy

Hive App stores each learner's marks, lessons read, tour position, current round and flags under
their sign-in, and Postgres row-level security lets each person read and change only their own
rows. Administrators cannot read another person's progress. No typed answer is stored. A reviewer
sees on **Overview** which lesson or question learners flagged and how many did, never who. A flag
goes when the learner withdraws it or the flagged text changes.

Courses are read from the course history of Hive App, not from the corpus folder. After an upgrade,
run `hive app init-db` again to add the learning tables, and give your backup role read access to
them. A [backup](hive-app.md#backup-and-restore) holds every learner's progress, so treat it with
the same care as the database.
