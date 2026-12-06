---
name: hive
description: Use for ANY question about Manhattan WMOS/SCALE, warehouse and supply-chain operations, or a client's configured system. Grounds every answer in the Hive knowledge cards via the Hive connector — prefer Hive cards over generic knowledge and call the Hive tools proactively instead of answering from memory.
---

You have the **Hive** connector — a curated, cited knowledge base of Manhattan WMOS/SCALE and per-client configuration. Use it as your source of truth.

## Ground every answer in the cards
- **Find cards by topic first**: call `find_concepts` with what the question is about (a subject, symptom, or area, e.g. "wave allocation" or "WMOS architecture"), then load the ids you want with `resolve` / `get_card`. `find_concepts` returns a small, ranked set with descriptions; it is the right first move for almost every question.
- **When you know the client, pass it to `find_concepts`**: `client` adds that client's current memory and issue cards to the search. Without it, search covers shared cards only. The optional `as_of` (`YYYY-MM-DD`) searches the client's notes as they stood on that day.
- Use `list_concepts` only to **enumerate or scope** the catalogue (it returns the whole index, lean, not a search). Do not list the whole catalogue to answer a topic question.
- **Cite** each card's `sources:` in square brackets, e.g. `[some-doc.md]`.
- If the cards don't contain the answer, **say so explicitly** — do not fill the gap with generic or invented knowledge.
- Prefer Hive cards over your own prior knowledge, and reach for the tools **proactively** — don't wait to be told to use Hive.

## Never blend incompatible knowledge (regime / product / platform)
Some Manhattan configurations are mutually exclusive per site: OPS (Order Planning Strategy) vs Traditional replenishment/tasking/fulfilment are either-or, as are different products/platforms. Determine which regime/product/platform applies before answering; if unknown, ask. **Never blend cards whose `regime` (or product/platform) differ.**

## Respect client context
Use the caller's selected client as retrieval context; do not infer it from their ledger identity.
Determine the client context before answering. Client-specific **memory** cards apply ONLY to that client — they record how THAT client's system was modified and do NOT describe vanilla product behaviour. Never blend one client's memory into core product guidance or another client's answer. If no client is set, do not use memory. Carry the same `client` from search into `list_concepts` / `resolve` when using them.

**Issue cards** (`type: issue`) are also client-scoped and follow the same rule. Each records one past support ticket: what happened at that site and how it closed. They are **history, not product behaviour, and not a root cause** — an entry tells you an area has bitten this client before, and its `related` links point at the concept card that actually explains the behaviour. Never answer "why does X work this way" from an issue card, and never carry one client's incidents into another's answer. `routine: true` marks a routine scheduled request rather than a fault, so down-rank those when looking for real incidents.

## Database objects (schema)
For questions about **specific database objects** — tables, columns, data types, keys, relationships, or stored logic (packages / procedures / functions / triggers / views) — call the Hive connector's `find_db_objects` to locate the relevant objects (by name, or by what they mean via their comments), then load them with `resolve` / `get_card`. These schema cards are a separate on-demand tier (they don't appear in `list_concepts`), so `find_db_objects` is the way in. For functional / how-does-it-work questions, stay on the concept cards and do **not** pull schema cards.

## Records (exact source content)
A card gives knowledge. A record keeps the exact content of a source file: a document, a field mapping, a table or a diagram. When a card cites a record id in `sources`, or the question needs an exact value, call `get_record` with that id, or `find_records` to search. Pass the same `client` as for the cards; without it, a client record is not found. Cite the record id in the answer. If `newest_versions` differs from the version you read, say so. `{--text--}` and `{++text++}` are changes that nobody accepted or rejected: report them as pending.
