from hive.gen.memory import memory_to_record, record_to_memory

REC = {
    "client": "alpha", "product": "widgets", "title": "Alpha second scan",
    "description": "alpha mod", "memory": "Alpha requires a second scan.",
    "context": "Applies to Alpha only.", "platform": "bench",
    "related": ["widgets/allocation-process"], "tags": ["alpha", "allocation"],
    "citations": ["alpha-enh.md"], "supersedes": [], "submitted_by": "u@x.dev",
    "status": "approved", "timestamp": "2026-07-12",
    "resource": "https://hive.example.com/card/clients/alpha/memory/alpha-second-scan",
}


def test_record_to_memory_frontmatter_and_body():
    card = record_to_memory(REC)
    assert card.startswith("---\n")
    assert "type: memory" in card
    assert "client: alpha" in card and "product: widgets" in card
    assert "## Memory\n\nAlpha requires a second scan." in card
    assert "## Context\n\nApplies to Alpha only." in card
    assert "kind: memory-source" in card and "ref: alpha-enh.md" in card


def test_round_trips_losslessly():
    rec = memory_to_record(record_to_memory(REC))
    for k in ("client", "product", "title", "memory", "context", "platform",
              "related", "tags", "supersedes", "submitted_by", "status"):
        assert rec[k] == REC[k], k
    assert rec["citations"] == ["alpha-enh.md"]


def test_optional_dates_round_trip_without_changing_older_cards():
    dated = {**REC, "since": "2026-10-09", "until": "2026-11-03"}
    with_dates = record_to_memory(dated)
    parsed = memory_to_record(with_dates)
    assert (parsed["since"], parsed["until"]) == ("2026-10-09", "2026-11-03")
    assert "since:" not in record_to_memory(REC)
    assert "until" not in memory_to_record(record_to_memory(REC))


def test_memory_to_record_tolerates_missing_body():
    rec = memory_to_record("---\ntype: memory\nclient: alpha\nproduct: widgets\ntitle: T\n---\n")
    assert rec["client"] == "alpha" and rec["memory"] == "" and rec["context"] == ""
