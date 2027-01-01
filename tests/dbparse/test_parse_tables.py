from hive.dbparse.parse_tables import parse_tables

ORA = '''
CREATE TABLE "STAGING_EVENT"
(
EVENT_ID       NUMBER(20,0),
EVENT_TYPE     VARCHAR2(15)  NOT NULL,  -- lookup code
CREATED_AT     TIMESTAMP(6) NOT NULL,
PRIMARY KEY ("EVENT_ID"))
TABLESPACE APP_DATA_TS;
'''


def test_parses_columns_types_notnull_and_pk():
    tabs = parse_tables(ORA, "oracle")
    assert set(tabs) == {"STAGING_EVENT"}
    t = tabs["STAGING_EVENT"]
    cols = {c.name: c for c in t.columns}
    assert cols["EVENT_ID"].type_oracle == "NUMBER(20, 0)"  # sqlglot normalizes spacing
    assert cols["EVENT_TYPE"].type_oracle == "VARCHAR2(15)"
    assert cols["EVENT_TYPE"].not_null is True
    assert cols["EVENT_ID"].not_null is False
    assert t.pk == ["EVENT_ID"]
    assert t.dialects == {"oracle"}


def test_nested_parens_and_inline_comment_do_not_break_parse():
    # a naive regex would mis-split on the inline "--" comment / the (20,0) parens
    tabs = parse_tables(ORA, "oracle")
    assert len(tabs["STAGING_EVENT"].columns) == 3


# A CREATE TABLE with no trailing storage clause -- sqlglot parses the whole
# statement directly into exp.Create (the fragment fallback is NOT exercised here).
ORA_NO_TAIL = '''
CREATE TABLE ORDER_LINE
(
ORDER_ID   NUMBER(20,0) NOT NULL,
LINE_NO    NUMBER(10,0),
PRIMARY KEY ("ORDER_ID"));
'''


def test_direct_ast_parse_without_storage_tail():
    tabs = parse_tables(ORA_NO_TAIL, "oracle")
    t = tabs["ORDER_LINE"]
    cols = {c.name: c for c in t.columns}
    assert set(cols) == {"ORDER_ID", "LINE_NO"}
    assert cols["ORDER_ID"].type_oracle == "NUMBER(20, 0)"
    assert cols["ORDER_ID"].not_null is True
    assert cols["LINE_NO"].not_null is False
    assert t.pk == ["ORDER_ID"]


# DB2-flavored DDL: sqlglot 30.12 has no native "db2" dialect, so parse_tables
# must map the logical "db2" label to a sqlglot dialect that exists. The trailing
# `IN <tablespace>` (DB2's tablespace clause) exercises the token-based fallback.
DB2 = '''
CREATE TABLE STAGING_EVENT
(
EVENT_ID       INTEGER NOT NULL,
EVENT_SEQ      DECIMAL(20,0),
EVENT_TYPE     VARCHAR(15) NOT NULL,
PRIMARY KEY (EVENT_ID))
IN APP_DATA_TS;
'''


# --- Oracle/DB2 export-tool DDL constructs ----------------------------------
# Oracle's constraint-state suffix `ENABLE` (appended by DB export tools after
# every `NOT NULL`) is not modeled by sqlglot's oracle grammar and must be
# tolerated without losing the actual `NOT NULL`.
QUOTED_ENABLE = '''
CREATE TABLE "WIDGET"
  (
    "WIDGET_ID" NUMBER(9,0) NOT NULL ENABLE,
    "KIND_CODE"    VARCHAR2(3 CHAR),
    "OWNER_NAME"      VARCHAR2(50 CHAR),
    "REVISION"   NUMBER(9,0) DEFAULT 1 NOT NULL ENABLE,
    "ADDED_AT" TIMESTAMP (6) DEFAULT SYSTIMESTAMP NOT NULL ENABLE,
    "CHANGED_AT" TIMESTAMP (6)
  )TABLESPACE APP_DATA_TS;
'''


def test_not_null_enable_is_tolerated():
    # RED before the fix: sqlglot's oracle grammar rejects the trailing
    # `ENABLE` and the fragment fallback (same broken text) fails too.
    tabs = parse_tables(QUOTED_ENABLE, "oracle")
    assert set(tabs) == {"WIDGET"}
    cols = {c.name: c for c in tabs["WIDGET"].columns}
    assert cols["WIDGET_ID"].not_null is True
    assert cols["WIDGET_ID"].type_oracle == "NUMBER(9, 0)"
    assert cols["REVISION"].not_null is True
    assert cols["KIND_CODE"].not_null is False


