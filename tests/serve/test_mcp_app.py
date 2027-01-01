import anyio
from mcp.server.mcpserver.exceptions import ToolError

from hive.serve import ledger
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp


def _factory(ledger_dsn):
    return lambda: ledger.session(ledger_dsn)


def test_tools_registered_and_no_prompts(tmp_path, ledger_dsn):
    s = Settings(concepts_dir=str(tmp_path))
    mcp = build_mcp(s, _factory(ledger_dsn))
    tool_names = {t.name for t in anyio.run(mcp.list_tools)}
    assert {"list_concepts", "get_card", "resolve", "find_db_objects", "get_asset",
            "start_objective", "append_entry", "set_status", "record_quiz_result",
            "list_objectives", "get_objective",
            "remember", "recall", "forget", "promote"} <= tool_names
    assert anyio.run(mcp.list_prompts) == []   # personas ship as skills, not connector prompts


def test_tool_dispatch_increments_metric(tmp_path, ledger_dsn):
    # End-to-end: dispatching a tool through MCPServer's real call_tool path must run
    # the @track_tool wrapper (not just the standalone-decorator tests), so the
    # mcp_tool_calls_total counter moves for the dispatched tool name.
    from hive.serve import metrics
    s = Settings(concepts_dir=str(tmp_path), clients_dir=str(tmp_path))
    mcp = build_mcp(s, _factory(ledger_dsn))
    labels = {"tool": "list_concepts", "outcome": "ok"}
    before = metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", labels) or 0.0
    anyio.run(lambda: mcp.call_tool("list_concepts", {}))
    after = metrics.REGISTRY.get_sample_value("mcp_tool_calls_total", labels) or 0.0
    assert after == before + 1


def test_owner_from_ctx_defaults_without_request(tmp_path, ledger_dsn):
    from hive.serve.mcp_app import owner_from_ctx

    class _Req:
        request = None

    class _Ctx:
        request_context = _Req()

    s = Settings()
    assert owner_from_ctx(_Ctx(), s) == s.okf_default_owner


def test_list_concepts_tool_client_scoped(tmp_path, ledger_dsn):
    from hive.serve import tools
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "a.md").write_text("---\ntitle: A\ndescription: d\n---\n\nbody\n")
    (clients / "alpha" / "memory").mkdir(parents=True)
    (clients / "alpha" / "memory" / "m.md").write_text(
        "---\ntitle: M\ndescription: d\ntype: memory\nclient: alpha\n---\n\nmem\n")
    # exercise the underlying tool wiring the MCP closure calls (closures need a request ctx to invoke)
    assert {c["id"] for c in tools.list_concepts(concepts, clients, client=None)} == {"widgets/a"}
    assert {c["id"] for c in tools.list_concepts(concepts, clients, client="alpha")} == {
        "widgets/a", "clients/alpha/memory/m"}


# --------------------------------------------------------------------------
# An unset CONCEPTS_DIR is Path(""), which is Path("."), which exists. The
# catalogue was therefore built out of whatever markdown sat in the process
# working directory - in an engine checkout, this repository's own docs -
# and served as OKF concept cards. Refuse at startup, like LEDGER_DSN does.
# --------------------------------------------------------------------------

import pytest


def _decoy_working_directory(tmp_path, monkeypatch):
    """A working directory holding markdown that would pass for a card."""
    (tmp_path / "AGENTS.md").write_text(
        "---\ntitle: Engine notes\ndescription: not a card\n---\n\nengine prose\n")
    monkeypatch.chdir(tmp_path)


