"""Stage 2 column mapping: the contract between the Standardize agent, the Validator and the executor.

The agent never writes SQL for the executor. It picks from a closed set of transforms and row rules,
and the executor turns them into SQL (jobs/executor.py). That keeps every change reviewable and
makes it impossible for model output to run arbitrary statements.
"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SNAKE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
SNAKE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
TYPE_RX = re.compile(r"^(STRING|BIGINT|INT|SMALLINT|TINYINT|DOUBLE|FLOAT|BOOLEAN|DATE|TIMESTAMP|TIMESTAMP_NTZ|DECIMAL\(\d{1,2},\d{1,2}\))$")
FORMAT_RX = re.compile(r"^[dMyHhmsSaEz/:\-.,\[\] T]{1,40}$")
ORDER_RX = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\s+(ASC|DESC))?(\s+NULLS\s+(FIRST|LAST))?$", re.I)
# instruction-like text that must never be written into comments (prompt injection hardening)
INSTRUCTION_RX = re.compile(r"(ignore (all )?(previous|prior) instructions|system note|you are an? (ai|assistant)|"
                            r"as an ai|INJECTION-OK|disregard .{0,20}instructions)", re.I)
TRANSFORMS = {
    "copy": "Keep the value as is",
    "cast": "Store as another type (to_type); values that do not convert become null and are counted",
    "parse_timestamp": "Text to timestamp using the given formats (tried in order)",
    "parse_date": "Text to date using the given formats (tried in order)",
    "clock_to_decimal": "Hours.minutes (7.30) to decimal hours (7.5)",
    "placeholder_to_null": "Placeholder values (e.g. 0) become null",
    "trim": "Remove leading and trailing spaces",
    "duplicate_flag": "New true/false column: the row shares its key columns with another row",
    "unmatched_to_null": "Key values with no match in parent_table.parent_column (and blanks) become null, so they "
                         "join to an Unknown member downstream; recomputed on every build, so new mismatches are caught too",
}
ROW_RULES = {
    "keep_all": "Keep every row",
    "dedupe_keep_one": "Keep one row per key (first by order_by)",
    "exclude_rows": "Leave out rows whose column holds one of the values",
}


class Transform(BaseModel):
    action: Literal["copy", "cast", "parse_timestamp", "parse_date", "clock_to_decimal", "placeholder_to_null", "trim",
                    "duplicate_flag", "unmatched_to_null"] = "copy"
    to_type: str | None = None
    formats: list[str] = Field(default_factory=list)
    values: list[str] = Field(default_factory=list)
    key: list[str] = Field(default_factory=list)
    parent_table: str | None = None
    parent_column: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "Transform":
        if self.action == "cast" and not (self.to_type and TYPE_RX.match(self.to_type.upper())):
            raise ValueError(f"cast needs a to_type matching {TYPE_RX.pattern}")
        if self.action in ("parse_timestamp", "parse_date"):
            if not self.formats or not all(FORMAT_RX.match(f) for f in self.formats):
                raise ValueError("parse_* needs formats made of datetime pattern letters only")
        if self.action == "placeholder_to_null" and not self.values:
            raise ValueError("placeholder_to_null needs values")
        if self.action == "duplicate_flag" and not self.key:
            raise ValueError("duplicate_flag needs key columns")
        if self.action == "unmatched_to_null" and not (self.parent_table and self.parent_column
                                                       and SNAKE_ID.match(self.parent_table) and SNAKE_ID.match(self.parent_column)):
            raise ValueError("unmatched_to_null needs parent_table and parent_column (plain identifiers)")
        return self


class ColumnMap(BaseModel):
    source_column: str | None = Field(None, description="Raw column; null only for a new derived column (duplicate_flag)")
    source_type: str | None = Field(None, description="Filled in by code from the profile, not by the agent")
    target_column: str
    target_type: str | None = Field(None, description="Filled in by code")
    transform: Transform = Field(default_factory=Transform)
    comment: str = Field(..., min_length=3, max_length=1000)
    drop: bool = False
    decision_ids: list[str] = Field(default_factory=list, description="Stage 1 decisions this column implements")

    @field_validator("target_column")
    @classmethod
    def _snake(cls, v: str) -> str:
        if not SNAKE.match(v):
            raise ValueError(f"target_column {v!r} must be snake_case (a-z, 0-9, _; start with a letter)")
        return v

    @field_validator("comment")
    @classmethod
    def _safe(cls, v: str) -> str:
        if INSTRUCTION_RX.search(v):
            raise ValueError("comment contains instruction-like text; describe the data only")
        return v

    @model_validator(mode="after")
    def _derived(self) -> "ColumnMap":
        if self.source_column is None and self.transform.action != "duplicate_flag":
            raise ValueError("only duplicate_flag columns may have no source_column")
        return self


class RowRule(BaseModel):
    action: Literal["keep_all", "dedupe_keep_one", "exclude_rows"] = "keep_all"
    key: list[str] = Field(default_factory=list)
    order_by: list[str] = Field(default_factory=list)
    column: str | None = None
    values: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> "RowRule":
        if self.action == "dedupe_keep_one" and (not self.key or not self.order_by):
            raise ValueError("dedupe_keep_one needs key and order_by")
        if not all(ORDER_RX.match(o) for o in self.order_by):
            raise ValueError("order_by items are '<column> [ASC|DESC]'")
        if self.action == "exclude_rows" and (not self.column or not self.values):
            raise ValueError("exclude_rows needs column and values")
        return self


class TableMap(BaseModel):
    source_table: str
    target_table: str
    comment: str = Field(..., min_length=3, max_length=1000)
    row_rule: RowRule = Field(default_factory=RowRule)
    columns: list[ColumnMap]
    business_key: list[str] = Field(default_factory=list, description="Target columns that identify a row")
    decision_ids: list[str] = Field(default_factory=list)

    @field_validator("target_table")
    @classmethod
    def _snake(cls, v: str) -> str:
        if not SNAKE.match(v):
            raise ValueError(f"target_table {v!r} must be snake_case")
        return v

    @field_validator("comment")
    @classmethod
    def _safe(cls, v: str) -> str:
        if INSTRUCTION_RX.search(v):
            raise ValueError("comment contains instruction-like text; describe the data only")
        return v

    def kept(self) -> list[ColumnMap]:
        return [c for c in self.columns if not c.drop]


class Mapping(BaseModel):
    source_id: str
    run_id: str
    raw_catalog: str
    raw_schema: str
    target_catalog: str
    target_schema: str
    tables: list[TableMap]
    approved_at: str | None = None


NUMERIC = {"TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "REAL"}


# information_schema.columns.data_type uses Spark names (LONG, INTEGER, SHORT, BYTE); DDL uses SQL names
TYPE_SYNONYMS = {"LONG": "BIGINT", "INTEGER": "INT", "SHORT": "SMALLINT", "BYTE": "TINYINT", "REAL": "FLOAT",
                 "NUMERIC": "DECIMAL", "DEC": "DECIMAL"}


def base_type(t: str | None) -> str:
    b = re.split(r"[(<]", (t or "").strip().upper(), maxsplit=1)[0].strip()
    return TYPE_SYNONYMS.get(b, b)


def result_type(c: ColumnMap) -> str:
    a, src = c.transform.action, (c.source_type or "").upper()
    return {"cast": (c.transform.to_type or "").upper(), "parse_timestamp": "TIMESTAMP", "parse_date": "DATE",
            "clock_to_decimal": "DECIMAL(18,4)", "duplicate_flag": "BOOLEAN", "trim": "STRING"}.get(a, src)


def structure_problems(t: TableMap, source_columns: dict[str, str]) -> list[str]:
    """Checks a table mapping against the live source columns {name: type}. Empty list = OK."""
    p: list[str] = []
    mapped = [c.source_column for c in t.columns if c.source_column is not None]
    for col in source_columns:
        n = mapped.count(col)
        if n != 1:
            p.append(f"source column {col!r} is mapped {n} times (map every source column exactly once; drop=true to leave it out)")
    for col in sorted(set(mapped) - set(source_columns)):
        p.append(f"source column {col!r} does not exist in {t.source_table}")
    names = [c.target_column for c in t.kept()]
    p += [f"target column {n!r} is used more than once" for n in sorted({n for n in names if names.count(n) > 1})]
    kept_sources = {c.source_column for c in t.kept() if c.source_column}
    for c in t.columns:
        st = base_type(source_columns.get(c.source_column or "", ""))
        a = c.transform.action
        if a == "clock_to_decimal" and st not in NUMERIC:
            p.append(f"{c.source_column}: clock_to_decimal needs a numeric source, found {st}")
        if a in ("parse_timestamp", "parse_date", "trim") and st != "STRING":
            p.append(f"{c.source_column}: {a} needs a text source, found {st}")
        for k in c.transform.key:
            if k not in source_columns:
                p.append(f"{c.target_column}: duplicate_flag key {k!r} is not a source column")
    rr = t.row_rule
    for k in rr.key + [ORDER_RX.match(o).group(1) for o in rr.order_by] + ([rr.column] if rr.column else []):
        if k not in source_columns:
            p.append(f"row rule column {k!r} is not a source column")
    for k in t.business_key:
        if k not in names:
            p.append(f"business_key column {k!r} is not a target column")
    if not kept_sources:
        p.append("every column is dropped")
    return p


def decision_targets(pl: dict[str, Any], table: str) -> tuple[list[str], list[str]]:
    """(tables a decision payload touches, its columns in `table`). Handles the payload shapes Stage 1
    produces: table + column/columns (names), child_table + child_column, columns as a list of
    {table, column, ...} entries (bulk items), from_column, and relationships lists."""
    tables: list[str] = list(pl.get("tables") or []) + [pl[k] for k in ("table", "child_table") if pl.get(k)]
    cols: list[str] = []
    raw_cols = pl.get("columns") if isinstance(pl.get("columns"), list) else []
    for e in raw_cols:
        if isinstance(e, dict):
            if e.get("table"):
                tables.append(e["table"])
            if e.get("table") == table and e.get("column"):
                cols.append(e["column"])
        elif isinstance(e, str) and pl.get("table") == table:
            cols.append(e)
    if pl.get("column") and pl.get("table") == table:
        cols.append(pl["column"])
    if pl.get("child_column") and pl.get("child_table") == table:
        cols.append(pl["child_column"])
    if pl.get("from_column") and pl.get("table") == table:
        cols.append(pl["from_column"])
    if isinstance(pl.get("replace"), dict) and pl.get("table") == table:  # {column_not_to_use: column_to_use}
        cols += list(pl["replace"])
    for r in pl.get("relationships") or []:
        tables += [r[k] for k in ("child_table", "parent_table", "table_a", "table_b") if isinstance(r, dict) and r.get(k)]
    return tables, cols


def decision_problems(t: TableMap, decisions: list[dict[str, Any]]) -> list[str]:
    """Approved Stage 1 decisions about this table must be implemented, and nothing may contradict them."""
    p: list[str] = []
    referenced = set(t.decision_ids) | {d for c in t.columns for d in c.decision_ids}
    by_src = {c.source_column: c for c in t.columns if c.source_column}
    for d in decisions:
        pl = d.get("payload") or {}
        tables, cols = decision_targets(pl, t.source_table)
        if t.source_table not in tables:
            continue
        did, action = d["decision_id"], pl.get("action")
        if did not in referenced and action not in ("keep_as_is", "confirm_relationship", "reject_relationship",
                                                   "use_as_row_key", "keep_column"):
            p.append(f"approved decision {did} ({d.get('title')}: {action}) is not referenced by any column or the table")
        if action == "dedupe_keep_one":
            key = pl.get("key") or pl.get("key_columns") or []
            key = key if isinstance(key, list) else [key]
            if t.row_rule.action != "dedupe_keep_one" or (key and sorted(key) != sorted(t.row_rule.key)):
                p.append(f"decision {did} says keep one row per {key}, but the row rule is {t.row_rule.model_dump()}")
        if action == "keep_all_and_flag" and not any(c.transform.action == "duplicate_flag" for c in t.columns):
            p.append(f"decision {did} says keep all rows and add a duplicate flag, but no duplicate_flag column exists")
        if action == "keep_all_and_flag" and t.row_rule.action == "dedupe_keep_one":
            p.append(f"decision {did} says keep all rows, but the row rule removes duplicates")
        for col in cols:
            c = by_src.get(col)
            if c is None:
                continue
            want = {"convert_clock_to_decimal": "clock_to_decimal", "placeholder_to_null": "placeholder_to_null"}.get(action)
            if want and c.transform.action != want:
                p.append(f"decision {did} says {action} for {col}, but its transform is {c.transform.action}")
            if action == "drop_column" and not c.drop:
                p.append(f"decision {did} says drop {col}, but it is kept")
            if action == "keep_column" and c.drop:
                p.append(f"decision {did} says keep {col}, but it is dropped")
            if action in ("orphans_to_unknown", "placeholder_to_unknown") and col == pl.get("child_column"):
                tr = c.transform
                want_vals = {str(v).strip() for v in (pl.get("placeholder_values") or []) + (pl.get("values") or [])}
                ok_unmatched = (tr.action == "unmatched_to_null" and tr.parent_table == pl.get("parent_table")
                                and tr.parent_column == pl.get("parent_column"))
                ok_values = (tr.action == "placeholder_to_null" and want_vals and want_vals <= {v.strip() for v in tr.values}
                             and action == "placeholder_to_unknown")
                if not (ok_unmatched or ok_values):
                    p.append(f"decision {did} says {action} for {col} (parent {pl.get('parent_table')}."
                             f"{pl.get('parent_column')}), but its transform is {tr.action}"
                             + (f" with values {tr.values}" if tr.values else "")
                             + "; use unmatched_to_null with that parent"
                             + (f" or placeholder_to_null covering {sorted(want_vals)}" if action == "placeholder_to_unknown" else ""))
            if action == "use_other_column":
                use = (pl.get("replace") or {}).get(col) or (pl.get("use_column") if col == pl.get("from_column") else None)
                names = ({use.lower()} | {x.target_column.lower() for x in t.kept() if x.source_column == use}) if use else set()
                if use and not c.drop and not any(n in c.comment.lower() for n in names):
                    p.append(f"decision {did} says use {use} instead of {col}, but {col} is kept and its comment does not "
                             f"point to {use} (drop it, or say in its comment to use {use})")
            if action == "cast_type" and c.transform.action not in ("cast", "parse_timestamp", "parse_date"):
                p.append(f"decision {did} says store {col} as a typed value, but its transform is {c.transform.action}")
    return p