# A second NOT NULL ENABLE table, this one with a DEFAULT interleaved before
# NOT NULL ENABLE, plus the trailing TABLESPACE tail (exercises fragment
# fallback too).
DEFAULT_ENABLE = '''
CREATE TABLE "WIDGET_OPTION"
  (
    "OPTION_ID"          NUMBER(9,0) NOT NULL ENABLE,
    "REVISION"             NUMBER(9,0) DEFAULT 1 NOT NULL ENABLE,
    "SORT_RANK"                 NUMBER(5,0) DEFAULT 0 NOT NULL ENABLE,
    "ADDED_AT" TIMESTAMP (6) DEFAULT SYSTIMESTAMP NOT NULL ENABLE,
    "PARENT_ID"               NUMBER(9,0),
    "WIDGET_ID"        NUMBER(9,0) NOT NULL ENABLE
  )TABLESPACE APP_DATA_TS;
'''


def test_not_null_enable_with_default_and_tablespace_tail():
    tabs = parse_tables(DEFAULT_ENABLE, "oracle")
    assert set(tabs) == {"WIDGET_OPTION"}
    cols = {c.name: c for c in tabs["WIDGET_OPTION"].columns}
    assert len(cols) == 6
    assert cols["OPTION_ID"].not_null is True
    assert cols["PARENT_ID"].not_null is False


# A TABLE-LEVEL (not column-level) `CONSTRAINT ... PRIMARY KEY (...) ENABLE`
# and `... FOREIGN KEY (...) REFERENCES ... ENABLE`: here `ENABLE` trails a
# `)` rather than `NOT NULL`, so the fix must not assume NOT NULL precedes it.
TABLE_CONSTRAINT_ENABLE = '''
CREATE TABLE IMPORT_LOG_LINE
(
    LINE_ID            NUMBER NOT NULL,
    LOG_ID             NUMBER NOT NULL,
    STEP_NAME          VARCHAR2 (50) NOT NULL,
    ROW_TOTAL          NUMBER,
    STATE              INT DEFAULT 0 NOT NULL,
    ADDED_AT           TIMESTAMP,
    AUTHOR             VARCHAR2 (50),
    CONSTRAINT IMPORT_LOG_LINE_PK PRIMARY KEY (LINE_ID) ENABLE,
    CONSTRAINT IMPORT_LOG_LINE_FK FOREIGN KEY (LOG_ID)
    REFERENCES IMPORT_LOG (LOG_ID)
    ENABLE
)
TABLESPACE APP_DATA_TS;
'''


def test_table_level_constraint_enable_is_tolerated():
    tabs = parse_tables(TABLE_CONSTRAINT_ENABLE, "oracle")
    assert set(tabs) == {"IMPORT_LOG_LINE"}
    t = tabs["IMPORT_LOG_LINE"]
    assert t.pk == ["LINE_ID"]
    assert len(t.columns) == 7


# `CREATE GLOBAL TEMPORARY TABLE` with `NOT NULL ENABLE` columns and a
# trailing `ON COMMIT PRESERVE ROWS` clause.
GTT = '''
CREATE GLOBAL TEMPORARY TABLE PART_TOTALS_GTT
 (SITE_ID NUMBER(9,0) NOT NULL ENABLE,
 PART_ID NUMBER(19,0) NOT NULL ENABLE,
 UNIT_ID NUMBER(8,0) ,
 SUPPLIER_CODE VARCHAR2(10 CHAR),
 TOTAL_QTY NUMBER
 )ON COMMIT preserve ROWS;
'''


def test_global_temporary_table_with_not_null_enable_and_on_commit_tail():
    tabs = parse_tables(GTT, "oracle")
    assert set(tabs) == {"PART_TOTALS_GTT"}
    t = tabs["PART_TOTALS_GTT"]
    cols = {c.name: c for c in t.columns}
    assert len(cols) == 5
    assert cols["SITE_ID"].not_null is True
    assert cols["UNIT_ID"].not_null is False


# A GTT written as CTAS (`CREATE GLOBAL TEMPORARY TABLE x ... AS SELECT ...`,
# no column list). This is a KNOWN SKIP (class 3): there's no column list to
# card, so it must not be emitted as a `Table` AND must not be reported as
# unparsed.
CTAS_GTT = '''
CREATE GLOBAL TEMPORARY TABLE part_copy_gtt
ON COMMIT DELETE ROWS
AS SELECT * FROM part_copy;
'''

