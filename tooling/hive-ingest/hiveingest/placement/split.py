"""Source fan-in guard and deterministic hub-and-child sub-concept split planner.

Enforces a soft cap on substantive source documents per concept card (default 6, ignoring stub
records strictly under 400 frontmatter-stripped body bytes) and emits a deterministic Hub + Child
Sub-Concept Split Plan whenever a concept exceeds the cap.

The default zero-ML splitter builds transient in-RAM TF-IDF vectors (unigram + bigram, sublinear
TF, L2-normalized) and partitions them via recursive Ward (minimum-variance) bisection until every
child sub-concept holds at most ``max_docs`` substantive documents. A pluggable ``Embedder``
protocol allows future dense embedders to plug into the exact same split-plan contract.

Zero-embeddings invariant: all TF-IDF or embedder vectors exist solely in RAM during split
planning and are discarded immediately after partitioning; no vector is ever persisted to disk or
included in a split plan, card, or record.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

import yaml
from hivegen.links import LINK_KIND_SET
from hivegen.records import (
    DOC,
    TEXT,
    Library,
    RecordError,
    RecordId,
    Unresolved,
    Version,
    doc_body_bytes,
    parse_id,
    record_roots,
    strip_frontmatter,
)
from hivegen.records import MIN_SUBSTANTIVE_DOC_BYTES as _MIN_SUBSTANTIVE_DOC_BYTES

from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import DUPLICATE, NEW_CONCEPT
from hiveingest.names import shown
from hiveingest.placement import elements, state
from hiveingest.placement.corpus import (
    CLIENTS,
    MEMORY,
    SOURCES,
    Card,
    Corpus,
    PlacementError,
    Scope,
)

DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD = 6
MIN_SUBSTANTIVE_DOC_BYTES = _MIN_SUBSTANTIVE_DOC_BYTES

_SETTINGS = "placement.json"
_MAX_DOC_REPRESENTATION_CHARS = 2000
_MAX_SECTION_TITLES = 8
_MAX_TFIDF_FEATURES = 2048
_MAX_SLUG_CHARS = 40
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FRONT_MATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")

_STOPWORDS = frozenset({
    "about", "above", "after", "all", "also", "and", "any", "are", "been", "before",
    "being", "between", "both", "but", "can", "could", "did", "doc", "docs", "document",
    "documents", "does", "doing", "done", "during", "each", "etc", "every", "figure",
    "for", "from", "guide", "had", "has", "have", "here", "how", "into", "its", "just",
    "may", "might", "more", "most", "must", "not", "note", "notes", "one", "only",
    "onto", "other", "our", "out", "over", "page", "pages", "per", "row", "rows",
    "section", "sections", "see", "shall", "should", "some", "such", "table", "tables",
    "than", "that", "the", "their", "them", "then", "there", "these", "they", "this",
    "through", "two", "under", "upon", "use", "used", "using", "very", "via", "was",
    "well", "were", "what", "when", "where", "which", "while", "who", "why", "will",
    "with", "would", "you", "your",
})

_TROUBLESHOOTING_TERMS = frozenset({
    "debug", "debugging", "diagnostic", "diagnostics", "error", "errors",
    "failure", "failures", "troubleshoot", "troubleshooting",
})
_API_TERMS = frozenset({
    "api", "apis", "endpoint", "endpoints", "interface", "interfaces",
    "rest", "webhook", "webhooks",
})
_SCHEMA_TERMS = frozenset({
    "column", "columns", "database", "entity", "entities", "schema", "schemas", "tables",
})


@runtime_checkable
class Embedder(Protocol):
    """Pluggable document text embedder returning equal-length float vectors.

    Transient vectors exist only in RAM during split planning and are never written to disk.
    """

    def __call__(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


@dataclass(frozen=True)
class SourceDoc:
    """One document record evaluated for fan-in counting and sub-concept splitting."""

    record: str
    cite: str
    title: str = ""
    section_titles: tuple[str, ...] = ()
    body: str = ""
    body_bytes: int = 0
    stub: bool = False
    size_known: bool = True
    body_loader: Callable[[], str] | None = field(default=None, compare=False, repr=False)

    def text(self) -> str:
        """The body text, read from the record only when a split needs it."""
        if self.body or self.body_loader is None:
            return self.body
        return self.body_loader()

    def is_stub(self, *, min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES) -> bool:
        if self.stub:
            return True
        if not self.size_known:
            return False
        return self.body_bytes < min_substantive_bytes


@dataclass(frozen=True)
class ChildConcept:
    """One planned child sub-concept card (`<parent>--<slug>`)."""

    card: str
    slug: str
    title: str
    terms: tuple[str, ...]
    documents: tuple[str, ...]
    links: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "card": self.card,
            "slug": self.slug,
            "title": self.title,
            "terms": list(self.terms),
            "document_count": len(self.documents),
            "documents": list(self.documents),
            "links": [dict(link) for link in self.links],
        }


@dataclass(frozen=True)
class HubConcept:
    """The planned parent hub card pointing to each child sub-concept via typed `links:`."""

    card: str
    title: str
    overview_documents: tuple[str, ...]
    links: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "card": self.card,
            "title": self.title,
            "overview_documents": list(self.overview_documents),
            "links": [dict(link) for link in self.links],
        }


@dataclass(frozen=True)
class SplitPlan:
    """Plain, JSON/YAML-serializable Hub + Child Sub-Concept Split Plan (zero embeddings)."""

    card: str
    target: str
    max_docs: int
    min_substantive_bytes: int
    substantive_count: int
    stub_count: int
    fan_in_exceeded: bool
    method: str
    hub: HubConcept
    children: tuple[ChildConcept, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "card": self.card,
            "target": self.target,
            "max_docs": self.max_docs,
            "min_substantive_bytes": self.min_substantive_bytes,
            "substantive_count": self.substantive_count,
            "stub_count": self.stub_count,
            "fan_in_exceeded": self.fan_in_exceeded,
            "method": self.method,
            "hub": self.hub.to_dict(),
            "children": [child.to_dict() for child in self.children],
        }


def make_source_doc(
    record: str,
    *,
    cite: str | None = None,
    title: str = "",
    section_titles: Sequence[str] = (),
    body: str = "",
    body_bytes: int | None = None,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> SourceDoc:
    """Construct a `SourceDoc`, stripping leading YAML frontmatter before measuring body bytes."""
    stripped = strip_frontmatter(body)
    measured = len(stripped.encode("utf-8")) if body_bytes is None else body_bytes
    fallback_title = record.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").strip()
    return SourceDoc(
        record=record,
        cite=cite or f"{record}@v1",
        title=title.strip() or fallback_title,
        section_titles=tuple(s.strip() for s in section_titles if s and s.strip()),
        body=stripped,
        body_bytes=measured,
        stub=measured < min_substantive_bytes,
        size_known=True,
    )


def source_doc_from_version(
    version: Version,
    *,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> SourceDoc:
    """Build a `SourceDoc` from an on-disk `hivegen.records.Version`."""
    sections = tuple(
        str(section.get("title") or "").strip()
        for section in (version.listed("sections") if version.kind == DOC else ())
        if str(section.get("title") or "").strip()
    )
    raw_title = version.header.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        title = raw_title.strip()
    elif sections:
        title = sections[0]
    else:
        title = version.record.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ")

    size_known = True
    try:
        measured = doc_body_bytes(version)
    except (RecordError, OSError):
        measured = 0
        size_known = False

    def load_body() -> str:
        try:
            return version.body_text
        except (RecordError, OSError):
            return ""

    has_text = version.kind == DOC and version.location.path.with_name(TEXT).is_file()
    return SourceDoc(
        record=version.record,
        cite=version.cite,
        title=title,
        section_titles=sections,
        body_bytes=measured,
        stub=size_known and measured < min_substantive_bytes,
        size_known=size_known,
        body_loader=load_body if has_text else None,
    )


def document_representation(doc: SourceDoc) -> str:
    """Deterministic text representation (`title + top 8 sections + first 2,000 body chars`)."""
    parts: list[str] = []
    if doc.title.strip():
        parts.append(doc.title.strip())
    sections = [s.strip() for s in doc.section_titles[:_MAX_SECTION_TITLES] if s.strip()]
    if sections:
        parts.append(" | ".join(sections))
    body = strip_frontmatter(doc.text()).strip()
    if body:
        parts.append(body[:_MAX_DOC_REPRESENTATION_CHARS])
    if not parts:
        parts.append(doc.record.rsplit("/", 1)[-1].replace("-", " "))
    return "\n".join(parts)


# -- Pure-Python deterministic TF-IDF (unigram + bigram, sublinear TF, L2-normalized) ------------


def _tokenize(text: str) -> list[str]:
    normalized = text.casefold().replace("_", " ").replace("-", " ")
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(normalized):
        if raw in _STOPWORDS:
            continue
        if not any(ch.isalpha() for ch in raw):
            continue
        tokens.append(raw)
    return tokens


def _ngrams(tokens: Sequence[str]) -> list[str]:
    terms = list(tokens)
    for i in range(len(tokens) - 1):
        terms.append(f"{tokens[i]} {tokens[i + 1]}")
    return terms


def _tfidf_sparse(
    texts: Sequence[str],
    max_features: int,
) -> tuple[list[dict[int, float]], int]:
    """Sparse `{vocabulary position: weight}` TF-IDF vectors and the vocabulary size."""
    n_docs = len(texts)
    doc_counts: list[Counter[str]] = []
    df: Counter[str] = Counter()
    for text in texts:
        counts = Counter(_ngrams(_tokenize(text)))
        doc_counts.append(counts)
        for term in counts:
            df[term] += 1

    if not df:
        return [{} for _ in range(n_docs)], 1

    if max_features > 0 and len(df) > max_features:
        selected = sorted(df.items(), key=lambda pair: (-pair[1], pair[0]))[:max_features]
        vocab = sorted(term for term, _ in selected)
    else:
        vocab = sorted(df)
    index = {term: pos for pos, term in enumerate(vocab)}
    idf = [math.log((1.0 + n_docs) / (1.0 + df[term])) + 1.0 for term in vocab]

    vectors: list[dict[int, float]] = []
    for counts in doc_counts:
        weights: dict[int, float] = {}
        norm_sq = 0.0
        for term, tf in counts.items():
            pos = index.get(term)
            if pos is None:
                continue
            weight = (1.0 + math.log(tf)) * idf[pos]
            weights[pos] = weight
            norm_sq += weight * weight
        if norm_sq > 0.0:
            inv_norm = 1.0 / math.sqrt(norm_sq)
            weights = {pos: val * inv_norm for pos, val in weights.items()}
        vectors.append(weights)
    return vectors, len(vocab)


def tfidf_embed(
    texts: Sequence[str],
    *,
    max_features: int = _MAX_TFIDF_FEATURES,
) -> list[list[float]]:
    """Pure-Python deterministic TF-IDF (unigram + bigram, sublinear TF, L2-normalized).

    Conforms to the ``Embedder`` protocol as the dense form of the default splitter's vectors.
    All returned vectors are transient and kept in RAM only.
    """
    if not texts:
        return []
    sparse, dim = _tfidf_sparse(texts, max_features)
    dense: list[list[float]] = []
    for weights in sparse:
        row = [0.0] * dim
        for pos, weight in weights.items():
            row[pos] = weight
        dense.append(row)
    return dense


# -- Pure-Python deterministic recursive Ward (minimum-variance) bisection -----------------------


def _validate_vectors(
    raw_vectors: Sequence[Sequence[float]],
    expected_count: int,
) -> list[list[float]]:
    if len(raw_vectors) != expected_count:
        raise PlacementError(
            f"embedder returned {len(raw_vectors)} vector(s), expected {expected_count}"
        )
    vectors: list[list[float]] = []
    dim: int | None = None
    for idx, vec in enumerate(raw_vectors):
        converted = [float(x) for x in vec]
        if not converted:
            raise PlacementError(f"embedder returned an empty vector at index {idx}")
        if dim is None:
            dim = len(converted)
        elif len(converted) != dim:
            raise PlacementError(
                f"embedder returned inconsistent vector dimensions ({len(converted)} vs {dim})"
            )
        if not all(math.isfinite(x) for x in converted):
            raise PlacementError(f"embedder returned non-finite value(s) at index {idx}")
        vectors.append(converted)
    return vectors


def _dense_costs(vectors: Sequence[Sequence[float]]) -> list[list[float]]:
    """Ward merge cost of every pair of singletons: `0.5 * ||vi - vj||^2`, computed once."""
    n = len(vectors)
    costs = [[0.0] * n for _ in range(n)]
    for i in range(n):
        vi = vectors[i]
        for j in range(i + 1, n):
            cost = 0.5 * sum((x - y) * (x - y) for x, y in zip(vi, vectors[j], strict=True))
            costs[i][j] = costs[j][i] = cost
    return costs


def _sparse_costs(vectors: Sequence[Mapping[int, float]]) -> list[list[float]]:
    """The same costs for sparse vectors: `||a - b||^2 = |a|^2 + |b|^2 - 2 a.b`."""
    n = len(vectors)
    norms = [sum(w * w for w in vec.values()) for vec in vectors]
    costs = [[0.0] * n for _ in range(n)]
    for i in range(n):
        vi = vectors[i]
        for j in range(i + 1, n):
            vj = vectors[j]
            small, large = (vi, vj) if len(vi) <= len(vj) else (vj, vi)
            dot = sum(w * large[pos] for pos, w in small.items() if pos in large)
            cost = 0.5 * max(0.0, norms[i] + norms[j] - 2.0 * dot)
            costs[i][j] = costs[j][i] = cost
    return costs


def _ward_bisect_indices(
    indices: list[int],
    costs: Sequence[Sequence[float]],
) -> tuple[list[int], list[int]]:
    """Bisect `indices` (len >= 2) into two non-empty clusters via exact Ward linkage."""
    m = len(indices)
    if m == 2:
        a, b = sorted(indices)
        return [a], [b]

    clusters: dict[int, list[int]] = {pos: [idx] for pos, idx in enumerate(indices)}
    sizes: dict[int, int] = {pos: 1 for pos in range(m)}
    dist: dict[tuple[int, int], float] = {}
    max_dist = 0.0
    for i in range(m):
        row = costs[indices[i]]
        for j in range(i + 1, m):
            cost = row[indices[j]]
            dist[(i, j)] = cost
            max_dist = max(max_dist, cost)

    if max_dist <= 1e-12:
        ordered = sorted(indices)
        mid = m // 2
        return ordered[:mid], ordered[mid:]

    active = list(range(m))
    while len(active) > 2:
        # A pair whose cost rounds to the lowest key is within 1e-12 of the lowest raw cost.
        reach = min(dist.values()) + 2e-12
        best_pair: tuple[int, int] | None = None
        best_key: tuple[float, int, int] | None = None
        for pair, cost in dist.items():
            if cost > reach:
                continue
            key = (round(cost, 12), clusters[pair[0]][0], clusters[pair[1]][0])
            if best_key is None or key < best_key:
                best_key = key
                best_pair = pair
        assert best_pair is not None
        a, b = best_pair
        na, nb = sizes[a], sizes[b]
        dab = dist.pop((a, b))
        merged = sorted(clusters[a] + clusters.pop(b))
        del sizes[b]
        active.remove(b)

        # Lance-Williams exact recurrence for Ward linkage.
        for c in active:
            if c == a:
                continue
            nc = sizes[c]
            key_ac = (a, c) if a < c else (c, a)
            key_bc = (b, c) if b < c else (c, b)
            dac = dist[key_ac]
            dbc = dist.pop(key_bc)
            updated = ((na + nc) * dac + (nb + nc) * dbc - nc * dab) / (na + nb + nc)
            dist[key_ac] = max(0.0, updated)

        clusters[a] = merged
        sizes[a] = na + nb

    left, right = sorted(clusters.values(), key=lambda members: members[0])
    return left, right


def _ward_partition(costs: Sequence[Sequence[float]], max_cluster_size: int) -> list[list[int]]:
    """Recursive Ward bisection, run on an explicit stack so depth never reaches the call limit."""
    done: list[list[int]] = []
    pending = [list(range(len(costs)))]
    while pending:
        indices = pending.pop()
        if len(indices) <= max_cluster_size:
            done.append(sorted(indices))
            continue
        left, right = _ward_bisect_indices(indices, costs)
        pending.append(right)
        pending.append(left)
    return done


def recursive_ward_partition(
    vectors: Sequence[Sequence[float]],
    *,
    max_cluster_size: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
) -> list[list[int]]:
    """Partition `range(len(vectors))` via recursive Ward bisection with every cluster `<= max`."""
    if max_cluster_size < 1:
        raise PlacementError(f"max_docs must be at least 1, got {max_cluster_size}")
    n = len(vectors)
    if n == 0:
        return []
    return _ward_partition(_dense_costs(_validate_vectors(vectors, n)), max_cluster_size)


# -- Deterministic slugging, titles, and typed hub/child links -----------------------------------


def _slugify(parts: Sequence[str], *, max_chars: int = _MAX_SLUG_CHARS) -> str:
    joined = "-".join(parts).casefold()
    cleaned = _SLUG_STRIP_RE.sub("-", joined).strip("-")
    if len(cleaned) <= max_chars:
        return cleaned
    trimmed = cleaned[:max_chars].rstrip("-")
    if "-" in trimmed and cleaned[max_chars : max_chars + 1] not in ("", "-"):
        head = trimmed.rsplit("-", 1)[0]
        if head:
            return head
    return trimmed


def _parent_slug_tokens(parent_id: str) -> set[str]:
    tail = parent_id.rsplit("/", 1)[-1]
    return set(_tokenize(tail.replace("-", " ")))


def _distinctive_terms(
    clusters: Sequence[list[int]],
    docs: Sequence[SourceDoc],
    parent_tokens: set[str],
    *,
    max_terms: int = 3,
) -> list[tuple[str, ...]]:
    """Pick top distinctive unigram terms for each cluster deterministically."""
    doc_unigrams: list[set[str]] = []
    title_unigrams: list[set[str]] = []
    for doc in docs:
        doc_unigrams.append(set(_tokenize(document_representation(doc))))
        heading_text = f"{doc.title} {' '.join(doc.section_titles[:_MAX_SECTION_TITLES])}"
        title_unigrams.append(set(_tokenize(heading_text)))

    total_clusters = len(clusters)
    cluster_term_sets: list[Counter[str]] = []
    cluster_title_sets: list[Counter[str]] = []
    for cluster in clusters:
        c_all: Counter[str] = Counter()
        c_title: Counter[str] = Counter()
        for idx in cluster:
            c_all.update(doc_unigrams[idx])
            c_title.update(title_unigrams[idx])
        cluster_term_sets.append(c_all)
        cluster_title_sets.append(c_title)

    chosen_all: list[tuple[str, ...]] = []
    for c_idx, cluster in enumerate(clusters):
        c_size = len(cluster)
        other_docs = sum(len(cl) for j, cl in enumerate(clusters) if j != c_idx)
        scored: list[tuple[float, str]] = []
        for term, in_count in cluster_term_sets[c_idx].items():
            in_ratio = in_count / c_size
            title_ratio = cluster_title_sets[c_idx][term] / c_size
            if total_clusters > 1 and other_docs > 0:
                out_count = sum(
                    cluster_term_sets[j][term] for j in range(total_clusters) if j != c_idx
                )
                out_ratio = out_count / other_docs
            else:
                out_ratio = 0.0
            score = (in_ratio * (1.0 + 0.6 * title_ratio)) / (out_ratio + 0.25)
            if term in parent_tokens:
                score *= 0.55
            scored.append((round(score, 9), term))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        picked: list[str] = []
        for _, term in scored:
            if len(picked) >= max_terms:
                break
            picked.append(term)
        chosen_all.append(tuple(picked))
    return chosen_all


def _hub_link_kind(terms: Sequence[str]) -> str:
    """Select a valid closed-vocabulary `LINK_KINDS` kind for a hub-to-child link."""
    term_set = set(terms)
    if term_set & _TROUBLESHOOTING_TERMS:
        kind = "diagnosed_by"
    elif term_set & _API_TERMS:
        kind = "exposed_by"
    elif term_set & _SCHEMA_TERMS:
        kind = "stored_in"
    else:
        kind = "configured_by"
    assert kind in LINK_KIND_SET
    return kind


def _human_title(parent_id: str, parent_title: str | None) -> str:
    if parent_title and parent_title.strip():
        return parent_title.strip()
    return parent_id.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").strip().title()


# -- Core split planner --------------------------------------------------------------------------


def _deduplicate_docs(
    docs: Sequence[SourceDoc],
    *,
    min_substantive_bytes: int,
) -> tuple[list[SourceDoc], list[SourceDoc]]:
    """Deduplicate by base `record` id and partition into sorted `(substantive, stubs)`."""
    by_record: dict[str, SourceDoc] = {}
    for doc in docs:
        prev = by_record.get(doc.record)
        if prev is None:
            by_record[doc.record] = doc
            continue
        # Prefer substantive over stub, then larger body_bytes, then lexicographically later cite.
        prev_key = (not prev.is_stub(min_substantive_bytes=min_substantive_bytes),
                    prev.body_bytes, prev.cite)
        cand_key = (not doc.is_stub(min_substantive_bytes=min_substantive_bytes),
                    doc.body_bytes, doc.cite)
        if cand_key > prev_key:
            by_record[doc.record] = doc

    substantive: list[SourceDoc] = []
    stubs: list[SourceDoc] = []
    for doc in sorted(by_record.values(), key=lambda d: (d.record, d.cite)):
        if doc.is_stub(min_substantive_bytes=min_substantive_bytes):
            stubs.append(doc)
        else:
            substantive.append(doc)
    return substantive, stubs


def plan_split(
    parent_id: str,
    docs: Sequence[SourceDoc],
    *,
    max_docs: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
    embedder: Embedder | None = None,
    parent_title: str | None = None,
    target: str | None = None,
) -> SplitPlan:
    """Build a deterministic Hub + Child Sub-Concept Split Plan for `parent_id`.

    Stub documents strictly under `min_substantive_bytes` (default 400 bytes of frontmatter-stripped
    body) are excluded from the fan-in count and assigned to the hub card's `overview_documents`.
    When `len(substantive_docs) <= max_docs`, returns a plan with `fan_in_exceeded=False` and no
    children. When `len(substantive_docs) > max_docs`, partitions the substantive documents with
    recursive Ward bisection (using `embedder` if supplied, else pure-Python TF-IDF) so every child
    holds `<= max_docs` substantive documents. No embeddings are retained or written to disk.
    """
    if max_docs < 1:
        raise PlacementError(f"max_docs must be at least 1, got {max_docs}")
    if min_substantive_bytes < 0:
        raise PlacementError(
            f"min_substantive_bytes must be non-negative, got {min_substantive_bytes}"
        )

    substantive, stubs = _deduplicate_docs(docs, min_substantive_bytes=min_substantive_bytes)
    hub_title = _human_title(parent_id, parent_title)
    overview = tuple(doc.cite for doc in stubs)
    method = "tfidf_ward" if embedder is None else "embedder_ward"
    plan_target = target or parent_id

    if len(substantive) <= max_docs:
        return SplitPlan(
            card=parent_id,
            target=plan_target,
            max_docs=max_docs,
            min_substantive_bytes=min_substantive_bytes,
            substantive_count=len(substantive),
            stub_count=len(stubs),
            fan_in_exceeded=False,
            method=method,
            hub=HubConcept(card=parent_id, title=hub_title, overview_documents=overview, links=()),
            children=(),
        )

    # Transient vectors exist strictly inside this local scope and are never persisted.
    texts = [document_representation(doc) for doc in substantive]
    if embedder is None:
        costs = _sparse_costs(_tfidf_sparse(texts, _MAX_TFIDF_FEATURES)[0])
    else:
        costs = _dense_costs(_validate_vectors(embedder(texts), len(texts)))
    raw_clusters = _ward_partition(costs, max_docs)
    del costs

    ordered_clusters = sorted(
        raw_clusters,
        key=lambda members: (-len(members), substantive[members[0]].record),
    )
    parent_tokens = _parent_slug_tokens(parent_id)
    cluster_terms = _distinctive_terms(ordered_clusters, substantive, parent_tokens)

    used_slugs: dict[str, int] = {}
    children: list[ChildConcept] = []
    hub_links: list[dict[str, str]] = []
    for idx, (members, terms) in enumerate(zip(ordered_clusters, cluster_terms, strict=True), 1):
        base_slug = _slugify(terms[:2]) or f"part-{idx}"
        count = used_slugs.get(base_slug, 0) + 1
        used_slugs[base_slug] = count
        slug = base_slug if count == 1 else f"{base_slug}-{count}"
        child_id = f"{parent_id}--{slug}"
        label = " ".join(terms[:3]).title() if terms else f"Part {idx}"
        child_title = f"{hub_title}: {label}"
        child_docs = tuple(substantive[pos].cite for pos in members)
        children.append(
            ChildConcept(
                card=child_id,
                slug=slug,
                title=child_title,
                terms=terms,
                documents=child_docs,
                links=({"to": parent_id, "kind": "part_of"},),
            )
        )
        hub_links.append({"to": child_id, "kind": _hub_link_kind(terms)})

    return SplitPlan(
        card=parent_id,
        target=plan_target,
        max_docs=max_docs,
        min_substantive_bytes=min_substantive_bytes,
        substantive_count=len(substantive),
        stub_count=len(stubs),
        fan_in_exceeded=True,
        method=method,
        hub=HubConcept(
            card=parent_id,
            title=hub_title,
            overview_documents=overview,
            links=tuple(hub_links),
        ),
        children=tuple(children),
    )


# -- Record loading & fan-in evaluation over jobs and corpora ------------------------------------


def _resolve_doc_version(libraries: Sequence[Library], record_id: RecordId) -> Version | None:
    """Resolve `record_id` from the first library that holds it, or latest version of `record`."""
    for library in libraries:
        try:
            return library.find(record_id)
        except (Unresolved, RecordError, OSError):
            continue
    for library in libraries:
        try:
            versions = library.versions(record_id)
        except (RecordError, OSError):
            continue
        if versions:
            return versions[-1]
    return None


def _doc_from_id(
    libraries: Sequence[Library],
    record_id: RecordId,
    *,
    min_substantive_bytes: int,
) -> SourceDoc:
    version = _resolve_doc_version(libraries, record_id)
    if version is not None:
        try:
            return source_doc_from_version(version, min_substantive_bytes=min_substantive_bytes)
        except (RecordError, OSError):
            pass
    fallback_title = record_id.name.replace("-", " ").replace("_", " ").strip()
    return SourceDoc(
        record=record_id.record,
        cite=record_id.cite,
        title=fallback_title,
        section_titles=(),
        body="",
        body_bytes=0,
        stub=False,
        size_known=False,
    )


def _card_cited_doc_ids(front: Mapping[str, object]) -> list[RecordId]:
    sources = front.get("sources")
    if sources is None:
        return []
    items = sources if isinstance(sources, list) else [sources]
    found: list[RecordId] = []
    for item in items:
        raw = item.get("ref") if isinstance(item, Mapping) else item
        if not isinstance(raw, str):
            continue
        parsed = parse_id(raw.strip())
        if parsed is not None and parsed.kind == DOC:
            found.append(parsed)
    return found


def _read_card_front(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
        found = _FRONT_MATTER.match(text)
        front = yaml.load(found[1], Loader=_LOADER) if found else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return front if isinstance(front, dict) else {}


def _new_concept_parent_id(scope: Scope) -> str:
    if scope.client:
        return f"{CLIENTS}/{scope.name}/{MEMORY}/new-concept"
    return f"{scope.name}/new-concept"


def _collect_job_target_docs(
    job: Job,
    scope: Scope,
    libraries: Sequence[Library],
    *,
    cards_by_id: Mapping[str, Card] | None = None,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> list[tuple[str, str, str | None, list[SourceDoc]]]:
    """Collect `(target_key, parent_id, parent_title, docs)` for each settled target in `job`."""
    grouped: dict[str, list[RecordId]] = {}
    card_paths: dict[str, Path] = {}
    for decision in state.placements(job.decisions):
        chosen = state.target(decision)
        if chosen in (None, DUPLICATE):
            continue
        assert chosen is not None
        parsed = parse_id(decision.ref)
        if parsed is not None and parsed.kind == DOC:
            grouped.setdefault(chosen, []).append(parsed)
        if chosen != NEW_CONCEPT and chosen not in card_paths:
            card_meta = (decision.placement.get("cards") or {}).get(chosen)
            if isinstance(card_meta, Mapping) and isinstance(card_meta.get("path"), str):
                card_paths[chosen] = Path(card_meta["path"])

    targets: list[tuple[str, str, str | None, list[SourceDoc]]] = []
    for chosen in sorted(grouped):
        record_ids: list[RecordId] = list(grouped[chosen])
        parent_title: str | None = None
        if chosen == NEW_CONCEPT:
            parent_id = _new_concept_parent_id(scope)
            parent_title = "New Concept"
        else:
            parent_id = chosen
            if cards_by_id is not None and chosen in cards_by_id:
                card = cards_by_id[chosen]
                parent_title = card.title
                record_ids = [*_card_cited_doc_ids(card.front), *record_ids]
            elif chosen in card_paths and card_paths[chosen].is_file():
                front = _read_card_front(card_paths[chosen])
                raw_title = front.get("title")
                parent_title = str(raw_title).strip() if isinstance(raw_title, str) else None
                record_ids = [*_card_cited_doc_ids(front), *record_ids]
        docs = [
            _doc_from_id(libraries, rid, min_substantive_bytes=min_substantive_bytes)
            for rid in record_ids
        ]
        targets.append((chosen, parent_id, parent_title, docs))
    return targets


def evaluate_job_fan_in(
    job: Job,
    scope: Scope,
    libraries: Sequence[Library],
    *,
    cards_by_id: Mapping[str, Card] | None = None,
    max_docs: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
    embedder: Embedder | None = None,
) -> list[SplitPlan]:
    """Return deterministic Hub + Child `SplitPlan`s for every target in `job` exceeding `max_docs`."""
    plans: list[SplitPlan] = []
    for chosen, parent_id, parent_title, docs in _collect_job_target_docs(
        job, scope, libraries, cards_by_id=cards_by_id,
        min_substantive_bytes=min_substantive_bytes,
    ):
        plan = plan_split(
            parent_id,
            docs,
            max_docs=max_docs,
            min_substantive_bytes=min_substantive_bytes,
            embedder=embedder,
            parent_title=parent_title,
            target=chosen,
        )
        if plan.fan_in_exceeded:
            plans.append(plan)
    return plans


@dataclass(frozen=True)
class FanIn:
    """The fan-in status of a job: its split plans, or why the job could not be checked."""

    plans: tuple[SplitPlan, ...] = ()
    unchecked: str | None = None

    def report(self) -> dict[str, object]:
        if self.unchecked is not None:
            return {"fan_in_exceeded": None, "fan_in_unchecked": self.unchecked,
                    "split_plans": []}
        return {"fan_in_exceeded": bool(self.plans),
                "split_plans": [plan.to_dict() for plan in self.plans]}


def job_fan_in(
    store: JobStore,
    job: Job,
    *,
    max_docs: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
    embedder: Embedder | None = None,
) -> FanIn:
    """Evaluate fan-in for a job from its saved `placement.json` without scanning all corpus cards.

    A job whose saved corpus cannot be read is reported as unchecked, never as within the cap.
    """
    settled = [
        d for d in state.placements(job.decisions)
        if state.target(d) not in (None, DUPLICATE)
    ]
    if not settled:
        return FanIn()
    settings_path = store.directory / str(job.record["job"]) / _SETTINGS
    try:
        held = json.loads(settings_path.read_text(encoding="utf-8"))
        corpus_root = Path(str(held["corpus"])).expanduser().resolve()
        scope_name = str(held["scope"])
    except (OSError, ValueError, KeyError, TypeError):
        return FanIn(unchecked=f"the saved settings {_SETTINGS} of the job cannot be read")
    if not corpus_root.is_dir():
        return FanIn(unchecked=f"the corpus {shown(corpus_root)} of the job is not a directory")
    is_client = (corpus_root / CLIENTS / scope_name).is_dir()
    scope = Scope(scope_name, is_client)
    shared = corpus_root / SOURCES
    corpus_roots = record_roots(
        shared if shared.is_dir() else "",
        corpus_root / CLIENTS,
        scope.name if scope.client else None,
    )
    libraries = [elements.job_library(job.ledger_path.parent), Library(corpus_roots)]
    return FanIn(plans=tuple(evaluate_job_fan_in(
        job,
        scope,
        libraries,
        max_docs=max_docs,
        min_substantive_bytes=min_substantive_bytes,
        embedder=embedder,
    )))


def _scoped_cards(corpus: Corpus, scope_name: str | None) -> tuple[Scope | None, list[Card]]:
    if scope_name is None:
        return None, list(corpus.cards)
    chosen = corpus.scope(scope_name)
    return chosen, corpus.cards_of(chosen)


def _unique_docs_for_card(
    card: Card,
    libraries: Sequence[Library],
    extra_ids: Iterable[RecordId] = (),
    *,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> list[SourceDoc]:
    record_ids = [*_card_cited_doc_ids(card.front), *extra_ids]
    return [
        _doc_from_id(libraries, rid, min_substantive_bytes=min_substantive_bytes)
        for rid in record_ids
    ]


def plan_corpus_splits(
    corpus: str | Path,
    *,
    scope: str | None = None,
    store: JobStore | None = None,
    job_id: str | None = None,
    card: str | None = None,
    max_docs: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
    embedder: Embedder | None = None,
) -> dict[str, object]:
    """Plan deterministic Hub + Child splits for every over-cap card in a corpus (and optional job).

    Strictly read-only: writes nothing to disk and persists zero embeddings.
    """
    if max_docs < 1:
        raise PlacementError(f"max_docs must be at least 1, got {max_docs}")
    if min_substantive_bytes < 0:
        raise PlacementError(
            f"min_substantive_bytes must be non-negative, got {min_substantive_bytes}"
        )

    held = Corpus(str(corpus))
    job: Job | None = None
    job_scope: Scope | None = None
    if job_id is not None:
        if store is None:
            raise PlacementError("a job store is required when planning splits for a job")
        job = store.load(job_id)
        settings_path = store.directory / job_id / _SETTINGS
        if settings_path.is_file():
            try:
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise PlacementError(
                    f"the saved settings {_SETTINGS} of job {job_id} cannot be read: "
                    f"{type(error).__name__}"
                ) from error
            if not isinstance(saved, dict):
                raise PlacementError(
                    f"the saved settings {_SETTINGS} of job {job_id} are not an object"
                )
            if scope is None and isinstance(saved.get("scope"), str):
                scope = saved["scope"]
            job_scope = held.scope(str(saved["scope"])) if isinstance(saved.get("scope"), str) else None

    chosen_scope, cards = _scoped_cards(held, scope)
    if job_scope is not None and chosen_scope is not None and job_scope != chosen_scope:
        raise PlacementError(
            f"job {job_id} places in scope {job_scope.name!r}, not {chosen_scope.name!r}"
        )
    effective_scope = chosen_scope or job_scope

    job_doc_ids_by_target: dict[str, list[RecordId]] = {}
    job_lib: Library | None = None
    if job is not None:
        job_lib = elements.job_library(job.ledger_path.parent)
        for decision in state.placements(job.decisions):
            target = state.target(decision)
            if target in (None, DUPLICATE):
                continue
            assert target is not None
            parsed = parse_id(decision.ref)
            if parsed is not None and parsed.kind == DOC:
                job_doc_ids_by_target.setdefault(target, []).append(parsed)

    if card is not None:
        wanted = card.strip()
        if wanted == NEW_CONCEPT:
            cards = []
        else:
            matched = [c for c in cards if c.id == wanted]
            if not matched:
                raise PlacementError(
                    f"card {wanted!r} was not found in "
                    f"{'scope ' + repr(scope) if scope else 'the corpus'}"
                )
            cards = matched

    libraries_by_client: dict[str | None, list[Library]] = {}

    def libs_for(client: str | None) -> list[Library]:
        if client not in libraries_by_client:
            libs: list[Library] = []
            job_client = job_scope.name if job_scope and job_scope.client else None
            if job_lib is not None and (job_scope is None or client == job_client):
                libs.append(job_lib)
            libs.append(held.library(client))
            libraries_by_client[client] = libs
        return libraries_by_client[client]

    plans: list[SplitPlan] = []
    checked = 0
    for item in cards:
        checked += 1
        extra = job_doc_ids_by_target.get(item.id, ())
        docs = _unique_docs_for_card(
            item,
            libs_for(item.client),
            extra,
            min_substantive_bytes=min_substantive_bytes,
        )
        plan = plan_split(
            item.id,
            docs,
            max_docs=max_docs,
            min_substantive_bytes=min_substantive_bytes,
            embedder=embedder,
            parent_title=item.title,
            target=item.id,
        )
        if plan.fan_in_exceeded:
            plans.append(plan)

    # Also evaluate a job's `new concept` batch when present and requested/in-scope.
    if NEW_CONCEPT in job_doc_ids_by_target and (card is None or card.strip() == NEW_CONCEPT):
        checked += 1
        batch_scope = effective_scope or Scope("corpus", False)
        parent_id = _new_concept_parent_id(batch_scope)
        client_ctx = batch_scope.name if batch_scope.client else None
        docs = [
            _doc_from_id(libs_for(client_ctx), rid, min_substantive_bytes=min_substantive_bytes)
            for rid in job_doc_ids_by_target[NEW_CONCEPT]
        ]
        plan = plan_split(
            parent_id,
            docs,
            max_docs=max_docs,
            min_substantive_bytes=min_substantive_bytes,
            embedder=embedder,
            parent_title="New Concept",
            target=NEW_CONCEPT,
        )
        if plan.fan_in_exceeded:
            plans.append(plan)
    elif card is not None and card.strip() == NEW_CONCEPT:
        raise PlacementError(
            "card 'new concept' has no placed document records in this job"
        )

    return {
        "corpus": shown(held.root),
        "scope": scope,
        "job": job_id,
        "max_docs": max_docs,
        "min_substantive_bytes": min_substantive_bytes,
        "cards_checked": checked,
        "fan_in_exceeded_count": len(plans),
        "fan_in_exceeded": bool(plans),
        "plans": [plan.to_dict() for plan in plans],
    }
