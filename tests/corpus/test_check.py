"""`hive corpus check` holds every card rule that a corpus relies on, each one a key of its
corpus-policy.yaml. Intent: Hive has one tested version of each corpus tool, and each behaviour a
corpus relies on is a setting.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from hive.corpus import check
from tests.corpus.builders import (
    DECISION,
    HIVE_ID,
    MANIFEST,
    OPEN,
    REVIEWED,
    card,
    commit,
    corpus,
    git,
    write,
)


def run(root: Path, capsys, *args: str) -> tuple[int, str]:
    code = check.main(["--root", str(root), *args])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def reviewed(tmp_path: Path) -> Path:
    root = corpus(tmp_path / "corpus", REVIEWED)
    git(root, "init", "-q", "-b", "main")
    commit(root, "add cards")
    return root


@pytest.mark.parametrize("policy", [REVIEWED, OPEN], ids=["reviewed", "open"])
def test_a_clean_corpus_passes(policy, tmp_path, capsys):
    root = corpus(tmp_path / "corpus", policy)
    git(root, "init", "-q")
    commit(root, "add cards")
    code, out = run(root, capsys)
    assert code == 0, out
    assert "1 product cards, 1 client cards, 0 errors" in out


def _product(**fields):
    return lambda root: card(root, "concepts/widgets/intake.md", **fields)


def _client(**fields):
    return lambda root: card(root, "clients/acme/memory/bin-colour.md", **fields)


def _correction(text):
    return lambda root: card(root, "concepts/widgets/fix.md", text, type="correction")


# Each entry is one violation of a clean corpus and what the refusal says.
BOTH_RULE_SETS = {
    "no frontmatter": (lambda root: write(root, "concepts/widgets/intake.md", "Prose only.\n"),
                       "missing or invalid frontmatter"),
    "broken yaml": (lambda root: write(root, "concepts/widgets/intake.md", "---\na: [\n---\n"),
                    "missing or invalid frontmatter"),
    "impossible date": (lambda root: write(root, "concepts/widgets/intake.md", "---\nsince: 2026-02-30\n---\n"),
                        "missing or invalid frontmatter"),
    "wrong product folder": (_product(product="gadgets"), "match its declared product directory"),
    "undeclared product": (lambda root: card(root, "concepts/other/x.md"), "product facet"),
    "client key": (_product(client="acme"), "client content does not belong"),
    "customer key": (_product(customer="acme"), "client content does not belong"),
    "memory under concepts": (_product(type="memory"), "client content does not belong"),
    "unknown type": (_product(type="essay"), "unknown card type"),
    "no title": (_product(title=None), "title is required"),
    "bad status": (_product(status="done"), "invalid or missing status"),
    "undeclared client": (lambda root: card(root, "clients/other/memory/x.md"), "not declared"),
    "wrong client field": (_client(client="other"), "client field must equal"),
    "client card without a title": (_client(title=None), "title is required"),
    "client card bad status": (_client(status="done"), "invalid or missing status"),
    "client card without frontmatter": (
        lambda root: write(root, "clients/acme/memory/bin-colour.md", "Prose only.\n"),
        "bin-colour.md: missing or invalid frontmatter"),
}


@pytest.mark.parametrize("policy", [REVIEWED, OPEN], ids=["reviewed", "open"])
@pytest.mark.parametrize("case", BOTH_RULE_SETS)
def test_a_violation_of_either_rule_set_is_refused(policy, case, tmp_path, capsys):
    root = corpus(tmp_path / "corpus", policy)
    git(root, "init", "-q")
    change, message = BOTH_RULE_SETS[case]
    change(root)
    commit(root, "add cards")
    code, out = run(root, capsys)
    assert code == 1
    assert message in out


REVIEWED_ONLY = {
    "issue card": (_client(type="issue"), "must be type memory"),
    "issues tree": (lambda root: card(root, "clients/acme/issues/t.md"), "live only at"),
    "non-markdown file": (lambda root: write(root, "clients/acme/flow.py", ""),
                          "only markdown cards"),
    "file beside clients": (lambda root: write(root, "clients/notes.md", ""),
                            "only client directories"),
    "undeclared product on a client card": (_client(product="other"), "declared products"),
    "no memory cards": (lambda root: (root / "clients/acme/memory/bin-colour.md").unlink(),
                        "no memory cards"),
    "no product cards": (lambda root: (root / "concepts/widgets/intake.md").unlink(),
                         "no product cards found"),
    "no approved note": (_client(sources=None), "needs an approved-note source"),
    "another source kind": (_client(sources=[{"kind": "memo", "ref":
                                              "notes-repo/notes/acme/2026-01-02-AbCd.md"}]),
                            "needs an approved-note source"),
    "another client's note": (_client(sources=[{"kind": "approved-note", "ref":
                                                "notes-repo/notes/other/2026-01-02-AbCd.md"}]),
                              "needs an approved-note source"),
    "email in a client card": (_client(body="Ask someone@example.com.\n"), "email address"),
    "URL in a client card": (_client(body="See https://example.com.\n"), "URL must stay out"),
    "ticket in a client card": (_client(body="From SUP-12345.\n"), "ticket number"),
    "long number in a client card": (_client(body="Order 123456789.\n"), "long digit string"),
    "email in a correction": (_correction("Ask someone@example.com.\n"), "email address"),
    "client named in a correction": (_correction("Seen at an ACME site.\n"),
                                     "never name a client"),
}


@pytest.mark.parametrize("case", REVIEWED_ONLY)
def test_the_reviewed_rules_refuse_what_their_policy_forbids(case, tmp_path, capsys):
    root = reviewed(tmp_path)
    change, message = REVIEWED_ONLY[case]
    change(root)
    commit(root, "change cards")
    code, out = run(root, capsys)
    assert code == 1
    assert message in out


def test_product_facts_that_look_like_private_data_pass(tmp_path, capsys):
    root = reviewed(tmp_path)
    card(root, "concepts/widgets/fix.md", "Raises ORA-01722 and PLS-00201 at an acmeish site.\n",
         type="correction")
    commit(root, "add a correction")
    code, out = run(root, capsys)
    assert code == 0, out


def test_the_open_rules_keep_a_clients_tools_and_documents(tmp_path, capsys):
    root = corpus(tmp_path / "corpus", OPEN)
    write(root, "clients/acme/flows/run.py", "")
    write(root, "clients/acme/documents/guide.md", "Not a card.\n")
    write(root, "clients/acme/memory/README.md", "Not a card.\n")
    write(root, "concepts/widgets/README.md", "Not a card.\n")
    card(root, "clients/acme/memory/ticket.md", type="issue", sources=None,
         body="Ask someone@example.com about SUP-12345.\n")
    card(root, "concepts/widgets/table.md", type="dbobject", status=None)
    card(root, "concepts/gadgets/api.md", status="generated")
    code, out = run(root, capsys)
    assert code == 0, out
    assert "3 product cards, 2 client cards" in out


def _memory_required(tmp_path: Path) -> Path:
    root = corpus(tmp_path / "corpus", {**OPEN, "clients": {"require_memory": True}})
    (root / "clients/acme/memory/bin-colour.md").unlink()
    return root


def test_a_skipped_file_is_not_a_clients_memory(tmp_path, capsys):
    root = _memory_required(tmp_path)
    write(root, "clients/acme/memory/README.md", "Not a card.\n")
    code, out = run(root, capsys)
    assert code == 1
    assert "acme: declared client has no memory cards" in out


def test_a_card_deeper_in_the_memory_folder_is_a_clients_memory(tmp_path, capsys):
    root = _memory_required(tmp_path)
    card(root, "clients/acme/memory/2026/bin-colour.md")
    code, out = run(root, capsys)
    assert code == 0, out


def test_index_and_log_files_are_not_cards(tmp_path, capsys):
    root = reviewed(tmp_path)
    write(root, "concepts/widgets/index.md", "- [Intake](intake.md)\n")
    write(root, "concepts/log.md", "Rebuilt.\n")
    commit(root, "add indexes")
    code, out = run(root, capsys)
    assert code == 0, out
    assert "1 product cards" in out


def test_a_card_that_hive_app_retired_passes(tmp_path, capsys):
    # Intent: a card that Hive App retires stays valid outside it. It retires shared cards and notes.
    root = corpus(tmp_path / "corpus", OPEN)
    card(root, "concepts/widgets/intake.md", status="retired", until="2026-01-02")
    card(root, "clients/acme/memory/bin-colour.md", status="retired", until="2026-01-02")
    code, out = run(root, capsys)
    assert code == 0, out


def test_an_extra_status_belongs_to_its_product_alone(tmp_path, capsys):
    root = corpus(tmp_path / "corpus", OPEN)
    card(root, "concepts/widgets/intake.md", status="generated")
    code, out = run(root, capsys)
    assert code == 1
    assert "invalid or missing status" in out


def test_a_corpus_decides_its_own_forbidden_text(tmp_path, capsys):
    policy = {**OPEN, "forbidden_text": {
        "patterns": [{"name": "codename", "regex": "bluebird", "ignore_case": True}],
        "in_client_cards": True}}
    root = corpus(tmp_path / "corpus", policy)
    card(root, "clients/acme/memory/bin-colour.md", "Project Bluebird, SUP-12345.\n")
    code, out = run(root, capsys)
    assert code == 1
    assert "codename must stay out of client cards: 'Bluebird'" in out
    assert "ticket number" not in out


@pytest.mark.parametrize(("require", "code"), [("any", 1), ("none", 0)])
def test_an_empty_corpus_fails_unless_its_policy_allows_it(require, code, tmp_path, capsys):
    root = corpus(tmp_path / "corpus", {"cards": {"require": require}})
    shutil.rmtree(root / "concepts/widgets")
    shutil.rmtree(root / "clients/acme")
    assert run(root, capsys)[0] == code


def test_a_citation_of_a_missing_record_is_refused_where_the_policy_asks(tmp_path, capsys):
    root = corpus(tmp_path / "corpus", OPEN)
    card(root, "concepts/widgets/intake.md",
         sources=[{"ref": "widgets/doc/no-such-guide@abcdef123456"}])
    code, out = run(root, capsys)
    assert code == 1
    assert "no-such-guide" in out
    write(root, "corpus-policy.yaml", yaml.safe_dump({**OPEN, "cards": {"citations": False}}))
    assert run(root, capsys)[0] == 0


def test_a_clients_folder_the_manifest_leaves_out_is_not_skipped_silently(tmp_path, capsys):
    folders = {"concepts": "concepts"}
    root = corpus(tmp_path / "corpus", OPEN, {"schema": 1, "folders": folders})
    code, out = run(root, capsys)
    assert code == 1
    assert "maps no clients folder" in out


def test_the_manifest_may_name_folders_differently(tmp_path, capsys):
    folders = {"concepts": "cards", "clients": "customers"}
    root = corpus(tmp_path / "corpus", {"cards": {"citations": False}},
                  {"schema": 1, "folders": folders})
    shutil.rmtree(root / "concepts")
    shutil.rmtree(root / "clients")
    card(root, "cards/widgets/intake.md")
    code, out = run(root, capsys)
    assert code == 0, out
    card(root, "cards/widgets/intake.md", status="done")
    assert "cards/widgets/intake.md: invalid or missing status" in run(root, capsys)[1]


# -- Hive review provenance -------------------------------------------------------------------

HIVE_CARD = f"clients/acme/memory/note-{HIVE_ID}.md"
SUBJECT = f"Hive review {DECISION}-{HIVE_ID}"


def publish(root: Path, message: str = SUBJECT, **fields) -> Path:
    path = card(root, HIVE_CARD, sources=fields.pop("sources", None), **fields)
    commit(root, message)
    return path


@pytest.mark.parametrize("message", [SUBJECT, f"{SUBJECT} (#12)"])
def test_a_hive_review_publication_proves_its_card(message, tmp_path, capsys):
    root = reviewed(tmp_path)
    publish(root, message)
    code, out = run(root, capsys)
    assert code == 0, out
    assert "2 client cards, 0 errors" in out


def test_the_named_revision_proves_a_file_staged_from_it(tmp_path, capsys):
    root = reviewed(tmp_path)
    git(root, "checkout", "-q", "-b", "publication")
    text = publish(root).read_text()
    git(root, "checkout", "-q", "main")
    write(root, HIVE_CARD, text)
    assert run(root, capsys, "--rev", "publication")[0] == 0
    assert "not committed in HEAD" in run(root, capsys)[1]


@pytest.mark.parametrize("message", [
    "feat: add a memory", f"Hive review {DECISION}-{'f' * 32}", f"{SUBJECT} and more",
    f"Revert {SUBJECT}", f"Hive review {DECISION[:-1]}-{HIVE_ID}"])
def test_only_this_cards_own_review_commit_proves_it(message, tmp_path, capsys):
    root = reviewed(tmp_path)
    publish(root, message, sources=[{"kind": "approved-note",
                                     "ref": "notes-repo/notes/acme/2026-01-02-AbCd.md"}])
    code, out = run(root, capsys)
    assert code == 1
    assert "not this card's Hive review publication" in out


def test_a_review_commit_proves_only_the_note_path(tmp_path, capsys):
    root = reviewed(tmp_path)
    card(root, "clients/acme/memory/other-name.md", sources=None)
    commit(root, SUBJECT)
    code, out = run(root, capsys)
    assert code == 1
    assert "not named note-<card id>.md" in out


def test_a_card_added_again_by_another_commit_loses_its_review(tmp_path, capsys):
    root = reviewed(tmp_path)
    path = publish(root)
    text = path.read_text()
    path.unlink()
    commit(root, "remove it")
    write(root, HIVE_CARD, text)
    commit(root, "add it back")
    assert "not this card's Hive review publication" in run(root, capsys)[1]


def test_inherited_git_settings_cannot_point_the_check_elsewhere(tmp_path, capsys, monkeypatch):
    root = reviewed(tmp_path)
    publish(root)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    code, out = run(root, capsys)
    assert code == 0, out


def test_history_that_cannot_prove_a_card_is_refused(tmp_path, capsys):
    root = reviewed(tmp_path)
    publish(root)
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth=1", root.as_uri(), str(shallow))
    assert "the checkout is shallow" in run(shallow, capsys)[1]
    export = tmp_path / "export"
    shutil.copytree(root, export, ignore=shutil.ignore_patterns(".git"))
    code, out = run(export, capsys)
    assert code == 1
    assert "not a git repository root" in out


def test_a_shallow_checkout_is_refused_even_when_a_note_backs_every_card(tmp_path, capsys):
    root = reviewed(tmp_path)
    commit(root, "a second commit")
    git(tmp_path, "clone", "-q", "--depth=1", root.as_uri(), str(tmp_path / "shallow"))
    code, out = run(tmp_path / "shallow", capsys)
    assert code == 1
    assert "git history is required to check card provenance: the checkout is shallow" in out


def test_a_corpus_inside_another_repository_is_refused(tmp_path, capsys):
    root = corpus(tmp_path / "outer/corpus", REVIEWED)
    git(tmp_path / "outer", "init", "-q")
    commit(tmp_path / "outer", "add cards")
    code, out = run(root, capsys)
    assert code == 1
    assert "not a git repository root" in out


@pytest.mark.parametrize("rev", ["--all", "", "   "])
def test_a_revision_that_is_blank_or_an_option_is_refused(rev, tmp_path, capsys):
    with pytest.raises(SystemExit) as refused:
        run(reviewed(tmp_path), capsys, f"--rev={rev}")
    assert refused.value.code == 2
    assert "--rev must name a commit" in capsys.readouterr().err


# -- what is refused before any card is read -------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "   ", "no/such/folder"])
def test_a_missing_or_empty_corpus_path_names_the_setting(value, tmp_path, monkeypatch):
    # The working directory is a complete corpus: an empty setting must not read it.
    monkeypatch.chdir(corpus(tmp_path / "decoy", OPEN))
    monkeypatch.delenv("CORPUS_DIR", raising=False)
    if value is not None:
        monkeypatch.setenv("CORPUS_DIR", value)
    with pytest.raises(SystemExit, match="CORPUS_DIR"):
        check.main([])


def test_an_empty_root_flag_does_not_fall_back_to_the_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("CORPUS_DIR", str(corpus(tmp_path / "corpus", OPEN)))
    with pytest.raises(SystemExit, match="--root is not set"):
        check.main(["--root", ""])


def test_the_corpus_setting_names_the_corpus(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CORPUS_DIR", str(corpus(tmp_path / "corpus", OPEN)))
    assert check.main([]) == 0, capsys.readouterr()


def _manifest(**changes):
    return yaml.safe_dump({**MANIFEST, **changes})


def _folders(**changes):
    return _manifest(folders={**MANIFEST["folders"], **changes})


@pytest.mark.parametrize(("name", "text", "message"), [
    ("corpus-manifest.yaml", None, "there is no such file"),
    ("corpus-manifest.yaml", _manifest(schema=2), "schema 2 is not supported"),
    ("corpus-manifest.yaml", "schema: 2\nsomething_new: 1\n", "schema 2 is not supported"),
    ("corpus-manifest.yaml", _manifest(schema="1"), "schema must be a whole number"),
    ("corpus-manifest.yaml", _manifest(extra=1), "extra"),
    ("corpus-manifest.yaml", _folders(clients=""), "folders.clients"),
    ("corpus-manifest.yaml", _folders(clients="../corpus"), "inside the corpus"),
    ("corpus-manifest.yaml", _folders(clients="/tmp"), "inside the corpus"),
    ("corpus-manifest.yaml", _folders(concepts="."), "inside the corpus"),
    ("corpus-manifest.yaml", _folders(records="sources"), "folders.records: sources is not"),
    ("corpus-policy.yaml", None, "there is no such file"),
    ("corpus-policy.yaml", "clients: {strict_layuot: true}\n", "strict_layuot"),
    ("corpus-policy.yaml", "cards: {citations: 'no'}\n", "cards.citations"),
    ("corpus-policy.yaml", "forbidden_text: {patterns: [emails]}\n", "unknown detector emails"),
    ("corpus-policy.yaml", "forbidden_text: {patterns: [{name: x, regex: '('}]}\n",
     "not a regular expression"),
    ("corpus-policy.yaml", "clients: {provenance: {}}\n", "name approved_note, hive_review"),
    ("corpus-policy.yaml", "clients: {provenance: {approved_note: notes/}}\n", "{client}"),
    ("corpus-profile.yaml", None, "there is no such file"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: acme\n", "list of names"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: [Acme Inc]\n", "[a-z0-9-]"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: false\n", "list of names"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: 0\n", "list of names"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: ''\n", "list of names"),
    ("corpus-profile.yaml", "facets: {product: [widgets]}\nclients: [123]\n", "list of names"),
])
def test_a_file_that_cannot_be_obeyed_is_refused(name, text, message, tmp_path):
    root = corpus(tmp_path / "corpus", OPEN)
    (root / name).unlink()
    if text is not None:
        write(root, name, text)
    with pytest.raises(SystemExit) as refused:
        check.main(["--root", str(root)])
    assert message in str(refused.value)


def test_a_mapped_folder_that_leads_outside_the_corpus_is_refused(tmp_path):
    root = corpus(tmp_path / "corpus", OPEN)
    (tmp_path / "outside").mkdir()
    shutil.rmtree(root / "eval")
    (root / "eval").symlink_to(tmp_path / "outside")
    with pytest.raises(SystemExit, match="leads outside the corpus"):
        check.main(["--root", str(root)])


def test_the_example_files_are_a_working_corpus(tmp_path, capsys):
    """An operator copies examples/; a file there that the check refuses is a broken start."""
    examples = Path(__file__).parents[2] / "examples"
    root = corpus(tmp_path / "corpus", OPEN)
    for name in ("corpus-manifest.yaml", "corpus-policy.yaml"):
        shutil.copy(examples / name, root / name)
    for folder in yaml.safe_load((root / "corpus-manifest.yaml").read_text())["folders"].values():
        (root / folder).mkdir(exist_ok=True)
    git(root, "init", "-q")
    commit(root, "add cards")
    code, out = run(root, capsys)
    assert code == 0, out
