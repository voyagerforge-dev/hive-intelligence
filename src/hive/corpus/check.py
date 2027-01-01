"""`hive corpus check`: a corpus's boundaries, card fields and provenance, by its own policy."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from hive.core.corpus import CLIENT_SCOPED_TYPES, MEMORY
from hive.corpus.manifest import ROOT_HELP, Corpus, corpus_root, open_corpus, read_file, refuse
from hive.corpus.policy import Policy, load_policy
from hive.gen.profile import PROFILE_FILENAME, load_profile
from hive.gen.records import locations, record_roots
from hive.gen.scripts import citation_lint
from hive.serve.resolver import parse_frontmatter

CLIENT_NAME = re.compile(r"[a-z0-9-]+")
NOTE_FILE = re.compile(r"\d{4}-\d{2}-\d{2}-[A-Za-z0-9]+\.md")
# The Hive app sets this file name and this commit subject itself. A card's own text never proves
# a Hive review: the app copies contributor fields such as `sources` into the card.
HIVE_CARD = re.compile(r"note-([0-9a-f]{32})\.md")
HIVE_COMMIT = re.compile(r"Hive review [0-9a-f]{32}-([0-9a-f]{32})(?: \(#[1-9][0-9]*\))?")


def _git(root: Path, *args: str) -> str:
    # Inherited GIT_DIR or GIT_WORK_TREE would make git read another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True, env=env).stdout.rstrip("\n")


def _history_problem(root: Path) -> str | None:
    """Why git history cannot show where cards came from, or None."""
    try:
        if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
            return "the corpus root is not a git repository root"
        if _git(root, "rev-parse", "--is-shallow-repository") != "false":
            return "the checkout is shallow; fetch the full history"
    except (OSError, subprocess.CalledProcessError):
        return "the corpus root is not a git repository root"
    return None


def _adding_subject(root: Path, rev: str, relative: str) -> str | None:
    """The subject of the most recent commit in rev that added the path, or None."""
    try:
        _git(root, "cat-file", "-e", f"{rev}:{relative}")
        return _git(root, "log", "--no-renames", "--diff-filter=A", "-n1", "--format=%s", rev,
                    "--", relative)
    except (OSError, subprocess.CalledProcessError):
        return None


def _frontmatter(path: Path) -> dict:
    """The metadata the server reads from a card; empty when it would read none."""
    try:
        return parse_frontmatter(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        return {}


def _titled(fm: dict) -> bool:
    return isinstance(fm.get("title"), str) and bool(fm["title"].strip())


@dataclass
class _Check:
    corpus: Corpus
    policy: Policy
    products: tuple[str, ...]
    clients: tuple[str, ...]
    rev: str
    history: str | None = None
    errors: list[str] = field(default_factory=list)
    with_memory: set[str] = field(default_factory=set)
    product_cards: int = 0
    client_cards: int = 0

    def fail(self, path: Path, problem: str) -> None:
        self.errors.append(f"{path.relative_to(self.corpus.root).as_posix()}: {problem}")

    def forbidden(self, path: Path, what: str) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        for label, pattern in self.policy.forbidden_text.compiled():
            for match in pattern.finditer(text):
                self.fail(path, f"{label} must stay out of {what}: {match.group(0)[:60]!r}")

    def product_card(self, path: Path) -> None:
        rules = self.policy.products
        self.product_cards += 1
        fm = _frontmatter(path)
        if not fm:
            self.fail(path, "missing or invalid frontmatter")
            return
        product = fm.get("product")
        if product not in self.products or product != path.relative_to(self.corpus.concepts).parts[0]:
            self.fail(path, "product facet must match its declared product directory")
        kind = fm.get("type")
        client_types = (*CLIENT_SCOPED_TYPES, *self.policy.clients.types)
        if "client" in fm or "customer" in fm or kind in client_types:
            self.fail(path, "client content does not belong under concepts/")
        if kind not in rules.types:
            self.fail(path, "unknown card type")
        if not _titled(fm):
            self.fail(path, "title is required")
        extra = rules.extra_statuses.get(product, []) if isinstance(product, str) else []
        if kind not in rules.statusless_types and fm.get("status") not in [*rules.statuses, *extra]:
            self.fail(path, "invalid or missing status")
        if kind in self.policy.forbidden_text.in_product_types:
            self.forbidden(path, f"{kind} cards")
        if kind in rules.no_client_names:
            text = path.read_text(encoding="utf-8", errors="replace")
            for client in self.clients:
                if re.search(rf"\b{re.escape(client)}\b", text, re.IGNORECASE):
                    self.fail(path, f"{kind} cards never name a client: {client!r}")

    def client_tree(self, base: Path) -> None:
        strict = self.policy.clients.strict_layout
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                if strict:
                    self.fail(child, "only client directories belong here")
                continue
            if child.name not in self.clients:
                self.fail(child, f"client is not declared in {PROFILE_FILENAME}")
                if strict:
                    continue
            if not strict:
                # The other folders of a client hold its tools and documents, which are not cards.
                for path in sorted((child / MEMORY).rglob("*.md")):
                    if path.name not in self.policy.cards.skip:
                        self.client_card(path, child.name)
                continue
            for path in sorted(each for each in child.rglob("*") if each.is_file()):
                if path.suffix != ".md":
                    self.fail(path, "only markdown cards belong here")
                    continue
                parts = path.relative_to(child).parts
                if len(parts) != 2 or parts[0] != MEMORY:
                    self.client_cards += 1
                    self.fail(path, f"client cards live only at <client>/{MEMORY}/<slug>.md")
                    continue
                self.client_card(path, child.name)

    def client_card(self, path: Path, client: str) -> None:
        rules = self.policy.clients
        self.client_cards += 1
        self.with_memory.add(client)
        fm = _frontmatter(path)
        if not fm:
            self.fail(path, "missing or invalid frontmatter")
            return
        if fm.get("type") not in rules.types:
            self.fail(path, f"client cards must be type {' or '.join(rules.types)}")
        if fm.get("client") != client:
            self.fail(path, f"client field must equal its directory {client!r}")
        if rules.require_product and fm.get("product") not in self.products:
            self.fail(path, "product facet must be one of the declared products")
        if not _titled(fm):
            self.fail(path, "title is required")
        if fm.get("status") not in rules.statuses:
            self.fail(path, "invalid or missing status")
        if rules.provenance:
            self.provenance(path, client, fm)
        if self.policy.forbidden_text.in_client_cards:
            self.forbidden(path, "client cards")

    def provenance(self, path: Path, client: str, fm: dict) -> None:
        route = self.policy.clients.provenance
        assert route is not None
        relative = path.relative_to(self.corpus.root).as_posix()
        commit = card = None
        subject = None
        if route.hive_review:
            subject = None if self.history else _adding_subject(self.corpus.root, self.rev, relative)
            commit = HIVE_COMMIT.fullmatch(subject or "")
            card = HIVE_CARD.fullmatch(path.name)
        # The Hive path or a Hive review subject selects the Hive route, which only a verified
        # Hive review satisfies. An approved note named in the card never applies to it.
        if commit or card:
            if self.history:
                reason = self.history
            elif subject is None:
                reason = f"the file is not committed in {self.rev}"
            elif not card:
                reason = "the file is not named note-<card id>.md"
            elif not commit or card[1] != commit[1]:
                reason = "the commit that added it is not this card's Hive review publication"
            else:
                return
            self.fail(path, "Hive review provenance needs this card's own note-<card id>.md "
                            f"publication ({reason})")
            return
        needs = []
        if route.approved_note:
            prefix = route.approved_note.replace("{client}", client)
            sources = fm.get("sources")
            for source in sources if isinstance(sources, list) else []:
                ref = source.get("ref") if isinstance(source, dict) else None
                if (isinstance(ref, str) and source.get("kind") == "approved-note"
                        and ref.startswith(prefix)
                        and NOTE_FILE.fullmatch(ref.removeprefix(prefix))):
                    return
            needs.append(f"an approved-note source {prefix}<YYYY-MM-DD>-<note id>.md")
        if route.hive_review:
            needs.append("a Hive review publication")
        self.fail(path, f"needs {' or '.join(needs)}")

    def run(self) -> None:
        corpus, policy = self.corpus, self.policy
        if not self.products:
            self.errors.append(f"{PROFILE_FILENAME} declares no product facets")
        provenance = policy.clients.provenance
        if provenance and provenance.hive_review:
            self.history = _history_problem(corpus.root)
        for path in sorted(corpus.concepts.rglob("*.md")):
            if path.name not in policy.cards.skip:
                self.product_card(path)
        if corpus.clients:
            self.client_tree(corpus.clients)
        elif (corpus.root / "clients").is_dir():
            self.errors.append("clients/ exists but the manifest maps no clients folder, so its "
                               "cards would be served unchecked")
        if self.client_cards and self.history:
            self.errors.append(f"git history is required to check card provenance: {self.history}")
        if policy.clients.require_memory:
            for client in self.clients:
                if client not in self.with_memory:
                    self.errors.append(f"{client}: declared client has no memory cards")
        if policy.cards.require == "product" and not self.product_cards:
            self.errors.append("no product cards found")
        if policy.cards.require == "any" and not (self.product_cards or self.client_cards):
            self.errors.append("no cards found")


def _profile(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The products and clients that the corpus declares."""
    path = root / PROFILE_FILENAME
    read_file(path)
    try:
        profile = load_profile(explicit=str(path))
    except (TypeError, ValueError, yaml.YAMLError) as error:
        refuse(path, str(error))
    if not all(CLIENT_NAME.fullmatch(name) for name in profile.clients):
        refuse(path, "clients must be a list of [a-z0-9-] names")
    return profile.card_products, profile.clients