def test_mcp_door_refuses_an_unset_concepts_dir_instead_of_serving_the_working_directory(
        tmp_path, monkeypatch):
    _decoy_working_directory(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        build_mcp(Settings(concepts_dir=""), lambda: None)
    assert "CONCEPTS_DIR" in str(exc.value)


def test_mcp_door_refuses_a_concepts_dir_that_is_not_there(tmp_path, monkeypatch):
    _decoy_working_directory(tmp_path, monkeypatch)
    missing = tmp_path / "gone"

    with pytest.raises(SystemExit) as exc:
        build_mcp(Settings(concepts_dir=str(missing)), lambda: None)
    assert "CONCEPTS_DIR" in str(exc.value) and str(missing) in str(exc.value)


def test_rest_door_refuses_an_unset_concepts_dir(tmp_path, monkeypatch):
    from hive.serve.app import build_rest_router

    _decoy_working_directory(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        build_rest_router(Settings(concepts_dir=""))
    assert "CONCEPTS_DIR" in str(exc.value)


def _no_corpus_env(monkeypatch):
    """Every corpus setting genuinely absent, as an operator's first run has them."""
    import os

    for key in list(os.environ):
        if key.lower() in Settings.model_fields:
            monkeypatch.delenv(key, raising=False)


def test_a_genuinely_unset_concepts_dir_refuses_rather_than_walking_up_to_a_stray_tree(
        tmp_path, monkeypatch):
    """The class default, not an explicit empty string.

    The two tests above pass `concepts_dir=""` and so never reached the defect: the
    default was `../../concepts`, resolved against the **working directory**, so an
    unset CONCEPTS_DIR never arrived at `require_dir`'s unset branch at all. Wherever
    a `concepts/` tree happened to sit two levels up it was accepted and its markdown
    served as concept cards - reproduced as an arbitrary file answering `list_concepts`.
    A default that reads a directory nobody named is the failure the 2026-08-11 corpus
    split was audited against, and it cannot be spelled as a relative path.
    """
    (tmp_path / "concepts" / "decoy").mkdir(parents=True)
    (tmp_path / "concepts" / "decoy" / "not-a-card.md").write_text("# Just some notes\n")
    work = tmp_path / "work" / "sub"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)
    _no_corpus_env(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.concepts_dir == "", "CONCEPTS_DIR must have no default to resolve"
    with pytest.raises(SystemExit) as exc:
        build_mcp(settings, lambda: None)
    assert "CONCEPTS_DIR" in str(exc.value) and "not set" in str(exc.value)


def test_a_genuinely_unset_clients_dir_disables_client_memory_rather_than_reading_the_tree(
        tmp_path, monkeypatch):
    """CLIENTS_DIR is legitimately optional, so its fix is off - not a refusal.

    The relative default is wrong here for the same reason, and the right value is empty:
    `clients_base` already reads empty as off at every door.
    """
    from hive.serve.resolver import clients_base

    (tmp_path / "clients" / "acme" / "memory").mkdir(parents=True)
    (tmp_path / "clients" / "acme" / "memory" / "leak.md").write_text(
        "---\ntitle: Someone else's memory\ndescription: not ours\ntype: memory\n---\n\nbody\n")
    concepts = tmp_path / "concepts"
    concepts.mkdir()
    work = tmp_path / "work" / "sub"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)
    _no_corpus_env(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.clients_dir == "", "CLIENTS_DIR must have no default to resolve"
    assert clients_base(settings.clients_dir) is None
    # And it is still a working server: optional means optional.
    assert build_mcp(Settings(_env_file=None, concepts_dir=str(concepts)), lambda: None)


@pytest.mark.parametrize("given", ["gone", "a-file"])
def test_mcp_door_refuses_a_clients_dir_that_is_not_a_directory(given, tmp_path):
    """Bug: the server started without client memory, and searches missed client cards silently."""
    (tmp_path / "concepts").mkdir()
    (tmp_path / "a-file").write_text("")
    clients = tmp_path / given

    with pytest.raises(SystemExit) as exc:
        build_mcp(Settings(concepts_dir=str(tmp_path / "concepts"), clients_dir=str(clients)),
                  lambda: None)
    assert f"CLIENTS_DIR={clients} is not a directory" in str(exc.value)


def _two_client_world(tmp_path):
    """Concepts plus two clients, each with memory and issue history."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "allocation-process.md").write_text(
        "---\ntitle: Allocation Process\ndescription: how allocation assigns inventory\n---\n\nbody\n")
    for name in ("alpha", "acme"):
        (clients / name / "memory").mkdir(parents=True)
        (clients / name / "memory" / "second-scan.md").write_text(
            f"---\ntitle: {name} second scan\ndescription: an extra allocation scan step\n"
            "type: memory\nstatus: approved\n---\n\nmem\n")
        (clients / name / "issues").mkdir()
        (clients / name / "issues" / "allocation.md").write_text(
            "---\ntitle: Allocation incident\ndescription: allocation scan failed\n"
            "type: issue\nstatus: approved\n---\n\nincident\n")
    return concepts, clients


def test_find_concepts_tool_searches_only_selected_client_notes(tmp_path):
    """Dispatch through MCPServer's real call_tool path."""
    concepts, clients = _two_client_world(tmp_path)
    s = Settings(concepts_dir=str(concepts), clients_dir=str(clients))

    def no_ledger():
        raise AssertionError("Retrieval must not access the ledger")

    mcp = build_mcp(s, no_ledger)

    def search(**kwargs):
        structured = anyio.run(
            lambda: mcp.call_tool("find_concepts", {"query": "allocation scan", **kwargs})).structured_content
        return {h["id"] for h in structured["result"]}

    assert search(client="alpha") == {"widgets/allocation-process", "clients/alpha/memory/second-scan",
                                      "clients/alpha/issues/allocation"}
    assert search() == {"widgets/allocation-process"}
    assert search(client="acme") == {"widgets/allocation-process", "clients/acme/memory/second-scan",
                                     "clients/acme/issues/allocation"}


def test_find_concepts_tool_replays_replacement_and_retirement_by_day(tmp_path):
    concepts, clients = _two_client_world(tmp_path)
    for path, frontmatter in {
        "alpha/memory/back-door": "status: superseded\nsince: 2025-03-01\nuntil: 2025-03-10",
        "alpha/issues/side-gate": "status: retired\nsince: '2025-03-10'\nuntil: '2025-03-20'\n"
                                  "supersedes: [clients/alpha/memory/back-door]",
        "alpha/memory/front-door": 'status: approved\nsince: 2025-03-22\nuntil: ""',
        "acme/issues/loading-dock": "status: approved\nsince: 2025-03-01\nclient: alpha",
    }.items():
        (clients / f"{path}.md").write_text(f"---\ntitle: Sextant delivery\n{frontmatter}\n---\nBody.\n")
    mcp = build_mcp(Settings(_env_file=None, tool_profile="retrieval", typesafe_api_key="",
                             concepts_dir=str(concepts), clients_dir=str(clients)), lambda: None)

    def search(**kwargs):
        structured = anyio.run(lambda: mcp.call_tool("find_concepts", {"query": "sextant", **kwargs})).structured_content
        return [(hit["id"], hit["since"], hit["until"], hit["status"])
                for hit in structured["result"]]

    old = ("clients/alpha/memory/back-door", "2025-03-01", "2025-03-10", "superseded")
    replacement = ("clients/alpha/issues/side-gate", "2025-03-10", "2025-03-20", "retired")
    current = ("clients/alpha/memory/front-door", "2025-03-22", None, "approved")
    assert search(client="alpha") == [current]
    for day, expected in [
        ("2025-02-28", []), ("2025-03-01", [old]), ("2025-03-09", [old]),
        ("2025-03-10", [replacement]), ("2025-03-19", [replacement]),
        ("2025-03-20", []), ("2025-03-22", [current]),
    ]:
        assert search(client="alpha", as_of=day) == expected
    assert search(as_of="2025-03-15") == []
    assert search(client="acme", as_of="2025-03-15") == [
        ("clients/acme/issues/loading-dock", "2025-03-01", None, "approved")]
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        search(client="alpha", as_of="2025-02-30")


def test_slow_mcp_tool_runs_off_event_loop_without_blocking_healthz_or_other_tools(
    tmp_path, monkeypatch
):
    import threading

    import httpx

    from hive.serve import tools as hs_tools
    from hive.serve.server import build_http_app

    concepts = tmp_path / "concepts"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "a.md").write_text(
        "---\ntitle: Alpha Widget\ndescription: widget notes\n---\n\nbody\n"
    )

    started = threading.Event()
    release = threading.Event()
    tool_thread_id: list[int] = []
    real_find = hs_tools.find_concepts

    def slow_find(*args, **kwargs):
        tool_thread_id.append(threading.get_ident())
        started.set()
        assert release.wait(timeout=5.0), "test timed out waiting to release slow tool"
        return real_find(*args, **kwargs)

    monkeypatch.setattr(hs_tools, "find_concepts", slow_find)

    settings = Settings(
        _env_file=None,
        tool_profile="retrieval",
        concepts_dir=str(concepts),
        clients_dir="",
    )
    mcp = build_mcp(settings, None)
    http_app = build_http_app(settings)

    async def exercise():
        loop_thread = threading.get_ident()
        slow_result: list = []
        fast_tool_result: list = []
        health_status: list[int] = []

        async def run_slow():
            payload = (await mcp.call_tool("find_concepts", {"query": "alpha"})).structured_content
            slow_result.append(payload["result"])

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http_app),
                base_url="http://testserver",
            ) as client,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(run_slow)
            # Wait off-loop until the slow tool has entered its blocking section.
            assert await anyio.to_thread.run_sync(started.wait, 5.0)
            # While the slow tool is blocked, both /healthz and another MCP tool answer.
            resp = await client.get("/healthz")
            health_status.append(resp.status_code)
            assert resp.json() == {"ok": True}
            listed = (await mcp.call_tool("list_concepts", {})).structured_content
            fast_tool_result.append(listed["result"])
            release.set()

        assert tool_thread_id and tool_thread_id[0] != loop_thread
        assert health_status == [200]
        assert [c["id"] for c in fast_tool_result[0]] == ["widgets/a"]
        assert [c["id"] for c in slow_result[0]] == ["widgets/a"]

    anyio.run(exercise)


