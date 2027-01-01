"""Regression set for how `verify` reads the Markdown of a card.

Intent: a card is read by its Markdown structure, so code blocks, link targets, comments and record
citations are never read as identifiers or claims, and every identifier a card states is still
checked. Every name here is invented.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hive.ingest.local_ml import ResolvedVerifier
from hive.ingest.reader import NliScore
from hive.ingest.verify import verify_corpus_cards
from tests.ingest import corpusbuild as c
from tests.ingest.test_verify import _FakeVerifier, _write_doc_record

RECORD = "widgets/doc/guide@v1"


def _corpus(tmp_path: Path, body: str, source: str = "The queue `SYNC_EVENTS_Q` is used.") -> Path:
    cite = _write_doc_record(
        tmp_path / "sources" / "widgets", "widgets/doc/guide", "v1", "Guide",
        f"# Guide {{#overview}}\n\n{source}\n",
    )
    c.card(tmp_path, "widgets/card", body, sources=[cite])
    return tmp_path


def _missing(root: Path) -> list[str]:
    report = verify_corpus_cards(root, verifier_mode="none")
    assert report["cards_checked"] == 1
    assert {f["kind"] for f in report["findings"]} <= {"exact_id_missing"}
    return [f["identifier"] for f in report["findings"]]


NOT_STATED = {
    "indented-code": "Send one event.\n\n    send(FAKE_INDENTED_Q)\n",
    "fence-in-a-quote": "> ```\n> send(FAKE_QUOTED_Q)\n> ```\n",
    "fence-in-a-list": "- Send it:\n\n  ```\n  send(FAKE_LISTED_Q)\n  ```\n",
    "tilde-fence-holding-backticks": "~~~\n```\nsend(FAKE_TILDE_Q)\n~~~\n",
    "long-fence-holding-a-fence": "````md\n```\nsend(FAKE_LONG_Q)\n````\n",
    "fence-under-an-html-tag": "<details>\n```\nsend(FAKE_DETAILS_Q)\n```\n</details>\n",
    "underlined-related-heading": "Body text.\n\nRelated\n-------\n\n- see fake_related_name\n",
    "bold-related-heading": "Body text.\n\n## **Related**\n\n- see fake_bold_name\n",
    "subsection-of-sources": "## Sources\n\n### Older\n\nThe file fake_source_name.\n",
    "link-target-with-parentheses": "See [the guide](https://h.example/a_(b)/fake_link_name).\n",
    "reference-link": 'See [the guide][g].\n\n[g]: ../files/fake_reference_name "Guide"\n',
    "autolink": "See <https://h.example/help/fake_auto_name> for detail.\n",
    "html-comment": "<!-- was FAKE_COMMENT_Q -->\nBody text.\n",
    "html-comment-over-a-blank-line": "<!--\nFAKE_BLOCK_Q\n\nFAKE_LATER_Q\n-->\nBody text.\n",
    "html-comment-in-a-sentence": "Body <!-- was FAKE_MIDDLE_Q --> text.\n",
    "tracked-deletion-over-two-lines": "Kept text.\n{--Old queue\nFAKE_DELETED_Q was used.--}\n",
    "record-citations": (
        f"See {RECORD}#overview and [the source]({RECORD}).\n\n"
        "| Source |\n|---|\n| widgets/doc/other_guide_name@sha-12345678#t1.r1 |\n\n"
        "Also widgets/table/order_status_codes@v2.1~0a1b2c3d.\n"
    ),
    "template-placeholders": "Use <fake_client_name> and &lt;fake_site_name&gt; here.\n",
    "emphasised-placeholder": "Use _<fake_client_name>_ here.\n",
}


@pytest.mark.parametrize("body", NOT_STATED.values(), ids=NOT_STATED.keys())
def test_what_a_card_does_not_state_is_not_an_identifier(tmp_path: Path, body: str):
    assert _missing(_corpus(tmp_path, body)) == []


STATED = {
    "inline-code": ("Use `INVENTED_INLINE_Q` now.", ["INVENTED_INLINE_Q"]),
    "table-header-and-cell": (
        "| invented_head_name | Value |\n|---|---|\n| INVENTED_CELL_Q | 1 |\n",
        ["invented_head_name", "INVENTED_CELL_Q"],
    ),
    "cell-past-the-header": (
        "| Name |\n|---|\n| one | INVENTED_EXTRA_Q |\n",
        ["INVENTED_EXTRA_Q"],
    ),
    "table-in-a-quote": (
        "> | Name |\n> |---|\n> | INVENTED_QUOTED_Q |\n", ["INVENTED_QUOTED_Q"]
    ),
    "line-under-a-table": (
        "| Name |\n|---|\n| one |\nThen INVENTED_AFTER_TABLE_Q.\n", ["INVENTED_AFTER_TABLE_Q"]
    ),
    "list-item-continuation": (
        "1. Open the screen\n   and set invented.list.key there.\n", ["invented.list.key"]
    ),
    "after-a-tilde-fence": (
        "~~~\n```\n~~~\n\nProse names INVENTED_AFTER_TILDE_Q.\n", ["INVENTED_AFTER_TILDE_Q"]
    ),
    "after-a-long-fence": (
        "````\n```\n````\n\nProse names INVENTED_AFTER_LONG_Q.\n", ["INVENTED_AFTER_LONG_Q"]
    ),
    "escaped-underscores": ("Set INVENTED\\_ESCAPED\\_Q.", ["INVENTED_ESCAPED_Q"]),
    "underscore-emphasis": (
        "Set _INVENTED_ITALIC_Q_ and __invented_bold_col__ first.",
        ["INVENTED_ITALIC_Q", "invented_bold_col"],
    ),
    "compact-table-after-a-citation": (
        f"|Source|Queue|\n|---|---|\n|{RECORD}|INVENTED_BESIDE_CITE_Q|\n",
        ["INVENTED_BESIDE_CITE_Q"],
    ),
    "compact-table-after-a-url": (
        "|Link|Queue|\n|---|---|\n|https://h.example|INVENTED_BESIDE_URL_Q|\n",
        ["INVENTED_BESIDE_URL_Q"],
    ),
    "comment-marks-in-separate-cells": (
        "| A | B | C |\n|---|---|---|\n| <!-- | INVENTED_BETWEEN_Q | --> |\n",
        ["INVENTED_BETWEEN_Q"],
    ),
    "bare-url-path": ("Call https://h.example/api/v1/invented.", ["/api/v1/invented"]),
    "sentence-above-a-rule": ("Set INVENTED_RULED_Q first.\n---\n", ["INVENTED_RULED_Q"]),
    "text-in-an-html-block": (
        "<details>\n<summary>More</summary>\nSet INVENTED_HTML_Q.\n</details>\n",
        ["INVENTED_HTML_Q"],
    ),
    "after-a-related-section": (
        "## Related\n\nfake_name here.\n\n## Use\n\nSet INVENTED_LATER_Q.\n",
        ["INVENTED_LATER_Q"],
    ),
    "after-a-quoted-related-heading": (
        "> ## Related\n\nSet INVENTED_BODY_Q.\n", ["INVENTED_BODY_Q"]
    ),
    "deeply-nested-list": (
        "".join(f"{'  ' * depth}- step {depth}\n" for depth in range(14))
        + f"{'  ' * 14}- set INVENTED_DEEP_Q\n",
        ["INVENTED_DEEP_Q"],
    ),
}


@pytest.mark.parametrize(("body", "expected"), STATED.values(), ids=STATED.keys())
def test_an_identifier_a_card_states_is_checked(tmp_path: Path, body: str, expected: list[str]):
    assert _missing(_corpus(tmp_path, body)) == expected


def _scored(root: Path, score: NliScore) -> tuple[list[tuple[str, str]], list[dict]]:
    verifier = _FakeVerifier(lambda _premise, _hypothesis: score)
    report = verify_corpus_cards(
        root, resolved_verifier=ResolvedVerifier(verifier=verifier, label=verifier.label)
    )
    return [pair for batch in verifier.calls for pair in batch], report["findings"]


def test_claims_are_what_the_card_says_in_prose(tmp_path: Path):
    body = (
        "# Widget jobs\n\n"
        "`__init__` runs before every widget job starts.\n\n"
        "```\nThe widget job is always skipped in this example.\n```\n\n"
        "`select widget job from the queue table`\n\n"
        "- [Read the other widget job guide](widgets/other.md)\n"
        f"- {RECORD}#overview\n"
        "- A widget job retries\n  three times before failing.\n\n"
        "| Job | Behaviour |\n|---|---|\n| Nightly | Runs after the *daily* import |\n"
    )
    pairs, _ = _scored(_corpus(tmp_path, body), NliScore(entailment=1.0, not_entailment=0.0))

    assert {claim for _, claim in pairs} == {
        "__init__ runs before every widget job starts.",
        "A widget job retries three times before failing.",
        "Job: Nightly; Behaviour: Runs after the daily import",
    }


def test_findings_name_the_card_section_and_the_cited_section(tmp_path: Path):
    root = _corpus(
        tmp_path,
        "# Setup\n\n## Queues\n\nThe widget queue INVENTED_QUEUE_Q holds ten jobs.\n",
        source="## Limits {#limits}\n\nThe widget queue holds five jobs.",
    )
    _, findings = _scored(
        root,
        NliScore(entailment=0.01, not_entailment=0.99, neutral=0.0, contradiction=0.99),
    )

    by_kind = {f["kind"]: f for f in findings}
    assert by_kind["exact_id_missing"]["card_section"] == "Setup > Queues"
    assert by_kind["nli_contradiction"]["card_section"] == "Setup > Queues"
    assert by_kind["nli_contradiction"]["source_anchor"] == f"{RECORD}#limits"


def test_a_card_that_states_nothing_is_matched_as_empty_not_as_its_code(tmp_path: Path):
    body = (
        "> ```\n> A failed widget job must be retried only once.\n> ```\n\n"
        "<!-- A failed widget job was retried forever. -->\n\n"
        "`A failed widget job must be retried only once.`\n\n"
        "- `A failed widget job must be retried only once.`\n"
        "- [A failed widget job must be retried only once](widgets/other.md)\n"
    )
    caveat = "A failed widget job must be retried only once."
    pairs, findings = _scored(
        _corpus(tmp_path, body, source=caveat),
        NliScore(entailment=0.01, not_entailment=0.99),
    )

    assert pairs == [("", caveat)]
    assert [f["kind"] for f in findings] == ["dropped_caveat"]