def _citations(corpus: Corpus) -> int:
    argv = [str(corpus.concepts)]
    if corpus.clients:
        argv += ["--clients", str(corpus.clients)]
    # The citation lint refuses a --records folder that holds no record.
    if corpus.records and any(next(locations(root), None)
                              for root in record_roots(str(corpus.records))):
        argv += ["--records", str(corpus.records)]
    sys.stdout.flush()
    return citation_lint.main(argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus check",
        description="Check a corpus's boundaries, card fields, provenance and record citations "
                    "by its corpus-manifest.yaml, corpus-policy.yaml and corpus-profile.yaml.")
    parser.add_argument("--root", help=ROOT_HELP)
    parser.add_argument("--rev", default="HEAD",
                        help="commit whose history proves Hive review provenance (default HEAD)")
    args = parser.parse_args(argv)
    if not args.rev.strip() or args.rev.startswith("-"):
        parser.error("--rev must name a commit")
    corpus = open_corpus(corpus_root(args.root))
    policy = load_policy(corpus.root)
    products, clients = _profile(corpus.root)
    check = _Check(corpus, policy, products, clients, args.rev)
    check.run()
    for error in check.errors:
        print(f"FAIL: {error}", file=sys.stderr)
    print(f"corpus check: {check.product_cards} product cards, {check.client_cards} client cards, "
          f"{len(check.errors)} errors", flush=True)
    cited = 0
    if policy.cards.citations and (check.product_cards or check.client_cards):
        cited = _citations(corpus)
    return int(bool(check.errors or cited))