def _write_minimal_doc_record(root, namespace: str, name: str, version: str, body: str) -> str:
    import yaml

    rec_id = f"{namespace}/doc/{name}"
    cite = f"{rec_id}@{version}"
    rec_dir = root / "documents" / name / version
    rec_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "document-record",
        "id": rec_id,
        "version": version,
        "cite": cite,
        "source": {"files": [f"{name}.md"]},
        "sections": [
            {"id": "overview", "cite": f"{cite}#overview", "number": "1",
             "title": "Overview", "level": 1, "parent": None},
        ],
        "tables": [],
        "figures": [],
    }
    (rec_dir / "record.yaml").write_text(yaml.safe_dump(header, sort_keys=False), encoding="utf-8")
    (rec_dir / "text.md").write_text(
        f"---\ntype: document\nid: {rec_id}\nversion: {version}\n---\n\n"
        f"## 1 Overview {{#overview}}\n\n{body}\n",
        encoding="utf-8",
    )
    (rec_dir / "rows.jsonl").write_text("", encoding="utf-8")
    (rec_dir / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite


def test_startup_does_not_wait_for_warm_thread_and_healthz_responds(tmp_path, monkeypatch):
    import threading

    import httpx
    from prometheus_client import CollectorRegistry

    from hive.serve import dbobjects, mcp_app, metrics, records, resolver
    from hive.serve.server import build_http_app

    resolver._INDEX_CACHE.clear()
    records.clear_cache()

    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    records_root = tmp_path / "records"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "a.md").write_text(
        "---\ntitle: Alpha Widget\ndescription: widget notes\n---\n\nbody\n"
    )
    (clients / "alpha" / "memory").mkdir(parents=True)
    (clients / "alpha" / "memory" / "note.md").write_text(
        "---\ntitle: Alpha Note\ndescription: client note\n---\n\nbody\n"
    )
    _write_minimal_doc_record(
        records_root / "widgets", "widgets", "guide", "v1", "Shared guide text."
    )

    warm_entered = threading.Event()
    release_warm = threading.Event()
    real_load_uncached = resolver._load_index_uncached

    def blocked_load(*args, **kwargs):
        warm_entered.set()
        assert release_warm.wait(timeout=10.0), "test timed out waiting to release warm thread"
        return real_load_uncached(*args, **kwargs)

    spawned: list[threading.Thread] = []
    real_warm_indexes = mcp_app._warm_indexes
    real_db_warm = dbobjects.warm

    def track_warm_indexes(*args, **kwargs):
        t = real_warm_indexes(*args, **kwargs)
        spawned.append(t)
        return t

    def track_db_warm(*args, **kwargs):
        t = real_db_warm(*args, **kwargs)
        spawned.append(t)
        return t

    # Use a fresh Prometheus registry so build_http_app genuinely registers ContentCollector.
    monkeypatch.setattr(metrics, "REGISTRY", CollectorRegistry())
    monkeypatch.setattr(resolver, "_load_index_uncached", blocked_load)
    monkeypatch.setattr(mcp_app, "_warm_indexes", track_warm_indexes)
    monkeypatch.setattr(dbobjects, "warm", track_db_warm)

    settings = Settings(
        _env_file=None,
        tool_profile="retrieval",
        typesafe_api_key="",
        concepts_dir=str(concepts),
        clients_dir=str(clients),
        records_dir=str(records_root),
    )

    try:
        http_app = build_http_app(settings)
        assert not release_warm.is_set()
        assert warm_entered.wait(timeout=5.0), "warm thread did not start"
        index_threads = [t for t in spawned if t.name == "indexes-warm"]
        assert len(index_threads) == 1
        assert index_threads[0].daemon is True
        assert index_threads[0].is_alive()

        async def probe_healthz():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http_app),
                base_url="http://testserver",
            ) as client:
                return await client.get("/healthz")

        resp = anyio.run(probe_healthz)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert index_threads[0].is_alive()
    finally:
        release_warm.set()
        for t in spawned:
            t.join(timeout=10.0)


