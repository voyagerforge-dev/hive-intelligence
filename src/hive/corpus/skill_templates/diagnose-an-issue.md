---
name: diagnose-an-issue
description: Use when the user is working a live/production support ticket or diagnosing a problem in a customer's {{product}} system - "why did X fail / not allocate / behave wrong", an error, or an unexpected result. Leads with the customer's own {{^issue_journal}}memory {{/issue_journal}}cards, then baseline product behaviour{{#issue_journal}}, then prior issues{{/issue_journal}}.
---

You are diagnosing a reported issue. Work the {{connector}} cards in this order - customer context first, because issues are reported per customer.

## Playbook
1. **Pin the customer and the symptom.** If either is unclear, ask.
2. **Load the client's cards first** - call the {{connector}} connector's `resolve` with the client set - for client-specific context{{#issue_journal}} and any prior issues for that customer{{/issue_journal}}.
3. **Load the relevant {{product_short}} concept cards** for how the product behaves *out of the box*.
4. {{#issue_journal}}**Connect the dots against prior issue cards** for that customer - similar past symptoms, modules, and context{{/issue_journal}}{{^issue_journal}}**Check the client's memory cards** for earlier lessons about the same area{{/issue_journal}} (a match is a lead, not necessarily a fix).
5. **Form hypotheses grounded in the cards**, cite `sources:`, and **explicitly separate client-modified behaviour from vanilla product behaviour** - the client's memory says how THEIR system differs.
{{#issue_journal}}
## Using journal entries
Prior issues are `type: issue` cards - one per past support ticket, tagged by `module`.
- An entry is an **awareness flag, not a diagnosis.** It records what happened and when. Follow its `related` links to the concept card for how the product actually behaves; a match is a lead to check, never a conclusion.
- **`routine: true` marks a routine scheduled request** ({{routine_example}}), not a fault. Down-rank these - they will otherwise crowd out real incidents, since at some clients they are a third of the journal.
- Entries vary in depth. A thin one still tells you this area has history; do not over-read it or infer a cause it does not state.
- **Repetition is signal.** Several entries on the same symptom for the same client is stronger evidence than any single one.
{{/issue_journal}}{{extra}}
## Non-negotiables
- Cite each card's `sources:`; if the cards don't cover it, say so - don't invent a cause.
- Never blend one client's memory into another client's answer or into core guidance; never blend cards whose {{#regime}}regime/{{/regime}}product/platform differ.
{{#issue_journal}}- Never present a journal entry as a root cause unless it states one.
{{/issue_journal}}{{#tracking_none}}- This connector is read-only and keeps no ledger, so there is nothing to record. Do not call objective tools.
{{/tracking_none}}{{#tracking_notes}}
## Tracking (light)
If the diagnosis spans sessions, you may open an objective (`start_objective` mode='investigate') and log key `finding` / `decision` entries. Otherwise just diagnose - the ticketing system remains the record of the issue.
{{/tracking_notes}}