import json
from datetime import datetime
from pathlib import Path

import pytest

from hive.dbparse.run import RunError, main, run


def _write(p: Path, s: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s)


def test_end_to_end_emits_cards_manifest_and_counts_match(tmp_path):
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/SALES.sql",
        'CREATE TABLE "T" ("A" NUMBER(1,0), PRIMARY KEY ("A"));\n'
        "comment on table T is 'demo';\n",
    )
    _write(src / "DB2/DBScripts/Product/SALES.sql", 'CREATE TABLE "T" ("A" SMALLINT);\n')
    out = tmp_path / "out"
    rep = run(src, out)
    assert (out / "tables/T.md").exists() and (out / "manifest.jsonl").exists()
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1
    assert rep.unparsed == []
    record = json.loads((out / ".hive-schema.run.json").read_text())
    assert record["job"] == "database_schema" and record["schema_version"] == 1
    assert record["input"]["item_count"] == 2 and record["cards_written"] == 1
    assert record["outcome"] == "ok" and record["failures"] == {}
    assert datetime.fromisoformat(record["finished_at"]) >= datetime.fromisoformat(record["started_at"])


def test_unwritable_run_record_does_not_fail_the_job(tmp_path, caplog):
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/SALES.sql", 'CREATE TABLE "T" ("A" NUMBER(1,0));\n')
    out = tmp_path / "out"
    (out / ".hive-schema.run.json").mkdir(parents=True)
    rep = run(src, out)
    assert (out / "tables/T.md").exists() and rep.counts["table"]["emitted"] == 1
    assert "Could not write schema run record" in caplog.text


