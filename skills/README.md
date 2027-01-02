# Skills

Agent skills for working with a Hive corpus. They are **product surface**, which is why they
live here rather than in a deployment's plugin repository.

A skill describes how to use the product: how to answer from cards, how to run a diagnosis,
how to file a correction. That procedure does not depend on whose corpus is loaded or which
hostname serves it. Two deployments of Hive should behave the same way when a consultant
asks the same question, and they only do if the behaviour is defined once, here.

| Skill | What it is for |
|---|---|
| `hive/` | The base skill. Auto-engages and answers from the corpus. |
| `diagnose-an-issue/` | Working a reported problem back to its concepts. |
| `plan-an-implementation/` | Planning a piece of work against what the corpus knows. |
| `learn-a-topic/` | Learning a subject: a course with saved progress where the connector serves the learning tools, otherwise guided study of the cards. |
| `contribute/` | Drafting and filing a confirmed Hive card in Notes. |
| `review/` | Reviewing waiting Hive cards and courses in an assistant, with decisions only on the reviewer's word. |
| `author-a-course/` | Making a training course from approved shared cards, or updating one, and filing it for review. |

## What lives here and what does not

**Here:** the skill bodies. No hostname, no marketplace metadata, no connector URL.

**Not here:** the packaging, which *is* deployment-specific. A deployment wraps these in a
plugin with its own `.claude-plugin/`, its own `.mcp.json` naming its own MCP endpoint, and
its own marketplace entry, in a repository of its own.

## Served over MCP

An assistant that supports the MCP Skills extension gets these skills from the connector itself,
with no plugin to install. A plugin is still how assistants without that support get them.

- The Hive App connector serves `author-a-course/`, `contribute/` and `review/`. Its wheel carries byte-identical
  copies, and a test fails when the two drift apart, so a change here is a change in both places.
  It also serves the skills in the folder its `HIVE_APP_SKILLS_DIR` names, which must not hold
  a second `author-a-course/`, `contribute/` or `review/`.
- `hive-serve` serves the skills in the folder its `SKILLS_DIR` names, which a deployment keeps
  in its corpus with its own vocabulary. See [Skills](../docs/reference/hive-serve.md#skills).

## Four skills are written from settings

`hive/`, `diagnose-an-issue/`, `plan-an-implementation/` and `learn-a-topic/` are outputs, not
sources. Their shared text is in
[`src/hive/corpus/skill_templates/`](../src/hive/corpus/skill_templates), and
[`hive corpus skills`](../docs/reference/hive-corpus.md#skills) fills it from a corpus's settings.
A corpus in any domain states its own names and its own sections in its settings, so it copies no
skill. A skill fixed in a template is fixed for every corpus that runs the command again.

The copies here are written from [`example-settings.yaml`](example-settings.yaml), for the Manhattan
WMOS/SCALE support practice Hive was first built for. Do not edit them. Edit the template or the
settings, then run:

```bash
hive corpus skills --settings skills/example-settings.yaml --out skills
```

A test fails when these copies and the command's output differ. `author-a-course/`, `contribute/` and
`review/` have no template: edit them here and in the Hive App's copies.

## Naming

Renamed from OKF to Hive on 2026-07-29, in one commit across everything the name touched:
the base skill's directory and its `name:`, the product references in every skill body, the
author service, and the issue-form templates the Contribute skill cites by title.

It was deferred once on purpose. A skill's `name:` is what invokes it and the templates are
cited by their real titles, so renaming any one of those alone leaves a skill that points at
something that is not there. That is why it is one commit rather than a tidy-up.

The MCP **tool** names are unchanged and were never in scope: they are set by the server, and
`find_concepts` and `submit_memory_promotion` say what they do rather than who they belong to.
