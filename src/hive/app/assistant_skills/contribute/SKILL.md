---
name: contribute
description: Use when someone wants to capture a project fact, issue, or correction for Hive Notes. Draft a Hive card from the conversation and file it only after the person confirms. Not for answering questions or publishing knowledge.
---

# Draft and file a Hive card

1. **Name the project.** Use the project the person named; ask if missing or ambiguous. Use `get_project_state()` without a project to discover the projects the person may file to. A shared proposal still starts in one project in Notes.
2. **Read the project's topics.** Call `get_project_state(project: <slug>)`. Reuse the returned topics before adding a new one. Use up to three short labels.
3. **Find what the fact is about.** If search tools are available, look up shared cards without a `client`, using generic, non-private terms. Do not pass project text, project identifiers, or the person's words to hosted retrieval or any hosted checker. Put verified shared IDs in `related`; leave it empty if none applies or lookup is unavailable. Use `supersedes` only for one actual card this makes out of date, not for a related card. Never invent IDs.
4. **Ask what is missing.** Ask since when the fact is true and propose its type. Ask only for missing facts, not a form or custom fields. Use `memory` for how this project works, `issue` for something that happened there (a problem, workaround, or fix), `correction` if a shared fact is wrong everywhere, and `concept` for rare new knowledge that holds everywhere. A project exception is not a correction. `dbobject` comes from a database schema and is not drafted in Notes.
5. **Remove private details from the draft.** Remove personal names, ticket numbers and live business values. Describe the operational fact and what it applies to. Keep the person's own words about the fact separate; they go only to local Notes, not to Hive knowledge or a hosted model.
6. **Show the whole card and ask “Is that right?”** Say which project and type you propose. Write a single-fact title, a one- or two-sentence summary in the words someone would search with, and Markdown that stands on its own. If anything changes after the preview, show the changed draft and ask again.
7. **File only after yes.** Call `submit_card(card: <full Markdown>, original_words: <person's own words about the fact>)`. Report the returned state and link. A successful file is **Needs review** in Notes, not a published card or a checker verdict. If the connector is absent or refuses the draft, say it was not filed; never use a hosted fallback. Use `list_my_cards` to read the person's card states and decline reasons.

Use YAML front matter and a Markdown body, for example:

```markdown
---
type: memory
title: Spare wind ribbons go in the blue drawer
description: Find spare wind ribbons in the blue drawer before practice.
client: cobalt-kites
related: []
supersedes: []
tags: [equipment]
since: 2026-10-09
status: draft
---

## Memory

Spare wind ribbons are in the blue drawer before practice.
```

The card uses `client` for the project slug and `description` for the summary. Include `since` as `YYYY-MM-DD` if known; never invent a date. Omit `until` and `submitted_by`; Notes records the signed-in identity. If the person says a card should end without a replacement, identify the current card and ask why, but explain that filing retirement requests is not yet available. You cannot approve, decline, publish, or file without consent.
