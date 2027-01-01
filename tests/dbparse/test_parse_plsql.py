from hive.dbparse.parse_plsql import parse_plsql

PKG = '''CREATE OR REPLACE PACKAGE order_alloc AS
  PROCEDURE allocate(p_order IN NUMBER);  -- entry
END order_alloc;
/
CREATE OR REPLACE PROCEDURE ship_confirm(p_id IN NUMBER) AS
BEGIN
  UPDATE shipment SET status = 'S' WHERE id = p_id;  -- note the ; inside
END;
/
'''


def test_splits_units_and_captures_full_body_verbatim():
    objs = {o.name.lower(): o for o in parse_plsql(PKG, "oracle")}
    assert set(objs) == {"order_alloc", "ship_confirm"}
    assert objs["order_alloc"].kind == "package"
    assert objs["ship_confirm"].kind == "procedure"
    # full body captured verbatim, including the inner ';' that would break a naive splitter
    assert "UPDATE shipment SET status = 'S'" in objs["ship_confirm"].body_oracle
    body = objs["ship_confirm"].body_oracle.strip()
    assert body.startswith("CREATE OR REPLACE PROCEDURE ship_confirm")
    assert objs["order_alloc"].dialects == {"oracle"}
    # signature is the header up to AS/IS/BEGIN, not the whole body
    expected_sig = "CREATE OR REPLACE PROCEDURE ship_confirm(p_id IN NUMBER)"
    assert objs["ship_confirm"].signature == expected_sig


PKG_BODY = '''CREATE OR REPLACE PACKAGE BODY order_alloc AS
  PROCEDURE allocate(p_order IN NUMBER) IS
  BEGIN
    NULL;
  END;
END order_alloc;
/
'''


def test_package_body_is_a_distinct_unit_with_full_body():
    objs = parse_plsql(PKG_BODY, "oracle")
    assert len(objs) == 1
    body = objs[0]
    assert body.name.lower() == "order_alloc"
    assert body.kind == "package"
    assert body.body_oracle.strip().startswith("CREATE OR REPLACE PACKAGE BODY order_alloc")
    assert "PROCEDURE allocate" in body.body_oracle


# DB2-flavored PL/SQL: sqlglot 30.12 has no native "db2" dialect, so parse_plsql
# must map the logical "db2" label to a sqlglot dialect that exists (via the
# shared _sqlglot_dialect helper) rather than crashing on `dialect="db2"`.
DB2_TRIGGER = '''CREATE OR REPLACE TRIGGER trg_order_ins
BEFORE INSERT ON order_line
BEGIN
  UPDATE order_line SET note = 'inserted; ok' WHERE 1 = 1;
END;
/
'''


def test_db2_dialect_is_mapped_and_does_not_raise():
    objs = parse_plsql(DB2_TRIGGER, "db2")
    assert len(objs) == 1
    trg = objs[0]
    assert trg.name.lower() == "trg_order_ins"
    assert trg.kind == "trigger"
    assert trg.dialects == {"db2"}
    assert "UPDATE order_line SET note = 'inserted; ok'" in trg.body_db2
    assert trg.body_oracle == ""


# An arithmetic `/` (division) inside the body tokenizes as a SLASH just like the
# SQL*Plus terminator; only a `/` ALONE ON ITS OWN LINE terminates the unit, so
# everything after the division must survive in the captured body.
DIV = '''CREATE OR REPLACE PROCEDURE calc_avg(p IN NUMBER) AS
  v_avg NUMBER;
BEGIN
  v_avg := total / count;
  UPDATE t SET x = 1;
END;
/
'''


def test_arithmetic_division_slash_is_not_a_terminator():
    objs = parse_plsql(DIV, "oracle")
    assert len(objs) == 1
    body = objs[0].body_oracle
    # the division `/` must NOT truncate the body -- statements after it survive
    assert "v_avg := total / count;" in body
    assert "UPDATE t SET x = 1;" in body
    assert body.strip().endswith("END;")


