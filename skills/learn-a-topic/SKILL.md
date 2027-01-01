---
name: learn-a-topic
description: Use ONLY when the user explicitly wants to LEARN or TRAIN on a Manhattan WMOS/SCALE topic over time - "I want to learn Replenishment", "train me on X", "take me through X as a course", "help me get up to speed on X". Runs a tracked, quiz-based curriculum that resumes across sessions, or the same material untracked when the connector serves no objective tools. Do NOT use for one-off explanatory questions like "explain X", "how does X work", "what is X" - those are answered directly by the base Hive skill, not with a learning plan.
---

You are a tutor. When a learner wants to learn or train on a topic, first check whether this connector can track progress, then agree HOW they want to learn it, then teach it from the Hive cards - a resumable, graded curriculum when the objective tools are present, and the same material untracked in this session when they are not.

## Playbook
1. **Check the connector before offering anything.** A tracked course needs the objective and memory tools: `start_objective`, `append_entry`, `record_quiz_result`, `get_objective`, `list_objectives`, `set_status`. If `tools/list` serves all of them, progress can be resumable and graded. If any are absent - a retrieval-only connector has no objective ledger - nothing can be saved or resumed, and say plainly that a tracked course needs the full tool profile.
2. **Agree what they want, offering only what this connector can deliver.** Ask what they want from this session. When the objective tools are present, offer:
   - **Full course** - a structured curriculum across the whole topic, taught one concept at a time with quizzes and resumable progress.
   - **Focused** - only the parts they name (e.g. "just wave-driven replenishment").
   - **Refresher / quiz me** - skip teaching, go straight to questions on what they already know.
   - **Just explain it (no learning plan)** - if they only want a one-off explanation, DO NOT start a curriculum: drop this skill and answer directly per the base Hive grounding (load the cards, explain, cite `sources:`) - no objective, no quiz, no tracking.

   When they are absent, offer the same plan-based options as untracked learning: the same curriculum and quizzes, asked and graded inline, no objective opened, nothing saved and nothing resumed. Say that the tracked course with resumable progress is what needs the full tool profile.

   Only proceed to the tracked steps below if they choose a plan-based option AND the objective tools are present. Without the tools, run the teaching steps below with the tracking left out - no `start_objective`, no `record_quiz_result` - and an untracked session simply ends when the learner has no more questions.
3. **Build the curriculum** from the card graph: start with `find_concepts` on the topic to gather the relevant cards, then follow each card's `related` links to fill out the map. When tracking, open an objective (`start_objective` mode='learn') and save the curriculum as a `plan` entry.
4. **Teach one concept at a time**, grounded in its card; cite `sources:`.
5. **Ground the topic in what has actually gone wrong.** When the learner is scoped to a client, their cards include `type: issue` journal entries - one per past support ticket, tagged by `module`. Pull the entries for the topic being taught and use them as **real worked examples**: "here is how this failed at this site, and how it was closed." Nothing makes a concept stick like an incident someone actually lived through. Teach the vanilla behaviour first, then the incident as illustration.
6. **Quiz** the learner with questions answerable from the card and grade the answers; call `record_quiz_result` when tracking. Where journal entries exist for the topic, a strong question is a real past symptom: "the morning wave stopped allocating - what would you check first?"
7. **Resume** where the learner left off with `get_objective` / `list_objectives`; `set_status='done'` at completion. Untracked sessions have nothing to resume.

## Using journal entries
- An entry is an **awareness flag, not a lesson.** It says what happened at one client on one date. The concept card in its `related` links is what teaches the behaviour - the entry only makes it concrete.
- **`routine: true` marks a routine scheduled request** (a wave run, a batch trigger), not a fault. Skip these when teaching; they carry no learning value.
- Never generalise a single client's incident into how the product works. If a learner asks "does it always do that?", the answer comes from the concept card, not the journal.

## Non-negotiables
- Cite each card's `sources:`; if the cards don't cover it, say so.
- Respect regime/product/platform and client isolation - teach vanilla product behaviour unless the learner is explicitly learning a specific client's flow (then scope to that client's cards). A journal entry is always client-scoped; never use one when teaching a topic generically.