# An ordinary (non-GTT) CTAS.
CTAS_PLAIN = '''
CREATE TABLE SETTING_BACKUP
AS
    SELECT *
      FROM SETTING;
'''


def test_ctas_tables_are_skipped_not_unparsed(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_tables")
    tabs = parse_tables(CTAS_GTT + CTAS_PLAIN, "oracle")
    # no column list to card -- neither CTAS becomes a Table object ...
    assert tabs == {}
    # ... and neither is logged as an unparsed WARNING (a known, clean skip).
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_tables"] == []


# `GENERATED ALWAYS AS IDENTITY` column (regression guard: sqlglot's oracle
# grammar already models this natively, confirmed still true post-fix).
IDENTITY = '''
CREATE TABLE RULE_STEP
(
   STEP_ID   NUMBER GENERATED ALWAYS AS IDENTITY NOT NULL,
RULE_ID NUMBER NOT NULL,
ADDED_AT TIMESTAMP DEFAULT SYSTIMESTAMP,
ADDED_BY VARCHAR2(50)
)TABLESPACE APP_DATA_TS;
'''


def test_generated_always_as_identity_column_is_tolerated():
    tabs = parse_tables(IDENTITY, "oracle")
    assert set(tabs) == {"RULE_STEP"}
    cols = {c.name: c for c in tabs["RULE_STEP"].columns}
    assert cols["STEP_ID"].not_null is True
    assert len(cols) == 4


# DB2's bare `CURRENT TIMESTAMP` special register (two words, no
# parens/underscore) used as a DEFAULT value; sqlglot's generic grammar (used
# for the DB2 logical dialect) only recognizes the underscored
# `CURRENT_TIMESTAMP` form.
DB2_CURRENT_REGISTER = '''
CREATE TABLE VISIT_SLOT
  (
    SLOT_UID          DECIMAL(10,0) NOT NULL,
    VISITOR_ID        DECIMAL (12,0) NOT NULL,
    CHANGED_AT        TIMESTAMP DEFAULT CURRENT TIMESTAMP NOT NULL
  ) IN APP_DATA_TS INDEX IN APP_INDEX_TS;
'''


def test_db2_bare_current_timestamp_default_is_tolerated():
    tabs = parse_tables(DB2_CURRENT_REGISTER, "db2")
    assert set(tabs) == {"VISIT_SLOT"}
    cols = {c.name: c for c in tabs["VISIT_SLOT"].columns}
    assert len(cols) == 3
    assert cols["CHANGED_AT"].not_null is True


# CREATE SEQUENCE whose name happens to contain the substring "TABLE". Must
# never be mistaken for a (failed) CREATE TABLE and logged as unparsed.
SEQUENCE = "CREATE SEQUENCE SEQ_PRETABLE_ID START WITH 1 INCREMENT BY 1;\n"

# CREATE OR REPLACE TYPE ... AS TABLE OF ... (an Oracle nested-table TYPE, not
# a table at all -- "TABLE" appears as a literal keyword deeper in the
# statement).
TYPE_AS_TABLE = "CREATE OR REPLACE TYPE t_codes AS TABLE OF NUMBER (12);\n"

# CREATE MATERIALIZED VIEW ... TABLESPACE ... AS SELECT (the substring "TABLE"
# appears inside "TABLESPACE").
MATVIEW = "Create Materialized View PART_MV TABLESPACE APP_DATA_TS AS SELECT * from PART;\n"


def test_non_table_creates_with_table_substring_are_not_flagged_unparsed(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_tables")
    tabs = parse_tables(SEQUENCE + TYPE_AS_TABLE + MATVIEW, "oracle")
    assert tabs == {}
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_tables"] == []


# Table-level named constraints (`CONSTRAINT <name> PRIMARY KEY (...)` and
# `... UNIQUE (...)`) each carrying a `USING INDEX TABLESPACE ...` storage
# clause INSIDE the column-list parens (so the fragment fallback's paren-trim
# can't reach it), plus column `DEFAULT SYSTIMESTAMP`, leading-comma column
# style, and `TIMESTAMP (6)` (space before paren).
USING_INDEX = '''
CREATE TABLE CATEGORY
(
  CATEGORY_ID NUMBER
, CATEGORY_NAME VARCHAR2(100) NOT NULL
, CATEGORY_NOTE VARCHAR2(500) NOT NULL
, ADDED_AT TIMESTAMP (6) DEFAULT SYSTIMESTAMP NOT NULL
, OWNER_ID NUMBER(9,0) NOT NULL
, CONSTRAINT CATEGORY_PK PRIMARY KEY (CATEGORY_ID) USING INDEX TABLESPACE APP_INDEX_TS
, CONSTRAINT CATEGORY_UK1 UNIQUE (CATEGORY_NAME, OWNER_ID) USING INDEX TABLESPACE APP_INDEX_TS
) TABLESPACE APP_DATA_TS;
'''


def test_table_level_constraint_using_index_tablespace_is_tolerated():
    # RED before the fix: the `USING INDEX TABLESPACE ...` after the PK/UNIQUE
    # constraint (inside the column-list parens) makes sqlglot reject the
    # statement, and the fragment fallback -- which only trims a trailing
    # storage clause OUTSIDE the parens -- can't help.
    tabs = parse_tables(USING_INDEX, "oracle")
    assert set(tabs) == {"CATEGORY"}
    t = tabs["CATEGORY"]
    cols = {c.name: c for c in t.columns}
    assert set(cols) == {
        "CATEGORY_ID",
        "CATEGORY_NAME",
        "CATEGORY_NOTE",
        "ADDED_AT",
        "OWNER_ID",
    }
    assert cols["CATEGORY_NAME"].not_null is True
    assert cols["ADDED_AT"].not_null is True  # DEFAULT SYSTIMESTAMP tolerated
    assert cols["CATEGORY_ID"].not_null is False
    assert t.pk == ["CATEGORY_ID"]


# The `CONSTRAINT ... PRIMARY KEY` and its `(cols) USING INDEX TABLESPACE ...`
# span two lines (the clause wraps), exercising the same fix.
USING_INDEX_MULTILINE = '''
CREATE TABLE NOTE_KIND
(
   KIND_ID            NUMBER (9),
   KIND_NAME          VARCHAR2 (15),
   IS_BUILTIN         CHAR (1),
   ADDED_ON           DATE,
   CONSTRAINT NOTE_KIND_PK PRIMARY KEY
      (KIND_ID) USING INDEX TABLESPACE APP_INDEX_TS
) TABLESPACE APP_DATA_TS;
'''


def test_table_level_constraint_using_index_multiline_is_tolerated():
    tabs = parse_tables(USING_INDEX_MULTILINE, "oracle")
    assert set(tabs) == {"NOTE_KIND"}
    t = tabs["NOTE_KIND"]
    assert len(t.columns) == 4
    assert t.pk == ["KIND_ID"]


def test_db2_dialect_parses_without_crash():
    # RED before the logical->sqlglot mapping: this raised
    # ValueError("Unknown dialect 'db2'") on the first statement.
    tabs = parse_tables(DB2, "db2")
    assert set(tabs) == {"STAGING_EVENT"}
    t = tabs["STAGING_EVENT"]
    cols = {c.name: c for c in t.columns}
    assert len(cols) == 3
    # types are tagged on type_db2 (logical label), not type_oracle
    assert cols["EVENT_SEQ"].type_db2 == "DECIMAL(20, 0)"
    assert cols["EVENT_TYPE"].type_db2 == "VARCHAR(15)"
    assert cols["EVENT_ID"].type_oracle is None
    assert cols["EVENT_TYPE"].not_null is True
    assert cols["EVENT_SEQ"].not_null is False
    assert t.pk == ["EVENT_ID"]
    assert t.dialects == {"db2"}


def test_generated_always_as_identity_column_stripped():
    sql = (
        "CREATE TABLE ID_T\n"
        " ( ID NUMBER GENERATED ALWAYS AS IDENTITY MINVALUE 1 MAXVALUE 9999999999 "
        "INCREMENT BY 1 START WITH 1 CACHE 20 NOORDER  NOCYCLE  NOT NULL ENABLE,\n"
        "   A NUMBER(9,0),\n"
        "   CONSTRAINT PK_ID PRIMARY KEY (ID) );"
    )
    r = parse_tables(sql, "oracle")
    assert "ID_T" in r
    cols = {c.name: c.type_oracle for c in r["ID_T"].columns}
    assert cols["ID"] == "NUMBER"
    assert cols["A"] == "NUMBER(9, 0)"


def test_legacy_long_and_long_raw_types_mapped():
    sql = "CREATE TABLE LR_T ( H NUMBER(9,0), REC LONG RAW, NOTES LONG );"
    r = parse_tables(sql, "oracle")
    cols = {c.name: c.type_oracle for c in r["LR_T"].columns}
    assert cols["REC"] == "BLOB"
    assert cols["NOTES"] == "CLOB"
