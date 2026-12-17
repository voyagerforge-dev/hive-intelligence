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
| `learn-a-topic/` | Guided reading across a subject. |
| `contribute/` | Drafting and filing a confirmed Hive card in Notes. |
| `review/` | Reviewing waiting Hive cards in an assistant, with decisions only on the reviewer's word. |

## What lives here and what does not

**Here:** the skill bodies. No hostname, no marketplace metadata, no connector URL.

**Not here:** the packaging, which *is* deployment-specific. A deployment wraps these in a
plugin with its own `.claude-plugin/`, its own `.mcp.json` naming its own MCP endpoint, and
its own marketplace entry, in a repository of its own.

## Served over MCP

An assistant that supports the MCP Skills extension gets these skills from the connector itself,
with no plugin to install. A plugin is still how assistants without that support get them.

- The Hive App connector serves `contribute/` and `review/`. Its wheel carries byte-identical
  copies, and a test fails when the two drift apart, so a change here is a change in both places.
- `hive-serve` serves the skills in the folder its `SKILLS_DIR` names, which a deployment keeps
  in its corpus with its own vocabulary. See [Skills](../docs/reference/hive-serve.md#skills).

**These are worked examples, not neutral templates.** They are written for the Manhattan WMOS/SCALE
support practice Hive was first built for, except for `contribute/` and `review/`, which use the generic Notes
connector. The other skills name that vendor's products, and `hive/` names one product's
configuration regimes (OPS versus Traditional). The retrieval procedure they describe is general;
the nouns are not. A deployment in another domain replaces the
vocabulary in its own fork of this directory rather than copying the bodies out; nothing in the
card model or the test fixtures requires these nouns. Generalising the skills upstream so that step
is unnecessary is still open work. See
[known limitations](../docs/concepts/how-hive-works.md#known-limitations).

A deployment fork inherits this directory the same way it inherits `tooling/` and `docs/`:
by merging `upstream`. That is the whole point of putting them here. A skill fixed once is
fixed for every deployment on the next merge, instead of being fixed in one plugin
repository and quietly rotting in the others.

## Naming

Renamed from OKF to Hive on 2026-07-29, in one commit across everything the name touched:
the base skill's directory and its `name:`, the product references in every skill body, the
author service, and the issue-form templates the Contribute skill cites by title.

It was deferred once on purpose. A skill's `name:` is what invokes it and the templates are
cited by their real titles, so renaming any one of those alone leaves a skill that points at
something that is not there. That is why it is one commit rather than a tidy-up.

The MCP **tool** names are unchanged and were never in scope: they are set by the server, and
`find_concepts` and `submit_memory_promotion` say what they do rather than who they belong to.