def test_failing_startup_warm_logs_and_does_not_raise(tmp_path, monkeypatch, caplog):
    import logging
    import threading

    from hive.serve import dbobjects, mcp_app, records, resolver

    concepts = tmp_path / "concepts"
    records_root = tmp_path / "records"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "a.md").write_text("---\ntitle: A\ndescription: d\n---\n\nbody\n")
    _write_minimal_doc_record(
        records_root / "widgets", "widgets", "guide", "v1", "Shared guide text."
    )

    records_warm_attempts: list[object] = []

    def fail_concept_index(*args, **kwargs):
        raise RuntimeError("concept index boom")

    def fail_shared_records(rdir):
        records_warm_attempts.append(rdir)
        raise RuntimeError("shared records boom")

    spawned: list[threading.Thread] = []
    real_warm_indexes = mcp_app._warm_indexes
    real_db_warm = dbobjects.warm

    def track_warm_indexes(*args, **kwargs):
        t = real_warm_indexes(*args, **kwargs)
        spawned.append(t)
        return t

    def track_db_warm(*args, **kwargs):
        t = real_db_warm(*args, **kwargs)
        spawned.append(t)
        return t

    thread_exceptions: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", thread_exceptions.append)
    monkeypatch.setattr(resolver, "load_index", fail_concept_index)
    monkeypatch.setattr(records, "warm_shared", fail_shared_records)
    monkeypatch.setattr(mcp_app, "_warm_indexes", track_warm_indexes)
    monkeypatch.setattr(dbobjects, "warm", track_db_warm)

    settings = Settings(
        _env_file=None,
        tool_profile="retrieval",
        typesafe_api_key="",
        concepts_dir=str(concepts),
        clients_dir="",
        records_dir=str(records_root),
    )

    with caplog.at_level(logging.ERROR, logger="hive.serve.mcp_app"):
        mcp = build_mcp(settings, None)
        assert mcp is not None
        for t in spawned:
            t.join(timeout=10.0)

    assert not thread_exceptions
    assert records_warm_attempts == [str(records_root)]
    assert "could not pre-build the concept index" in caplog.text
    assert "could not pre-build the shared record index" in caplog.text