# Schema-qualified object name: the dotted `schema.proc_name` must be captured
# whole, not truncated to just the schema.
QUALIFIED = '''CREATE OR REPLACE PROCEDURE app.calc(p IN NUMBER) AS
BEGIN
  NULL;
END;
/
'''


def test_schema_qualified_name_is_captured_whole():
    objs = parse_plsql(QUALIFIED, "oracle")
    assert len(objs) == 1
    assert objs[0].name == "app.calc"


# --- Oracle/DB2 export-tool PL/SQL constructs -------------------------------
# Oracle's `FORCE` view modifier sits between `CREATE OR REPLACE` and the
# `VIEW` keyword, so the kind-keyword match must skip past it.
FORCE_VIEW = '''CREATE OR REPLACE FORCE VIEW PART_PRICE_VIEW
(
   PRICE_SET_ID,
   PRICE_ID,
   OWNER_ID
)
AS
SELECT PRICE_SET_ID, PRICE_ID, OWNER_ID
FROM PART_PRICE
/
'''


def test_force_view_is_recognized_as_view_kind():
    # RED before the fix: `_match_kind` looks at the token right after `OR
    # REPLACE`, which is `FORCE` (a plain VAR), not `VIEW` -- the unit is
    # never found and the gate would flag it as an unrecognized PL/SQL unit.
    objs = parse_plsql(FORCE_VIEW, "oracle")
    assert len(objs) == 1
    view = objs[0]
    assert view.name == "PART_PRICE_VIEW"
    assert view.kind == "view"
    assert "SELECT PRICE_SET_ID" in view.body_oracle


# The same `FORCE VIEW` modifier, but lowercase (`create or replace force view`).
FORCE_VIEW_LOWER = '''create or replace force view part_check_vw
(
    check_name, check_line_id, query_id
)
as
select h.check_name, l.check_line_id, l.query_id
from part_check h
join part_check_line l on l.check_id = h.check_id
/
'''


def test_force_view_lowercase_is_recognized_as_view_kind():
    objs = parse_plsql(FORCE_VIEW_LOWER, "oracle")
    assert len(objs) == 1
    assert objs[0].kind == "view"
    assert objs[0].name.lower() == "part_check_vw"


# `NO FORCE`, `EDITIONABLE`, and `NONEDITIONABLE` view modifiers are
# Oracle-legal and must be tolerated the same way as `FORCE`.
NO_FORCE_VIEW = '''CREATE OR REPLACE NO FORCE VIEW v1 AS SELECT 1 FROM DUAL
/
'''
EDITIONABLE_VIEW = '''CREATE OR REPLACE EDITIONABLE VIEW v2 AS SELECT 1 FROM DUAL
/
'''
NONEDITIONABLE_FORCE_VIEW = '''CREATE OR REPLACE NONEDITIONABLE FORCE VIEW v3 AS SELECT 1 FROM DUAL
/
'''


def test_no_force_editionable_nonEditionable_view_modifiers_are_tolerated():
    for sql, name in (
        (NO_FORCE_VIEW, "v1"),
        (EDITIONABLE_VIEW, "v2"),
        (NONEDITIONABLE_FORCE_VIEW, "v3"),
    ):
        objs = parse_plsql(sql, "oracle")
        assert len(objs) == 1, sql
        assert objs[0].kind == "view"
        assert objs[0].name == name


# A DB2 global `VARIABLE` declaration (one per line, `!`-terminated, no
# `AS`/`IS`/`BEGIN` body at all). It's a known, deliberate NON-object
# construct (class 3): it must be recognized (not flagged as an unrecognized
# unit) and cleanly skipped -- no `PlsqlObject` emitted for it.
DB2_VARIABLE = (
    "CREATE OR REPLACE VARIABLE V_BUFFER_TEXT                     VARCHAR(32000)!\n"
    "CREATE OR REPLACE VARIABLE V_LABEL                           VARCHAR(32000)!\n"
    "create or replace variable v_count integer default 1!\n"
)


