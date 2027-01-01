"""`hive corpus eval-refs` serves both rule sets that corpora rely on: one refuses every
client-scoped question, the other allows them for a client that has a folder. Intent: Hive has one
tested version of each corpus tool, and each behaviour a corpus relies on is a setting.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hive.corpus import eval_refs
from tests.corpus.builders import MANIFEST, OPEN, REVIEWED, corpus, write


def run(root: Path, capsys) -> tuple[int, str]:
    code = eval_refs.main(["--root", str(root)])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def asked(tmp_path: Path, policy: dict, *records: object) -> Path:
    root = corpus(tmp_path / "corpus", policy)
    write(root, "concepts/widgets/fix.md", "a card")
    write(root, "eval/basics.jsonl", "".join(
        f"{record if isinstance(record, str) else json.dumps(record)}\n" for record in records))
    return root


def question(*ids: object, **more: object) -> dict:
    return {"query": "intake", "expected_card_ids": list(ids), **more}


@pytest.mark.parametrize("policy", [REVIEWED, OPEN], ids=["reviewed", "open"])
def test_expected_product_cards_resolve_with_or_without_the_prefix(policy, tmp_path, capsys):
    root = asked(tmp_path, policy, question("widgets/intake", "concepts/widgets/intake",
                                            expects_correction="widgets/fix"), "")
    code, out = run(root, capsys)
    assert code == 0, out
    assert "1 evaluation sets, 3 card references checked" in out


@pytest.mark.parametrize("policy", [REVIEWED, OPEN], ids=["reviewed", "open"])
@pytest.mark.parametrize(("record", "message"), [
    (question("widgets/none"), "unresolved card 'widgets/none'"),
    (question("widgets/intake", expects_correction="widgets/none"), "unresolved card"),
    (question("../corpus/concepts/widgets/intake"), "unresolved card"),
    (question("widgets/../widgets/intake"), "unresolved card"),
    (question(), "non-empty list"),
    ("[]", "query must be an object"),
    ("{", "basics.jsonl:1"),
])
def test_a_question_that_expects_no_real_card_is_refused(policy, record, message, tmp_path,
                                                         capsys):
    code, out = run(asked(tmp_path, policy, record), capsys)
    assert code == 1
    assert message in out


def test_a_card_id_is_written_with_forward_slashes(tmp_path, capsys):
    root = asked(tmp_path, OPEN, question("widgets\\intake"))
    # A file by that very name on Linux, and the real card by it on Windows: neither is the id.
    write(root, "concepts/widgets\\intake.md", "a card")
    code, out = run(root, capsys)
    assert code == 1
    assert "unresolved card" in out


def test_a_card_linked_from_outside_the_corpus_does_not_resolve(tmp_path, capsys):
    root = asked(tmp_path, OPEN, question("widgets/borrowed"))
    (root / "concepts/widgets/borrowed.md").symlink_to(write(tmp_path, "outside.md", "a card"))
    code, out = run(root, capsys)
    assert code == 1
    assert "unresolved card 'widgets/borrowed'" in out


def test_a_client_question_is_refused_unless_the_policy_allows_it(tmp_path, capsys):
    record = question("clients/acme/memory/bin-colour", client="acme")
    code, out = run(asked(tmp_path, OPEN, record), capsys)
    assert code == 0, out
    write(tmp_path / "corpus", "corpus-policy.yaml", yaml.safe_dump(REVIEWED))
    code, out = run(tmp_path / "corpus", capsys)
    assert code == 1
    assert "client-scoped queries are not allowed" in out
    assert "unresolved card" in out


@pytest.mark.parametrize("client", ["other", "..", "acme/..", "", 7])
def test_an_allowed_client_question_names_a_client_folder(client, tmp_path, capsys):
    code, out = run(asked(tmp_path, OPEN, question("widgets/intake", client=client)), capsys)
    assert code == 1
    assert "has no clients/ directory" in out


@pytest.mark.parametrize(("allow_empty", "code"), [(False, 1), (True, 0)])
def test_a_corpus_with_no_question_sets_passes_only_when_allowed(allow_empty, code, tmp_path,
                                                                 capsys):
    folders = {"concepts": "concepts", "clients": "clients"}
    root = corpus(tmp_path / "corpus", {"eval": {"allow_empty": allow_empty}},
                  {**MANIFEST, "folders": folders})
    assert run(root, capsys)[0] == code


def test_a_set_that_is_not_text_is_refused_by_name(tmp_path, capsys):
    root = asked(tmp_path, OPEN, question("widgets/intake"))
    (root / "eval/broken.jsonl").write_bytes(b"\xff\xfe")
    with pytest.raises(SystemExit, match="broken.jsonl: cannot be read"):
        run(root, capsys)