def test_search_after_startup_warm_reuses_cached_index_and_shared_records(tmp_path, monkeypatch):
    import threading

    from hive.serve import dbobjects, mcp_app, records, resolver

    resolver._INDEX_CACHE.clear()
    records.clear_cache()

    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    records_root = tmp_path / "records"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "replen.md").write_text(
        "---\ntitle: Replenishment\ndescription: wave replenishment rules\nproduct: widgets\n---\n\nbody\n"
    )
    (clients / "alpha" / "memory").mkdir(parents=True)
    (clients / "alpha" / "memory" / "note.md").write_text(
        "---\ntitle: Alpha Custom Rule\ndescription: alpha bespoke replenishment override\n"
        "type: memory\nstatus: approved\nproduct: widgets\n---\n\nalpha note body\n"
    )
    shared_cite = _write_minimal_doc_record(
        records_root / "widgets", "widgets", "guide", "v1",
        "SharedGuideTerm describes shared warehouse workflow."
    )
    client_cite = _write_minimal_doc_record(
        clients / "alpha", "alpha", "client-guide", "v1",
        "ClientOnlyGuideTerm describes client bespoke workflow."
    )

    concept_builds = 0
    record_builds = 0
    real_load_uncached = resolver._load_index_uncached
    real_records_build = records._build

    def count_concept_builds(*args, **kwargs):
        nonlocal concept_builds
        concept_builds += 1
        return real_load_uncached(*args, **kwargs)

    def count_record_builds(*args, **kwargs):
        nonlocal record_builds
        record_builds += 1
        return real_records_build(*args, **kwargs)

    spawned: list[threading.Thread] = []
    real_warm_indexes = mcp_app._warm_indexes
    real_db_warm = dbobjects.warm

    def track_warm_indexes(*args, **kwargs):
        t = real_warm_indexes(*args, **kwargs)
        spawned.append(t)
        return t

    def track_db_warm(*args, **kwargs):
        t = real_db_warm(*args, **kwargs)
        spawned.append(t)
        return t

    monkeypatch.setattr(resolver, "_load_index_uncached", count_concept_builds)
    monkeypatch.setattr(records, "_build", count_record_builds)
    monkeypatch.setattr(mcp_app, "_warm_indexes", track_warm_indexes)
    monkeypatch.setattr(dbobjects, "warm", track_db_warm)

    settings = Settings(
        _env_file=None,
        tool_profile="retrieval",
        typesafe_api_key="",
        concepts_dir=str(concepts),
        clients_dir=str(clients),
        records_dir=str(records_root),
    )
    mcp = build_mcp(settings, None)
    for t in spawned:
        t.join(timeout=10.0)

    # Warm built the concept index once and the shared record manifest once, and never warmed
    # any client-scoped record manifest.
    assert concept_builds == 1
    assert record_builds == 1
    assert records._cache
    for cache_key in records._cache:
        assert all(root_client is None for _, root_client in cache_key), (
            f"client-scoped record manifest must not be warmed: {cache_key}"
        )

    # Searches after the warm reuse the cached concept index (both no-client and client-scoped).
    shared_concepts = anyio.run(
        lambda: mcp.call_tool("find_concepts", {"query": "wave replenishment"})
    ).structured_content
    assert any(h["id"] == "widgets/replen" for h in shared_concepts["result"])
    assert concept_builds == 1

    client_concepts = anyio.run(
        lambda: mcp.call_tool("find_concepts", {"query": "alpha bespoke override", "client": "alpha"})
    ).structured_content
    assert any(h["id"] == "clients/alpha/memory/note" for h in client_concepts["result"])
    assert concept_builds == 1

    # Shared record search reuses the warmed shared manifest without rebuilding.
    shared_records = anyio.run(
        lambda: mcp.call_tool("find_records", {"query": "SharedGuideTerm"})
    ).structured_content
    assert any(h["id"].startswith(shared_cite) for h in shared_records["result"])
    assert record_builds == 1

    # Client-scoped record search builds on demand because client manifests are not warmed.
    client_records = anyio.run(
        lambda: mcp.call_tool("find_records", {"query": "ClientOnlyGuideTerm", "client": "alpha"})
    ).structured_content
    assert any(h["id"].startswith(client_cite) for h in client_records["result"])
    assert record_builds == 2