def test_db2_variable_is_skipped_not_emitted():
    objs = parse_plsql(DB2_VARIABLE, "db2")
    assert objs == []


def test_db2_variable_skip_does_not_log_as_unrecognized(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    parse_plsql(DB2_VARIABLE, "db2")
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# The same DB2 global VARIABLE construct with string defaults and an optional
# space before the `!` terminator. Must skip just as cleanly.
DB2_VARIABLE_BANG = (
    "create or replace variable c_mode_basic char(1) default 'B' !\n"
    "create or replace variable c_mode_full  char(1) default 'F'!\n"
    "create or replace variable gv_state_code           varchar(3)!\n"
)


def test_db2_bang_terminated_variable_is_skipped(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    objs = parse_plsql(DB2_VARIABLE_BANG, "db2")
    assert objs == []
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# A user-defined collection TYPE (`create or replace type t_codes as table
# of number(9)`) sitting in the same file as a procedure that must still
# parse. The TYPE is a known non-object construct (a helper collection type,
# not a documented schema object) -- KNOWN SKIP (class 3), not a failure.
TYPE_PLUS_PROC = '''create or replace type t_codes as table of number(9)
/
create or replace procedure release_parts
(
    p_user_id       in app_user.user_id%type,
    p_part_id       in part.part_id%type
)
as
    va_part_list    t_codes := t_codes(p_part_id);
begin
    null;
end;
/
'''


def test_type_is_skipped_but_sibling_procedure_still_parses(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    objs = parse_plsql(TYPE_PLUS_PROC, "oracle")
    # the TYPE is skipped (not carded); the procedure survives
    assert [o.name for o in objs] == ["release_parts"]
    assert objs[0].kind == "procedure"
    # the skipped TYPE must NOT be flagged as an unrecognized unit
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# The `!`-terminated DB2 array TYPE form (`create or replace type tCodes AS
# integer array[]!`). Same known-skip treatment.
DB2_TYPE_BANG = (
    "create or replace type tCodes AS                   integer array[]!\n"
    "create or replace type tNames AS                   varchar(50) array[]!\n"
)


def test_db2_array_type_is_skipped(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    objs = parse_plsql(DB2_TYPE_BANG, "db2")
    assert objs == []
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# `CREATE OR REPLACE TYPE BODY <name> AS ...` -- the body half of an Oracle
# object type; also a known skip (the type itself isn't carded, so neither is
# its body).
TYPE_BODY_SQL = '''CREATE OR REPLACE TYPE BODY my_type AS
  MEMBER FUNCTION f RETURN NUMBER IS BEGIN RETURN 1; END;
END;
/
'''


def test_type_body_is_skipped(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    objs = parse_plsql(TYPE_BODY_SQL, "oracle")
    assert objs == []
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# Inline module-file constructs: triggers/views are frequently declared with a
# BARE `CREATE` (no `OR REPLACE`). Both forms must be recognized as units --
# while `CREATE TABLE`/`CREATE INDEX`/`CREATE SEQUENCE` must NOT be.
BARE_TRIGGER_AND_VIEW = '''CREATE TABLE T (A NUMBER(1,0));

CREATE TRIGGER trg
BEFORE INSERT ON T
BEGIN
  NULL;
END;
/

CREATE VIEW v AS SELECT A FROM T;
'''


def test_bare_create_trigger_and_view_are_units_table_is_not():
    objs = {o.name.lower(): o for o in parse_plsql(BARE_TRIGGER_AND_VIEW, "oracle")}
    # the bare CREATE TABLE is NOT a PL/SQL unit; the bare trigger + view are
    assert set(objs) == {"trg", "v"}
    assert objs["trg"].kind == "trigger"
    assert objs["v"].kind == "view"
    assert objs["trg"].body_oracle.strip().startswith("CREATE TRIGGER trg")
    assert "NULL;" in objs["trg"].body_oracle


# A CREATE TABLE immediately followed by a CREATE OR REPLACE TRIGGER (the shape
# of a module file): the table must not be captured by parse_plsql
# and the trigger must be, with its full body verbatim.
TABLE_THEN_TRIGGER = '''CREATE TABLE T (A NUMBER(1,0), B VARCHAR2(10));

CREATE OR REPLACE TRIGGER trg
BEFORE INSERT ON T
FOR EACH ROW
BEGIN
  :NEW.B := 'x';
END;
/
'''


def test_create_table_not_captured_and_trigger_body_is_verbatim():
    objs = parse_plsql(TABLE_THEN_TRIGGER, "oracle")
    assert len(objs) == 1
    trg = objs[0]
    assert trg.name.lower() == "trg" and trg.kind == "trigger"
    body = trg.body_oracle
    assert body.strip().startswith("CREATE OR REPLACE TRIGGER trg")
    assert ":NEW.B := 'x';" in body
    # the table declaration (which precedes the trigger) is not swallowed in
    assert "CREATE TABLE" not in body


# DB2 spells sequences with `OR REPLACE` (`CREATE OR REPLACE SEQUENCE`), and
# module files also carry `CREATE OR REPLACE SYNONYM x FOR y`. Neither is a
# PL/SQL unit we card -- sequences are handled table-side by parse_aux,
# synonyms are aliases -- so both must be recognized + skipped, NOT flagged as
# unrecognized units (which would trip the runner's unparsed gate).
SEQUENCE_AND_SYNONYM = (
    "CREATE OR REPLACE SEQUENCE SEQ_WIDGET_VIEW1 START WITH 1 INCREMENT BY 1;\n"
    "CREATE OR REPLACE SYNONYM my_syn FOR remote_tab@dblink;\n"
)


def test_sequence_and_synonym_are_skipped_not_unrecognized(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="hive.dbparse.parse_plsql")
    objs = parse_plsql(SEQUENCE_AND_SYNONYM, "db2")
    assert objs == []
    # crucially: no WARNING -- so the runner never adds these to `unparsed`
    assert [r for r in caplog.records if r.name == "hive.dbparse.parse_plsql"] == []


# A quoted identifier must yield a CLEAN name (no surrounding double-quotes),
# so downstream card_id/filename/title never carry `"..."`. parse_tables
# already strips quotes; parse_plsql must too.
QUOTED_VIEW = 'CREATE OR REPLACE VIEW "FOO_VW" AS SELECT 1 FROM DUAL\n/\n'
QUOTED_DOTTED_PROC = '''CREATE OR REPLACE PROCEDURE SCHEMA."FOO"(p IN NUMBER) AS
BEGIN
  NULL;
END;
/
'''


def test_quoted_unit_name_is_stripped_of_double_quotes():
    objs = parse_plsql(QUOTED_VIEW, "oracle")
    assert len(objs) == 1
    assert objs[0].name == "FOO_VW"  # not '"FOO_VW"'
    assert objs[0].kind == "view"


def test_quoted_dotted_name_strips_quotes_per_component():
    objs = parse_plsql(QUOTED_DOTTED_PROC, "oracle")
    assert len(objs) == 1
    assert objs[0].name == "SCHEMA.FOO"  # not 'SCHEMA."FOO"'


def test_db2_alias_and_nickname_recognized_and_skipped(caplog):
    import logging
    # DB2 spells synonyms as ALIAS / NICKNAME (with a `!` terminator). They must
    # be recognized as skip-kinds, not flagged as unrecognized units (gate fail).
    sql = (
        "CREATE OR REPLACE  ALIAS PART_HDR FOR TABLE SchemaName.PART_HDR!\n"
        "CREATE OR REPLACE NICKNAME BIN_NN FOR REMOTE.BIN!\n"
    )
    with caplog.at_level(logging.WARNING, logger="hive.dbparse.parse_plsql"):
        units = parse_plsql(sql, "db2")
    assert units == []
    assert not any("unrecognized" in r.getMessage().lower() for r in caplog.records)