def test_gate_fails_on_unparsed_object(tmp_path):
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/BAD.sql", "CREATE TABLE (((( totally broken ;\n")
    _write(src / "Oracle/DBScripts/Product/OK.sql", "CREATE TABLE KIT (ID NUMBER);\n")
    with pytest.raises(RunError):
        run(src, tmp_path / "out")
    record = json.loads((tmp_path / "out" / ".hive-schema.run.json").read_text())
    assert record["input"]["item_count"] == 2 and record["cards_written"] == 1
    assert record["outcome"] == "failed" and record["failures"] == {"unparsed_ddl": 1}
    assert "totally broken" not in str(record)


def test_end_to_end_with_plsql_unit_both_dialects(tmp_path):
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/SHIP_CONFIRM.sql",
        "CREATE OR REPLACE PROCEDURE ship_confirm(p_id IN NUMBER) AS\n"
        "BEGIN\n"
        "  UPDATE shipment SET status = 'S' WHERE id = p_id;\n"
        "END;\n"
        "/\n",
    )
    _write(
        src / "DB2/DBScripts/Product/PLSQL_Objects/SHIP_CONFIRM.sql",
        "CREATE OR REPLACE PROCEDURE ship_confirm(p_id IN NUMBER) AS\n"
        "BEGIN\n"
        "  UPDATE shipment SET status = 'S' WHERE id = p_id;\n"
        "END;\n"
        "/\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 1
    card = (out / "plsql/ship_confirm.md").read_text()
    # sources: must point at the real per-object PLSQL_Objects file, not a
    # synthesized "<module>.sql" (module here would wrongly be "ship_confirm"
    # too, but the filename is uppercase -- proves the real path is threaded).
    assert "PLSQL_Objects/SHIP_CONFIRM.sql" in card


def test_skips_seed_archive_upgrade_createschema_directories(tmp_path):
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/SALES.sql", 'CREATE TABLE "T" ("A" NUMBER(1,0));\n')
    # a malformed statement tucked into a directory that must NEVER be walked
    _write(src / "Oracle/DBScripts/Product/Seed/SEED.sql", "CREATE TABLE (((( broken ;\n")
    _write(src / "Oracle/DBScripts/Product/Archive/OLD.sql", "CREATE TABLE (((( broken ;\n")
    _write(src / "Oracle/DBScripts/Product/Upgrade/PATCH.sql", "CREATE TABLE (((( broken ;\n")
    _write(src / "Oracle/DBScripts/Product/CreateSchema/SCHEMA.sql", "CREATE TABLE (((( broken ;\n")
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1


def test_gate_fails_on_malformed_plsql_unit(tmp_path):
    # A CREATE OR REPLACE unit with a typo'd kind keyword (PROCEEDURE) matches
    # no known PL/SQL kind, so parse_plsql captures no unit -- it must NOT be
    # dropped silently: the gate has to raise.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/BROKEN.sql",
        "CREATE OR REPLACE PROCEEDURE broken(p IN NUMBER) AS\nBEGIN\n  NULL;\nEND;\n/\n",
    )
    with pytest.raises(RunError):
        run(src, tmp_path / "out")


def test_differing_same_dialect_same_name_tables_dedup_and_log_not_fatal(tmp_path):
    # Two Oracle files defining CREATE TABLE T with DIFFERENT columns: at worst
    # we card one of two near-identical defs -- NOT the silent-drop-of-unique-
    # content the gate guards. So dedup (keep first), note it in conflicts.log,
    # and DO NOT raise.
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/AAA.sql", 'CREATE TABLE "T" ("A" NUMBER(1,0));\n')
    _write(src / "Oracle/DBScripts/Product/BBB.sql", 'CREATE TABLE "T" ("B" NUMBER(1,0));\n')
    out = tmp_path / "out"
    rep = run(src, out)  # must NOT raise
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1
    assert len(rep.duplicates) == 1 and "differs in columns/pk" in rep.duplicates[0]
    log = (out / "conflicts.log").read_text()
    assert "table T" in log and "differs in columns/pk" in log


def test_identical_same_dialect_same_name_tables_dedup_and_log_identical(tmp_path):
    # A shared table each module's deploy script re-declares identically
    # (same columns/pk; only tablespace differs, which the parser ignores):
    # deduped, logged as "identical", BOTH files listed as sources, no raise.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/BILLING.sql",
        'CREATE TABLE "SHARED" ("A" NUMBER(1,0), PRIMARY KEY ("A")) TABLESPACE BILLING_TS;\n',
    )
    _write(
        src / "Oracle/DBScripts/Product/CATALOG.sql",
        'CREATE TABLE "SHARED" ("A" NUMBER(1,0), PRIMARY KEY ("A")) TABLESPACE CATALOG_TS;\n',
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1
    assert len(rep.duplicates) == 1 and "identical" in rep.duplicates[0]
    assert "identical" in (out / "conflicts.log").read_text()
    card = (out / "tables/SHARED.md").read_text()
    assert "Product/BILLING.sql" in card and "Product/CATALOG.sql" in card


def test_differing_same_dialect_same_name_plsql_dedup_and_log_not_fatal(tmp_path):
    # Two procedures named the same in one dialect (NOT a package spec/body
    # pair) with DIFFERING bodies -- deduped + logged, NOT fatal.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/A.sql",
        "CREATE OR REPLACE PROCEDURE dup(p IN NUMBER) AS\nBEGIN\n  NULL;\nEND;\n/\n",
    )
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/B.sql",
        "CREATE OR REPLACE PROCEDURE dup(p IN NUMBER) AS\n"
        "BEGIN\n  UPDATE t SET x = 1;\nEND;\n/\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)  # must NOT raise
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 1
    assert len(rep.duplicates) == 1 and "differs in body" in rep.duplicates[0]
    assert "plsql dup" in (out / "conflicts.log").read_text()


def test_identical_same_dialect_same_name_plsql_dedup_and_log_identical(tmp_path):
    # Same procedure re-declared identically in two files of one dialect:
    # deduped, logged as "identical", no raise.
    src = tmp_path / "src"
    body = "CREATE OR REPLACE PROCEDURE dup(p IN NUMBER) AS\nBEGIN\n  NULL;\nEND;\n/\n"
    _write(src / "Oracle/DBScripts/Product/PLSQL_Objects/A.sql", body)
    _write(src / "Oracle/DBScripts/Product/PLSQL_Objects/B.sql", body)
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 1
    assert len(rep.duplicates) == 1 and "identical" in rep.duplicates[0]


def test_package_spec_and_body_across_files_is_not_a_duplicate(tmp_path):
    # A package spec + body (two same-name kind=package units in one dialect,
    # here even in separate files) is a LEGITIMATE merge -- NOT a duplicate,
    # no conflicts.log entry, and both files appear in the card's sources.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/ORDER_ALLOC_SPEC.sql",
        "CREATE OR REPLACE PACKAGE order_alloc AS\n"
        "  PROCEDURE allocate(p IN NUMBER);\n"
        "END order_alloc;\n/\n",
    )
    _write(
        src / "Oracle/DBScripts/Product/PLSQL_Objects/ORDER_ALLOC_BODY.sql",
        "CREATE OR REPLACE PACKAGE BODY order_alloc AS\n"
        "  PROCEDURE allocate(p IN NUMBER) IS\n  BEGIN\n    NULL;\n  END;\n"
        "END order_alloc;\n/\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.duplicates == []
    assert not (out / "conflicts.log").exists()
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 1
    card = (out / "plsql/order_alloc.md").read_text()
    assert "PLSQL_Objects/ORDER_ALLOC_SPEC.sql" in card
    assert "PLSQL_Objects/ORDER_ALLOC_BODY.sql" in card


def test_module_file_inline_triggers_and_views_are_carded(tmp_path):
    # A Product module file carries inline PL/SQL (triggers/views) alongside
    # its CREATE TABLEs. The runner must card the table AND each inline unit
    # (from the SAME file), with the module file as the unit's source.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/SALES.sql",
        'CREATE TABLE "T" ("A" NUMBER(1,0), PRIMARY KEY ("A"));\n'
        "\n"
        "CREATE OR REPLACE TRIGGER trg\n"
        "BEFORE INSERT ON T\n"
        "BEGIN\n"
        "  :NEW.A := 1;\n"
        "END;\n"
        "/\n"
        "\n"
        "CREATE OR REPLACE VIEW v AS SELECT A FROM T;\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    assert (out / "tables/T.md").exists()
    assert (out / "plsql/trg.md").exists()
    assert (out / "plsql/v.md").exists()
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 2
    # the trigger card carries the module file as source and its full body
    trg_card = (out / "plsql/trg.md").read_text()
    assert "Product/SALES.sql" in trg_card
    assert ":NEW.A := 1;" in trg_card


def test_limit_modules_caps_files_processed(tmp_path):
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/AAA.sql", 'CREATE TABLE "A1" ("A" NUMBER(1,0));\n')
    _write(src / "Oracle/DBScripts/Product/BBB.sql", 'CREATE TABLE "A2" ("A" NUMBER(1,0));\n')
    out = tmp_path / "out"
    rep = run(src, out, limit_modules=1)
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1


# --- Hardening: known-skip constructs must NOT trip the gate ---------------


def test_ctas_table_is_skipped_and_does_not_trip_the_gate(tmp_path):
    # A GTT written as CTAS (no column list). Alongside a normal table in the same
    # file, so we also confirm the real table still parses/emits fine.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/STAGE.sql",
        'CREATE TABLE "REAL_TABLE" ("A" NUMBER(1,0));\n'
        "CREATE GLOBAL TEMPORARY TABLE part_copy_gtt\n"
        "ON COMMIT DELETE ROWS\n"
        "AS SELECT * FROM part_copy;\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    assert rep.counts["table"]["parsed"] == rep.counts["table"]["emitted"] == 1
    assert (out / "tables/REAL_TABLE.md").exists()
    assert not (out / "tables/part_copy_gtt.md").exists()


def test_db2_variable_is_skipped_and_does_not_trip_the_gate(tmp_path):
    # `!`-terminated DB2 global VARIABLE declarations, alongside a procedure in
    # the same file.
    src = tmp_path / "src"
    _write(
        src / "DB2/DBScripts/Product/PLSQL_Objects/Global_Variables.sql",
        "CREATE OR REPLACE VARIABLE V_BUFFER_TEXT VARCHAR(32000)!\n"
        "CREATE OR REPLACE PROCEDURE real_proc(p IN NUMBER) AS\n"
        "BEGIN\n"
        "  NULL;\n"
        "END;\n"
        "/\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    assert rep.counts["plsql"]["parsed"] == rep.counts["plsql"]["emitted"] == 1
    assert (out / "plsql/real_proc.md").exists()


def test_walks_seed_product_catalogs_module_from_folder(tmp_path):
    # Regression: base-schema tables are defined under
    # DBScripts/Seed/Product/<module>/ -- a tree the runner used to skip
    # entirely. It must now walk those catalog files, deriving `module` from the
    # folder, while the per-table INSERT seed-data files (no DDL) are ignored,
    # not carded, not a gate fail.
    src = tmp_path / "src"
    _write(src / "Oracle/DBScripts/Product/SALES.sql", 'CREATE TABLE "TMP_X" ("A" NUMBER(1,0));\n')
    _write(
        src / "Oracle/DBScripts/Seed/Product/BASE/BASE_Tables.sql",
        "CREATE TABLE ITEM_EVENT\n"
        " ( EVENT_KIND VARCHAR2(3) NOT NULL ENABLE,\n"
        "   EVENT_SEQ NUMBER(9,0) DEFAULT 0 NOT NULL ENABLE,\n"
        "   CONSTRAINT PK_ITEM_EVENT PRIMARY KEY (EVENT_KIND, EVENT_SEQ) );\n",
    )
    # per-table INSERT seed-data (no CREATE TABLE) -- must be skipped
    _write(
        src / "Oracle/DBScripts/Seed/Product/REF/COLOR_CODE.sql",
        "INSERT INTO COLOR_CODE (ID, NAME) VALUES (1, 'X');\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    card = (out / "tables/ITEM_EVENT.md").read_text()
    assert "module: BASE" in card
    assert "Oracle/DBScripts/Seed/Product/BASE/BASE_Tables.sql" in card
    assert "EVENT_KIND" in card and "PK_ITEM_EVENT" not in card  # columns carded; pk cols listed
    assert (out / "tables/TMP_X.md").exists()
    assert not (out / "tables/COLOR_CODE.md").exists()


def test_product_definition_wins_over_seed_on_overlap(tmp_path):
    # Tables defined in BOTH Product/*.sql and a Seed/Product catalog:
    # the Product module definition must win the keep-first dedup, and the
    # divergent Seed copy is logged (never silently dropped, never fatal).
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/CATALOG.sql",
        'CREATE TABLE "WIDGET" ("A" NUMBER(1,0), "B" VARCHAR2(5));\n',
    )
    _write(
        src / "Oracle/DBScripts/Seed/Product/REF/REF_Tables.sql",
        'CREATE TABLE "WIDGET" ("A" NUMBER(1,0));\n',
    )
    out = tmp_path / "out"
    rep = run(src, out)
    card = (out / "tables/WIDGET.md").read_text()
    assert "| B |" in card  # Product's extra column survived -> Product won
    assert (out / "conflicts.log").exists()
    assert any("WIDGET" in d for d in rep.duplicates)


def test_seed_redeclaration_does_not_clobber_product_plsql_unit(tmp_path):
    # A Seed/Product catalog re-declares units that the Product module files
    # already define. Precedence is by SOURCE TIER: the Product definition's
    # module and body must survive; the Seed copy only adds a `sources:` entry.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/CATALOG.sql",
        "CREATE OR REPLACE TRIGGER T_TRG BEFORE UPDATE ON X FOR EACH ROW\n"
        "BEGIN :new.A := 'product'; END;\n/\n",
    )
    _write(
        src / "Oracle/DBScripts/Seed/Product/BASE/BASE_Routines.sql",
        "CREATE OR REPLACE TRIGGER T_TRG BEFORE UPDATE ON X FOR EACH ROW\n"
        "BEGIN :new.A := 'seed'; END;\n/\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    card = (out / "plsql/T_TRG.md").read_text()
    assert "module: CATALOG" in card     # Product module wins, not BASE
    assert "product" in card             # Product body wins
    assert "seed" not in card.replace("Seed/Product", "")   # seed body did NOT win
    # the Seed file is still recorded as a source
    assert "Seed/Product/BASE/BASE_Routines.sql" in card


def test_seed_does_not_hijack_product_unit_declared_only_in_other_dialect(tmp_path):
    # Product declares the view ONLY in DB2, so the card
    # ships as platform:[db2] with the DB2 file's module. An Oracle Seed catalog
    # also declares it -- that Seed copy must NOT become the object's Oracle side,
    # because reconcile builds the merged object on the Oracle one and the card's
    # module would flip to the Seed module.
    src = tmp_path / "src"
    _write(
        src / "DB2/DBScripts/Product/BINS.sql",
        "CREATE OR REPLACE VIEW V1 AS SELECT A FROM T;\n",
    )
    _write(
        src / "Oracle/DBScripts/Seed/Product/BASE/BASE_Views.sql",
        "CREATE OR REPLACE VIEW V1 AS SELECT B FROM T;\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    card = (out / "plsql/V1.md").read_text()
    assert "module: BINS" in card       # DB2 Product module retained
    assert "module: BASE" not in card   # Seed did not hijack the Oracle side


def test_aux_drop_fails_the_gate(tmp_path):
    # An attachable aux statement we cannot parse is a SILENT DROP of a real
    # index/sequence/FK/comment -- the gate must catch it.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/SALES.sql",
        'CREATE TABLE "T" ("A" NUMBER(1,0));\n'
        "COMMENT ON TABLE ((( totally broken ;\n",
    )
    with pytest.raises(RunError):
        run(src, tmp_path / "out")


def test_unattached_aux_is_reported_but_not_fatal(tmp_path):
    # A comment on a table outside the carded corpus is a SCOPE consequence,
    # not a parser gap: reported to unattached.log, run still succeeds.
    src = tmp_path / "src"
    _write(
        src / "Oracle/DBScripts/Product/SALES.sql",
        'CREATE TABLE "T" ("A" NUMBER(1,0));\n'
        "comment on table SOMETHING_NOT_CARDED is 'x';\n",
    )
    out = tmp_path / "out"
    rep = run(src, out)
    assert rep.unparsed == []
    assert any("SOMETHING_NOT_CARDED" in u for u in rep.unattached)
    assert (out / "unattached.log").exists()


# Intent, from the request for a corpus store: dbparse writes its database cards, manifest
# and run record into the store, and a corpus kept in Git, with no store set, works as before.
def _ddl(tmp_path):
    _write(tmp_path / "src/Oracle/DBScripts/Product/STOCK.sql", "CREATE TABLE WIDGET (ID NUMBER);\n")
    return str(tmp_path / "src")


def test_with_a_store_the_cards_manifest_and_record_go_into_it(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(store))
    assert main(["--src", _ddl(tmp_path), "--product", "widget"]) == 0
    db = store / "data/concepts/widget/db"
    for name in (".hive-schema.run.json", "manifest.jsonl", "tables/WIDGET.md"):
        assert (db / name).is_file(), name


def test_a_home_relative_out_is_written_inside_the_store(tmp_path, monkeypatch):
    # A shell leaves the `~` of `--out=~/x` as it is.
    (tmp_path / "store").mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert main(["--src", _ddl(tmp_path), "--product", "widget", "--out=~/store/data/mine"]) == 0
    assert (tmp_path / "store/data/mine/tables/WIDGET.md").is_file()
    assert not (tmp_path / "~").exists()


def test_a_default_out_that_a_link_leads_out_of_the_store_writes_nothing(tmp_path, monkeypatch):
    (tmp_path / "store/data").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "store/data/concepts").symlink_to(tmp_path / "elsewhere")
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / "store"))
    with pytest.raises(SystemExit) as stop:
        main(["--src", _ddl(tmp_path), "--product", "widget"])
    assert "outside the corpus store" in str(stop.value)
    assert not list((tmp_path / "elsewhere").iterdir())


@pytest.mark.parametrize("store, out", [("store", "corpus"), ("", None), ("absent", None),
                                        ("", "corpus")])
def test_a_wrong_store_or_an_out_beside_it_writes_nothing(store, out, tmp_path, monkeypatch):
    source = _ddl(tmp_path)
    (tmp_path / "store").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / store) if store else "")
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(SystemExit) as stop:
        main(["--src", source, *(["--out", str(tmp_path / out)] if out else [])])
    assert "CORPUS_STORE_DIR" in str(stop.value)
    assert sorted(tmp_path.rglob("*")) == before
