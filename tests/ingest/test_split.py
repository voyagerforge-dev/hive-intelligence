"""Source fan-in cap and deterministic hub-and-child sub-concept split planner tests.

All documents, cards, and identifiers here are synthetic; no real corpus or network is used.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
import yaml

from hive.gen.links import validate_link_entries
from hive.gen.records import strip_frontmatter
from hive.ingest.cli import main
from hive.ingest.jobs import JobStore
from hive.ingest.placement import split
from hive.ingest.placement.changes import pending_changes, write_changes
from hive.ingest.placement.corpus import PlacementError
from hive.ingest.placement.place import place_record
from tests.ingest import builders as b
from tests.ingest import corpusbuild as c
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_server import drive


def make_source_doc(
    record: str,
    *,
    cite: str | None = None,
    title: str = "",
    section_titles: tuple[str, ...] = (),
    body: str = "",
) -> split.SourceDoc:
    """A `SourceDoc` whose text is held in memory, measured after frontmatter is stripped."""
    stripped = strip_frontmatter(body)
    return split.SourceDoc(
        record=record,
        cite=cite or f"{record}@v1",
        title=title.strip() or record.rsplit("/", 1)[-1].replace("-", " "),
        section_titles=section_titles,
        body_bytes=len(stripped.encode("utf-8")),
        body_loader=lambda: stripped,
    )


def _substantive_body(topic: str, keywords: list[str]) -> str:
    joined = " ".join(keywords)
    return (
        f"Technical guide for {topic}. Focus areas include {joined}. "
        f"Configuration rules, parameter defaults, retry behavior, and operational caveats for "
        f"{joined} are documented in full detail so each source remains well above four hundred "
        f"UTF-8 bytes after frontmatter stripping. "
    ) * 3


def _synthetic_topics() -> list[split.SourceDoc]:
    """Fifteen substantive docs spanning three clearly separated synthetic topics."""
    groups = [
        ("billing", ["invoice", "ledger", "billing", "settlement", "taxation"]),
        ("alerting", ["webhook", "escalation", "paging", "alerting", "incident"]),
        ("caching", ["eviction", "ttl", "cache", "shard", "invalidation"]),
    ]
    docs: list[split.SourceDoc] = []
    for group_name, kws in groups:
        for i in range(5):
            rec = f"widgets/doc/{group_name}-spec-{i + 1:02d}"
            docs.append(
                make_source_doc(
                    rec,
                    cite=f"{rec}@v1",
                    title=f"{group_name.title()} Specification {i + 1}",
                    section_titles=(f"{kws[0].title()} Rules", f"{kws[1].title()} Flow"),
                    body=_substantive_body(f"{group_name} module {i + 1}", kws),
                )
            )
    return docs


def _write_doc_record(
    root: Path,
    record: str,
    version: str,
    title: str,
    body: str,
    *,
    text_bytes_header: bool = True,
    frontmatter_padding: int = 0,
) -> str:
    """Write a synthetic document record under `root/documents/<name>/<version>/`.

    Without the `text_bytes` header, the size of the body is measured from `text.md` itself.
    """
    cite = f"{record}@{version}"
    name = record.rsplit("/", 1)[-1]
    folder = root / "documents" / name / version
    folder.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "document-record",
        "id": record,
        "version": version,
        "cite": cite,
        "source": {"files": [f"{name}.md"], "sha256": "0" * 64},
        "extracted": "2026-01-01T00:00:00+00:00",
        "sections": [
            {"id": "overview", "cite": f"{cite}#overview", "number": "1", "title": title,
             "level": 1, "parent": None},
        ],
        "tables": [],
        "figures": [],
    }
    if text_bytes_header:
        header["text_bytes"] = len(body.encode("utf-8"))
    front = yaml.safe_dump({
        "type": "document", "id": record, "version": version,
        **{f"meta_{i}": "x" * 40 for i in range(frontmatter_padding)},
    })
    (folder / "record.yaml").write_text(yaml.safe_dump(header, sort_keys=False), encoding="utf-8")
    (folder / "text.md").write_text(
        f"---\n{front}---\n\n## 1 {title} {{#overview}}\n\n{body}\n",
        encoding="utf-8",
    )
    (folder / "rows.jsonl").write_text("", encoding="utf-8")
    (folder / "ledger.jsonl").write_text(
        json.dumps({"id": f"{cite}#overview", "kind": "section", "state": "recorded"}) + "\n",
        encoding="utf-8",
    )
    return cite


def _has_float_list(obj: object) -> bool:
    """True when a decoded JSON value holds a list of floats, the shape of a persisted vector."""
    if isinstance(obj, list):
        if obj and all(isinstance(x, float) for x in obj):
            return True
        return any(_has_float_list(x) for x in obj)
    if isinstance(obj, dict):
        return any(_has_float_list(v) for v in obj.values())
    return False


def _job_files(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*")) if path.is_file()
    }


# -- Stub exclusion & fan-in thresholds ----------------------------------------------------------


def test_stub_documents_under_400_bytes_are_excluded_even_with_large_frontmatter(tmp_path):
    root = tmp_path / "corpus"
    cap = split.DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD
    guides = [
        _write_doc_record(
            root / "sources" / "widgets", f"widgets/doc/guide-{i}", "v1", f"Guide {i}",
            _substantive_body(f"guide {i}", ["routing", "dispatch", "lane"]),
        )
        for i in range(cap)
    ]
    stub = _write_doc_record(
        root / "sources" / "widgets", "widgets/doc/toc-index", "v1", "Contents",
        "Short TOC stub only.", text_bytes_header=False, frontmatter_padding=15,
    )
    stub_text = (root / "sources" / "widgets" / "documents" / "toc-index" / "v1" / "text.md")
    assert len(stub_text.read_bytes()) > 400
    c.card(root, "widgets/within", "Concept card.", title="Within", product="widgets",
           sources=[{"kind": "record", "ref": cite} for cite in [*guides, stub]])
    extra = _write_doc_record(
        root / "sources" / "widgets", "widgets/doc/guide-extra", "v1", "Guide extra",
        _substantive_body("guide extra", ["routing", "dispatch", "lane"]),
    )
    c.card(root, "widgets/seven", "Concept card.", title="Seven", product="widgets",
           sources=[{"kind": "record", "ref": cite} for cite in [*guides, extra, stub]])

    within = split.plan_corpus_splits(root, scope="widgets", card="widgets/within")
    seven = split.plan_corpus_splits(root, scope="widgets", card="widgets/seven")

    assert within["fan_in_exceeded"] is False
    assert seven["fan_in_exceeded"] is True
    (plan,) = seven["plans"]
    assert plan["substantive_count"] == cap + 1
    assert plan["stub_count"] == 1
    assert plan["hub"]["overview_documents"] == [stub]


def test_stub_routing_counts_only_documents_under_the_cap_threshold():
    substantive = [
        make_source_doc(
            f"widgets/doc/guide-{i}",
            body=_substantive_body(f"guide {i}", ["routing", "dispatch", "lane"]),
        )
        for i in range(split.DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD)
    ]
    extra_stubs = [
        make_source_doc(f"widgets/doc/stub-{i}", body="Index page.")
        for i in range(6)
    ]

    plan = split.plan_split("widgets/routing", [*substantive, *extra_stubs])

    assert plan.fan_in_exceeded is False
    assert plan.substantive_count == 6
    assert plan.stub_count == 6
    assert plan.children == ()
    assert len(plan.hub.overview_documents) == 6


def test_over_cap_emits_hub_and_child_split_plan_with_every_child_within_cap():
    docs = _synthetic_topics()
    stubs = [
        make_source_doc("widgets/doc/overview-index", body="Table of contents."),
    ]
    plan = split.plan_split(
        "widgets/platform-operations",
        [*docs, *stubs],
        parent_title="Platform Operations",
    )

    assert plan.fan_in_exceeded is True
    assert plan.method == "tfidf_ward"
    assert plan.substantive_count == 15
    assert plan.stub_count == 1
    assert plan.hub.card == "widgets/platform-operations"
    assert plan.hub.overview_documents == ("widgets/doc/overview-index@v1",)
    assert len(plan.children) >= 3

    seen_docs: list[str] = []
    seen_slugs: set[str] = set()
    for child in plan.children:
        assert child.card.startswith("widgets/platform-operations--")
        assert child.slug not in seen_slugs
        seen_slugs.add(child.slug)
        assert 1 <= len(child.documents) <= split.DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD
        assert child.links == ({"to": "widgets/platform-operations", "kind": "part_of"},)
        _, child_errors = validate_link_entries(list(child.links))
        assert child_errors == []
        seen_docs.extend(child.documents)

    # Complete, disjoint partition of all substantive documents.
    assert sorted(seen_docs) == sorted(d.cite for d in docs)

    # The hub names every child in its legacy `related:` list and invents no typed link kind.
    assert list(plan.hub.related) == [child.card for child in plan.children]
    assert "links" not in plan.hub.to_dict()
    assert plan.hub.to_dict()["related"] == [child.card for child in plan.children]

    # Topic cohesion: each of the 3 distinct topics stays grouped together cleanly.
    topic_sets = [
        {doc.split("/")[-1].split("-")[0] for doc in child.documents}
        for child in plan.children
    ]
    assert all(len(topics) == 1 for topics in topic_sets)


def test_split_planner_is_deterministic_across_runs_and_input_permutations():
    docs = _synthetic_topics()
    baseline = split.plan_split("widgets/platform", docs).to_dict()

    for seed in (1, 7, 42):
        shuffled = list(docs)
        random.Random(seed).shuffle(shuffled)
        again = split.plan_split("widgets/platform", shuffled).to_dict()
        assert again == baseline


def test_pluggable_embedder_seam_drives_ward_partitioning():
    docs = [
        make_source_doc(
            f"widgets/doc/item-{i:02d}",
            body=_substantive_body(f"generic item {i}", ["alpha", "common", "shared"]),
        )
        for i in range(10)
    ]
    calls: list[list[str]] = []

    def fake_embedder(texts):
        calls.append(list(texts))
        # First 5 docs near (1, 0), next 5 docs near (0, 1).
        return [[1.0, 0.01 * i] if i < 5 else [0.01 * (i - 5), 1.0] for i in range(len(texts))]

    assert isinstance(fake_embedder, split.Embedder)
    plan = split.plan_split("widgets/items", docs, embedder=fake_embedder)

    assert len(calls) == 1
    assert len(calls[0]) == 10
    assert plan.fan_in_exceeded is True
    assert plan.method == "embedder_ward"
    assert len(plan.children) == 2
    groups = sorted(sorted(child.documents) for child in plan.children)
    assert groups == [
        [f"widgets/doc/item-{i:02d}@v1" for i in range(5)],
        [f"widgets/doc/item-{i:02d}@v1" for i in range(5, 10)],
    ]


@pytest.mark.parametrize("bad_vectors", [
    [[1.0, 0.0]],  # wrong count
    [[1.0, 0.0], [1.0]],  # mismatched dims (checked when len matches)
    [[float("nan"), 0.0]] * 7,  # non-finite
    [[]] * 7,  # empty vector
])
def test_malformed_embedder_output_is_refused(bad_vectors):
    docs = [
        make_source_doc(
            f"widgets/doc/d-{i}", body=_substantive_body(f"d-{i}", ["token", "sample"]),
        )
        for i in range(7)
    ]
    vectors = (
        [[1.0, 0.0], [1.0], *([[1.0, 0.0]] * 5)]
        if len(bad_vectors) == 2 else bad_vectors
    )
    with pytest.raises(PlacementError, match="embedder"):
        split.plan_split("widgets/bad", docs, embedder=lambda _: vectors)


def test_degenerate_identical_documents_still_partition_within_cap():
    docs = [
        make_source_doc(
            f"widgets/doc/same-{i:02d}",
            title="Identical",
            body=_substantive_body("identical", ["same", "text"]),
        )
        for i in range(13)
    ]
    plan = split.plan_split("widgets/identical", docs)

    assert plan.fan_in_exceeded is True
    assert all(1 <= len(child.documents) <= 6 for child in plan.children)
    assert sum(len(child.documents) for child in plan.children) == 13


def test_zero_embeddings_are_serialized_or_written_to_disk(tmp_path):
    root = tmp_path / "corpus"
    cites = []
    for idx, doc in enumerate(_synthetic_topics()[:9]):
        cites.append(_write_doc_record(root / "sources" / "widgets", doc.record, "v1",
                                       doc.title, doc.text()))
    c.card(
        root,
        "widgets/platform-ops",
        "Flat concept card citing nine substantive docs.",
        title="Platform Ops",
        product="widgets",
        sources=[{"kind": "record", "ref": cite} for cite in cites],
    )
    before = c.snapshot(root)

    result = split.plan_corpus_splits(root, scope="widgets")

    # Corpus on disk is byte-for-byte untouched (zero embeddings or sidecars written).
    assert c.snapshot(root) == before
    plans_json = json.dumps(result["plans"])
    assert "embedding" not in plans_json.casefold()
    assert "vector" not in plans_json.casefold()
    assert result["fan_in_exceeded"] is True
    assert result["fan_in_exceeded_count"] == 1
    (plan,) = result["plans"]
    assert all(child["document_count"] <= 6 for child in plan["children"])
    assert not _has_float_list(result)


def test_multiple_elements_from_same_document_count_as_one_source_document(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    # One document with 10 rows in a single table -> still 1 source document, well under cap 6.
    rows = [
        [f"Entry {i}", f"QUEUE_{i}", f"MSG_{i}", f"Svc{i}", "None"]
        for i in range(10)
    ]
    job = c.table_record(store, tmp_path / "in", rows)
    jev = b.FakeJev(lambda _: (c.VENDOR_CARD, 0.99))

    summary = place_record(store, job, str(root), "acme", [f"{c.DOCUMENT}#t1"], jev)

    assert summary["elements"] == 10
    assert summary["fan_in_exceeded"] is False
    assert summary["split_plans"] == []


def test_plan_splits_enforces_client_isolation_and_scope_consistency(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    # Put 7 stub records under client acme's folder: a shared card must NEVER resolve them,
    # so a shared card citing client record ids falls back cleanly without reading client text.
    client_cites = [
        _write_doc_record(
            root / "clients" / "acme",
            f"acme/doc/private-{i}",
            "v1.0",
            f"Private {i}",
            "Tiny client-only stub.",
        )
        for i in range(7)
    ]
    c.card(
        root,
        "gear/shared-card",
        "Shared product card.",
        title="Shared Card",
        product="gear",
        sources=[{"kind": "record", "ref": cite} for cite in client_cites],
    )

    # Under client acme, the same 7 records resolve as stubs (<400 B) and do NOT exceed cap.
    c.card(
        root,
        "clients/acme/memory/m99-stubs",
        "Client card citing 7 stubs.",
        title="Client Stubs",
        client="acme",
        product="gear",
        sources=[{"kind": "record", "ref": cite} for cite in client_cites],
    )
    client_plan = split.plan_corpus_splits(
        root, scope="acme", card="clients/acme/memory/m99-stubs",
    )
    assert client_plan["fan_in_exceeded"] is False

    # Under product scope `gear`, client records are NOT readable, so client text is never read.
    shared_plan = split.plan_corpus_splits(root, scope="gear", card="gear/shared-card")
    assert shared_plan["fan_in_exceeded"] is True
    assert "Tiny client-only stub" not in json.dumps(shared_plan)

    # Mixing a client-scoped job with a product scope is refused.
    job = c.table_record(store, tmp_path / "in", [c.VENDOR])
    place_record(store, job, str(root), "acme", [c.row(1)], b.FakeJev(lambda _: (c.VENDOR_CARD, 0.99)))
    with pytest.raises(PlacementError, match="scope"):
        split.plan_corpus_splits(root, scope="gear", store=store, job_id=job)


# -- Placement, changes, CLI, and MCP integration ------------------------------------------------


def _build_multi_doc_job(
    store: JobStore,
    folder: Path,
    doc_specs: list[tuple[str, str, list[str]]],
    *,
    namespace: str = "acme",
) -> tuple[str, list[str]]:
    """Extract multiple synthetic document records in one job and return `(job_id, section_ids)`."""
    from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
    from hive.ingest.document.extract import extract_documents
    from hive.ingest.scan import scan_folder

    folder.mkdir(parents=True, exist_ok=True)
    by_bytes: dict[bytes, dict] = {}
    section_ids: list[str] = []
    for slug, heading, paragraphs in doc_specs:
        doc = Doc()
        doc.page(1)
        doc.heading(heading, page=1)
        for para in paragraphs:
            doc.text(para, page=1)
        pdf = b.titled_pdf(folder / f"{slug} v1.0.pdf", heading).read_bytes()
        by_bytes[pdf] = doc.json()
        anchor = heading.casefold().replace(" ", "-")
        section_ids.append(f"{namespace}/doc/{slug}@v1.0#{anchor}")
    with serving(FakeServe(lambda data: by_bytes[data], pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        summary = extract_documents(store, job, reader, namespace=namespace)
    assert summary["failed"]["count"] == 0, summary["failed"]
    return job, section_ids


def test_placement_and_changes_surface_fan_in_exceeded_for_an_existing_concept_card(
    tmp_path,
):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")

    # Seed existing vendor card with 5 substantive docs already cited on disk.
    existing_cites = [
        _write_doc_record(
            root / "clients" / "acme",
            f"acme/doc/billing-existing-{i}",
            "v1.0",
            f"Billing Existing {i}",
            _substantive_body(f"billing existing {i}", ["invoice", "billing", "ledger"]),
        )
        for i in range(5)
    ]
    _vendor_concept(root, existing_cites)

    # Create a job with 2 new substantive docs (pushing existing card to 7 > 6) + 2 stubs.
    specs = [
        ("alerting-new-1", "Alerting One",
         [_substantive_body("alerting 1", ["webhook", "alerting", "incident", "VENDORS_IN_Q"])]),
        ("alerting-new-2", "Alerting Two",
         [_substantive_body("alerting 2", ["webhook", "paging", "escalation", "VENDORS_IN_Q"])]),
        ("stub-note-1", "Stub One", ["Tiny stub under 400 bytes for VENDORS_IN_Q."]),
        ("stub-note-2", "Stub Two", ["Another tiny stub for VENDORS_IN_Q."]),
    ]
    job, section_ids = _build_multi_doc_job(store, tmp_path / "in", specs)
    jev = b.FakeJev(lambda _: (CONCEPT_CARD, 0.99))
    files_before = _job_files(store.directory / job)

    # First place only 1 substantive doc + both stubs -> 5 + 1 = 6 substantive (within cap!).
    within = place_record(
        store, job, str(root), "acme", [section_ids[0], section_ids[2], section_ids[3]], jev,
    )
    assert within["fan_in_exceeded"] is False
    assert within["split_plans"] == []
    assert pending_changes(store, job)["fan_in_exceeded"] is False

    # Now place the 2nd substantive doc -> 5 + 2 = 7 > 6 -> fan_in_exceeded + split plan!
    over = place_record(store, job, str(root), "acme", [section_ids[1]], jev)
    assert over["fan_in_exceeded"] is True
    assert over["fan_in_cap"] == 6
    assert len(over["split_plans"]) == 1
    plan = over["split_plans"][0]
    assert plan["card"] == CONCEPT_CARD
    assert plan["substantive_count"] == 7
    assert plan["stub_count"] == 2
    assert len(plan["hub"]["overview_documents"]) == 2
    assert all(1 <= ch["document_count"] <= 6 for ch in plan["children"])

    # `pending_changes` automatically includes the split plan and marks affected items.
    waiting = pending_changes(store, job, limit=10)
    assert waiting["fan_in_exceeded"] is True
    assert len(waiting["split_plans"]) == 1
    assert all(item["fan_in_exceeded"] is True for item in waiting["changes"])
    assert all(item["split_required"] is True for item in waiting["changes"])

    # `write_changes` also preserves the fan_in_exceeded signal and writes zero embeddings.
    written = write_changes(
        store,
        job,
        [{
            "id": waiting["changes"][0]["id"],
            "change": "extend",
            "text": "Adds alerting details.",
            "reason": "records new webhook behavior",
        }],
    )
    assert written["fan_in_exceeded"] is True
    assert len(written["split_plans"]) == 1
    files_after = _job_files(store.directory / job)
    created = set(files_after) - set(files_before)
    assert created <= {"decisions.jsonl", "placements.jsonl", "placement.json"}, created
    for name, text in files_after.items():
        if name.endswith(".jsonl"):
            assert not any(_has_float_list(json.loads(line)) for line in text.splitlines()), name
        elif name.endswith(".json"):
            assert not _has_float_list(json.loads(text)), name


CONCEPT_CARD = "clients/acme/memory/m09-vendor-concept"


def _vendor_concept(root: Path, cites: list[str], *, card_type: str = "concept") -> None:
    c.card(
        root,
        CONCEPT_CARD,
        "Vendor master data goes to queue VENDORS_IN_Q and calls StoreVendorBatch.",
        title="Vendor interfaces",
        type=card_type,
        client="acme",
        product="gear",
        sources=[{"kind": "record", "ref": cite} for cite in cites],
    )


def _vendor_job(tmp_path, *, existing: int = 5, card_type: str = "concept"):
    """A job with two docs placed on a vendor card that already cites `existing` documents."""
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    cites = [
        _write_doc_record(
            root / "clients" / "acme",
            f"acme/doc/billing-existing-{i}",
            "v1.0",
            f"Billing Existing {i}",
            _substantive_body(f"billing existing {i}", ["invoice", "billing", "ledger"]),
        )
        for i in range(existing)
    ]
    _vendor_concept(root, cites, card_type=card_type)
    specs = [
        (f"alerting-new-{i}", f"Alerting {i}",
         [_substantive_body(f"alerting {i}", ["webhook", "alerting", "VENDORS_IN_Q"])])
        for i in (1, 2)
    ]
    job, section_ids = _build_multi_doc_job(store, tmp_path / "in", specs)
    place_record(store, job, str(root), "acme", section_ids,
                 b.FakeJev(lambda _: (CONCEPT_CARD, 0.99)))
    return store, root, job


def test_fan_in_survives_a_broken_cited_record(tmp_path):
    store, root, job = _vendor_job(tmp_path)
    broken = root / "clients" / "acme" / "documents" / "billing-existing-0" / "v1.0" / "record.yaml"
    broken.write_text("id: [unterminated\n", encoding="utf-8")

    waiting = pending_changes(store, job, limit=10)

    assert waiting["fan_in_exceeded"] is True
    (plan,) = waiting["split_plans"]
    assert plan["substantive_count"] == 7
    written = write_changes(store, job, [{
        "id": waiting["changes"][0]["id"],
        "change": "extend",
        "text": "Adds alerting details.",
        "reason": "records new webhook behavior",
    }])
    assert written["written"] == 1
    assert written["fan_in_exceeded"] is True


@pytest.mark.parametrize("damage", ["corpus-removed", "settings-unreadable", "settings-removed"])
def test_unreadable_saved_corpus_is_reported_as_unchecked_not_within_cap(tmp_path, damage):
    import shutil

    store, root, job = _vendor_job(tmp_path)
    if damage == "corpus-removed":
        shutil.rmtree(root)
    elif damage == "settings-unreadable":
        (store.directory / job / "placement.json").write_text("{not json", encoding="utf-8")
    else:
        (store.directory / job / "placement.json").unlink()

    waiting = pending_changes(store, job, limit=10)

    assert waiting["fan_in_exceeded"] is None
    assert waiting["split_plans"] == []
    assert waiting["fan_in_unchecked"]


@pytest.mark.parametrize("held", ["{not json", "[1, 2]"])
def test_plan_splits_refuses_unreadable_saved_job_settings(tmp_path, capsys, held):
    store, root, job = _vendor_job(tmp_path)
    (store.directory / job / "placement.json").write_text(held, encoding="utf-8")

    with pytest.raises(PlacementError, match="placement.json"):
        split.plan_corpus_splits(root, store=store, job_id=job)

    code = main(["--jobs-dir", str(store.directory), "plan-splits", str(root), "--job", job])
    assert code != 0
    assert "placement.json" in capsys.readouterr().err


def test_credential_lines_of_a_body_never_reach_plan_labels():
    secret = "3fa8c9d2e4b7"
    docs = [
        make_source_doc(
            f"widgets/doc/billing-{i}",
            title=f"Billing {i}",
            body=_substantive_body(f"billing {i}", ["invoice", "ledger", "settlement"]),
        )
        for i in range(6)
    ]
    docs.append(
        make_source_doc(
            "widgets/doc/payment-gateway",
            title="Payment Gateway",
            body=f"api_key = {secret}\n" + _substantive_body("gateway", ["gateway", "payment"]),
        )
    )

    plan = split.plan_split("widgets/platform", docs)

    assert plan.fan_in_exceeded is True
    assert secret not in json.dumps(plan.to_dict())
    assert secret not in split.document_representation(docs[-1])


def test_plan_splits_refuses_a_job_placed_against_another_corpus(tmp_path):
    store, root, job = _vendor_job(tmp_path)
    other = c.corpus(tmp_path / "other")
    _vendor_concept(other, [])

    with pytest.raises(PlacementError, match="not"):
        split.plan_corpus_splits(other, store=store, job_id=job)

    assert split.plan_corpus_splits(root, store=store, job_id=job)["job"] == job


def test_credential_scan_is_bounded_by_the_representation_not_the_body(monkeypatch):
    calls: list[str] = []
    real = split.holds_credentials
    monkeypatch.setattr(
        split, "holds_credentials", lambda lines: calls.extend(lines) or real(lines)
    )
    line = "Retry behavior and queue defaults are documented here in detail."
    plain = make_source_doc("widgets/doc/huge", body="\n".join([line] * 50_000))
    tailed = make_source_doc(
        "widgets/doc/huge", body="\n".join([line] * 50_000 + ["api_key = 3fa8c9d2e4b7"])
    )

    first = split.document_representation(plain)
    scanned = len(calls)
    second = split.document_representation(tailed)

    assert first == second
    assert len(first) <= 2000 + len("huge\n")
    assert scanned < 200


def test_body_text_is_read_only_for_targets_over_the_cap(tmp_path, monkeypatch):
    from hive.gen.records import Version

    root = tmp_path / "corpus"
    docs = _synthetic_topics()
    cites = [
        _write_doc_record(root / "sources" / "widgets", d.record, "v1", d.title, d.text())
        for d in docs[:8]
    ]
    for name, held in (("widgets/small", cites[:3]), ("widgets/large", cites)):
        c.card(root, name, "Concept card.", title=name, product="widgets",
               sources=[{"kind": "record", "ref": cite} for cite in held])
    reads: list[str] = []
    monkeypatch.setattr(
        Version, "body_text", property(lambda self: reads.append(self.record) or "")
    )

    small = split.plan_corpus_splits(root, scope="widgets", card="widgets/small")
    assert small["fan_in_exceeded"] is False
    assert reads == []

    large = split.plan_corpus_splits(root, scope="widgets", card="widgets/large")
    assert large["fan_in_exceeded"] is True
    assert reads


def test_non_concept_cards_are_never_split(tmp_path):
    store, root, job = _vendor_job(tmp_path, card_type="memory")

    waiting = pending_changes(store, job, limit=10)

    assert waiting["fan_in_exceeded"] is False
    assert waiting["split_plans"] == []
    assert not any("split_required" in item for item in waiting["changes"])
    scoped = split.plan_corpus_splits(root, scope="acme", store=store, job_id=job)
    assert scoped["fan_in_exceeded"] is False
    assert scoped["cards_checked"] == 0
    with pytest.raises(PlacementError, match="concept card"):
        split.plan_corpus_splits(root, scope="acme", card=CONCEPT_CARD)


def test_new_concept_placements_are_not_grouped_into_a_split_plan(tmp_path):
    store = JobStore(tmp_path / "jobs")
    root = c.corpus(tmp_path / "corpus")
    specs = [
        (f"topic-{i}", f"Topic {i}",
         [_substantive_body(f"topic {i}", [f"unrelated{i}", "sharding", "partition"])])
        for i in range(8)
    ]
    job, section_ids = _build_multi_doc_job(store, tmp_path / "batch", specs)
    jev = b.FakeJev(lambda _: ("new concept", 0.99))

    summary = place_record(store, job, str(root), "acme", section_ids, jev)

    assert summary["fan_in_exceeded"] is False
    assert summary["split_plans"] == []
    assert pending_changes(store, job)["fan_in_exceeded"] is False
    with pytest.raises(PlacementError, match="not found"):
        split.plan_corpus_splits(root, store=store, job_id=job, card="new concept")


def test_cli_and_mcp_plan_splits_emit_json_and_refuse_bad_input(tmp_path, capsys):
    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    cites = [
        _write_doc_record(
            root / "sources" / "widgets",
            doc.record,
            "v1",
            doc.title,
            doc.text(),
        )
        for doc in _synthetic_topics()[:8]
    ]
    c.card(
        root,
        "widgets/mega-topic",
        "Concept citing eight substantive documents.",
        title="Mega Topic",
        product="widgets",
        sources=[{"kind": "record", "ref": cite} for cite in cites],
    )
    jobs = ["--jobs-dir", str(store.directory)]

    # CLI JSON output.
    assert main([*jobs, "plan-splits", str(root), "--scope", "widgets"]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["fan_in_exceeded"] is True
    assert len(cli_json["plans"]) == 1
    assert all(ch["document_count"] <= 6 for ch in cli_json["plans"][0]["children"])

    with pytest.raises(SystemExit):
        main([*jobs, "plan-splits", str(root), "--format", "yaml"])
    capsys.readouterr()

    # CLI refusals on bad corpus / bad max-docs.
    assert main([*jobs, "plan-splits", ""]) == 1
    assert "corpus" in capsys.readouterr().err
    assert main([*jobs, "plan-splits", str(root), "--max-docs", "0"]) == 1
    assert "max_docs" in capsys.readouterr().err

    # MCP `plan_splits` over stdio (absolute path succeeds, relative path refused).
    tools, (planned, relative) = drive(store.directory, [
        ("plan_splits", {"corpus": str(root), "scope": "widgets"}),
        ("plan_splits", {"corpus": "relative/corpus"}),
    ])
    assert "plan_splits" in tools
    assert planned == cli_json
    assert "absolute" in relative
