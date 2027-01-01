# Synthetic body-recall evaluation

These invented hobby-reference cards and questions are a lexical retrieval experiment, not
customer data, production questions, or evidence of real-user quality. No external corpus or
model is used. The answer labels come from the authored facts in `cases.json`, not a scorer.

The fixture was authored before changing body retrieval. Twelve topic families are development
cases; twenty different families are held out. Each family has one body-detail question, one
exact-title control and one description-based paraphrase control. The paraphrases intentionally
share description vocabulary: they test metadata regressions, not semantic understanding.
The same full corpus is visible in each split, as it would be in serving; only the labelled
questions used to select a strategy differ.

`tests/serve/retrieval_evaluation.py` materializes the cards in a temporary directory and calls the
actual `find_concepts` tool at its default limit of 20. It resolves each gold card to check its
answer exists. Each answer card has 24 topical nonanswers, enough to fill the result window,
and a long nonanswer repeating its title 1,000 times. This deliberately stresses candidate
starvation and body repetition rather than modeling a natural distribution of documents.
There are 832 cards, 36 development questions and 60 held-out questions. Three negative queries
exercise missing terms, punctuation and stopwords.

From the repository root:

```sh
uv run python -m tests.serve.retrieval_evaluation --split development
uv run python -m tests.serve.retrieval_evaluation --split heldout
```

Keep JSON output outside the checkout. It contains dataset SHA-256, case IDs and ranks, category
hit@1/5/20 and MRR@20, negative-hit counts, and measured cold and warm timings. The first search
loads the index; subsequent searches still include the stat-based freshness check. Timings are
observations on this fixture, not a production latency promise. Search output contains no card
bodies or question text.

Before ranking edits, save both baseline reports and freeze this fixture and evaluator in a
commit. Choose the candidate using development cases only, then fix its algorithm before
reading held-out candidate scores. The final held-out comparison follows independent code
review. Do not retune against exposed held-out results; a failure blocks that candidate.

```sh
uv run python -m tests.serve.retrieval_evaluation --split heldout --baseline /path/to/baseline.json
```

The command exits unsuccessfully unless all predeclared retrieval criteria hold:

- At least twenty distinct held-out topic families have a body question.
- Body hit@20 increases and the paired MRR@20 difference has a positive lower 95% bound.
- No title or description-paraphrase control loses rank or a top-20 hit.
- Negative queries return no hits.

The interval uses 2,000 paired bootstrap samples with a fixed seed, one body question per topic.
It describes uncertainty across these authored topics, not a population of real users.
The comparator refuses a changed fixture digest, split or set of case identities.

A separate development regression in `tests/test_body_recall.py` covers field-frequency
imbalance without changing these frozen cases: 980 of 1,000 cards match `setup` in metadata,
while twenty match it only in bodies. The exact-title card must remain first in ordinary search,
explained search and the semantic candidate union. Independent body IDF with an uncapped half
weight fails this control by pushing that card outside the first twenty results. Run this
regression before accepting a candidate for the held-out comparison.

Scope, lifecycle, response shape, index freshness and semantic egress need separate interface
regressions: aggregate recall is not evidence for those contracts. A separate 1,000-card local
cost check compares the same baseline and final workload; the warm median budget is twice the
baseline plus 10 ms. No new dependency, network call or model is allowed on the keyless path.
