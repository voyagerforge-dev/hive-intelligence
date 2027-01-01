from dataclasses import dataclass, field


@dataclass
class Column:
    name: str
    type_oracle: str | None = None
    type_db2: str | None = None
    not_null: bool | None = False  # None: the source did not say
    comment: str = ""  # from COMMENT ON COLUMN or COLUMN_COMMENT, verbatim
    # Optional metadata populated by MySQL information_schema.COLUMNS imports.
    type_mysql: str | None = None
    key: str | None = ""  # e.g. PRI, UNI, MUL; None: the source did not say
    default: str = ""  # COLUMN_DEFAULT
    extra: str = ""  # EXTRA (e.g. auto_increment)
    ordinal_position: int | None = None


@dataclass
class Table:
    name: str
    module: str
    comment: str = ""  # from COMMENT ON TABLE, verbatim
    columns: list[Column] = field(default_factory=list)
    pk: list[str] = field(default_factory=list)
    fks: list[tuple[str, str, str]] = field(default_factory=list)  # (col, ref_table, ref_col)
    indexes: list[tuple[str, list[str], bool]] = field(
        default_factory=list
    )  # (name, cols, unique)
    sequences: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    dialects: set[str] = field(default_factory=set)  # {"oracle","db2","mysql"}
    # Repo-relative path(s) this object was actually read from (set by the
    # runner, which knows the real file -- see hive.dbparse.run). Empty by
    # default so `emit` can fall back to its module-synthesized path.
    source_files: list[str] = field(default_factory=list)
    # Optional schema qualifier and snapshot/version label for catalog imports.
    schema: str = ""
    snapshot: str = ""


@dataclass
class PlsqlObject:
    name: str
    module: str
    kind: str  # package|procedure|function|view|trigger
    signature: str = ""
    body_oracle: str = ""  # full source, verbatim
    body_db2: str = ""
    comment: str = ""
    dialects: set[str] = field(default_factory=set)
    source_files: list[str] = field(default_factory=list)
