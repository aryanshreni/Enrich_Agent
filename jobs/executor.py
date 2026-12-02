"""Deterministic silver executor: turns an approved Stage 2 mapping into create-only tables.

Ports the manual build in notebook cells 17-18 (rename + comment every column, same rows) and adds
the approved transforms and row rules. Steps per table:
  1. schema gate: the live source must have exactly the columns and types the mapping was approved
     for; any drift (new, missing or retyped column) stops the build for that table (fail safe)
  2. CREATE TABLE <silver>.<target> COMMENT ... AS SELECT <expressions> FROM <raw> [QUALIFY/WHERE]
  3. COMMENT ON COLUMN for every column (the approved comment text)
All SQL is generated here from the closed set of transforms; nothing from the model is executed.
Writes go through ScopedWriter (create-only, approved schema only): an existing table makes the
build fail instead of being overwritten.
"""
from __future__ import annotations

from typing import Any

from agents.common.mapping import ORDER_RX, ColumnMap, Mapping, TableMap, base_type, result_type
from tools.scoped_writer import ScopedWriter, q, sql_string


def column_expr(c: ColumnMap, match_alias: str | None = None) -> str:
    t = c.transform
    src = q(c.source_column) if c.source_column else None
    if t.action == "unmatched_to_null":
        if not match_alias:
            raise ValueError("unmatched_to_null needs the parent-key join built by select_sql")
        return f"CASE WHEN {match_alias}.__k IS NULL THEN NULL ELSE {src} END"
    if t.action == "copy":
        return src
    if t.action == "cast":
        return f"try_cast({src} AS {t.to_type.upper()})"
    if t.action in ("parse_timestamp", "parse_date"):
        parsed = "coalesce(" + ", ".join(f"try_to_timestamp({src}, {sql_string(f)})" for f in t.formats) + ")"
        return parsed if t.action == "parse_timestamp" else f"to_date({parsed})"
    if t.action == "clock_to_decimal":
        return f"CAST(round(floor({src}) + ({src} - floor({src})) * 100 / 60, 4) AS DECIMAL(18,4))"
    if t.action == "placeholder_to_null":
        vals = ", ".join(sql_string(v) for v in t.values)
        return f"CASE WHEN trim(CAST({src} AS STRING)) IN ({vals}) THEN NULL ELSE {src} END"
    if t.action == "trim":
        return f"trim({src})"
    if t.action == "duplicate_flag":
        return f"count(*) OVER (PARTITION BY {', '.join(q(k) for k in t.key)}) > 1"
    raise ValueError(f"unknown transform {t.action}")


def select_sql(t: TableMap, raw_catalog: str, raw_schema: str) -> str:
    joins, aliases = [], {}
    for i, c in enumerate(c for c in t.kept() if c.transform.action == "unmatched_to_null"):
        a = f"__m{i}"
        aliases[c.target_column] = a
        parent = f"{q(raw_catalog)}.{q(raw_schema)}.{q(c.transform.parent_table)}"
        pk = q(c.transform.parent_column)
        # DISTINCT keys: the join can never add rows; blanks never match
        joins.append(f" LEFT JOIN (SELECT DISTINCT trim(CAST({pk} AS STRING)) AS __k FROM {parent} WHERE {pk} IS NOT NULL "
                     f"AND trim(CAST({pk} AS STRING)) <> '') {a} ON {a}.__k = trim(CAST(__src.{q(c.source_column)} AS STRING))")
    cols = ", ".join(f"{column_expr(c, aliases.get(c.target_column))} AS {q(c.target_column)}" for c in t.kept())
    src = f"{q(raw_catalog)}.{q(raw_schema)}.{q(t.source_table)}"
    sql = f"SELECT {cols} FROM {src} __src" + "".join(joins) if joins else f"SELECT {cols} FROM {src}"
    rr = t.row_rule
    if rr.action == "exclude_rows":
        vals = ", ".join(sql_string(v) for v in rr.values)
        sql += f" WHERE NOT coalesce(trim(CAST({q(rr.column)} AS STRING)) IN ({vals}), false)"
    if rr.action == "dedupe_keep_one":
        order = ", ".join(f"{q(ORDER_RX.match(o).group(1))}{(' ' + o.split(None, 1)[1]) if ' ' in o.strip() else ''}"
                          for o in rr.order_by)
        sql += f" QUALIFY row_number() OVER (PARTITION BY {', '.join(q(k) for k in rr.key)} ORDER BY {order}) = 1"
    return sql


def schema_drift(t: TableMap, live: dict[str, str]) -> list[str]:
    """Differences between the columns the mapping was approved for and the live source."""
    approved = {c.source_column: c.source_type for c in t.columns if c.source_column}
    out = [f"new source column {c!r} ({live[c]}) is not in the approved mapping" for c in live if c not in approved]
    out += [f"approved source column {c!r} no longer exists" for c in approved if c not in live]
    out += [f"source column {c!r} changed type from {approved[c]} to {live[c]}" for c in approved
            if c in live and approved[c] and base_type(approved[c]) != base_type(live[c])]
    return out


def live_columns(sql, catalog: str, schema: str, table: str) -> dict[str, str]:
    from tools.uc_metadata import UcMetadata

    return {c["column_name"]: c["data_type"] for c in UcMetadata(sql).list_columns(catalog, schema, table)}


def build(mapping: Mapping, writer: ScopedWriter, sql, target_schema: str | None = None,
          raw_schema: str | None = None, only: list[str] | None = None, dry_run: bool = False,
          raw_catalog: str | None = None) -> list[dict[str, Any]]:
    """Build every table of the mapping. Returns one result per table (status built | blocked | failed).
    raw_schema / target_schema override the mapping's (used by stress tests on fault schemas)."""
    tgt = target_schema or mapping.target_schema
    raw = raw_schema or mapping.raw_schema
    rc = raw_catalog or mapping.raw_catalog
    results = []
    if not dry_run:
        writer.execute(f"CREATE SCHEMA IF NOT EXISTS {q(writer.catalog)}.{q(tgt)} COMMENT "
                       + sql_string(f"Silver tables for source {mapping.source_id}, built by the executor from an "
                                    f"approved Stage 2 mapping (run {mapping.run_id})."))
    for t in mapping.tables:
        if only and t.source_table not in only:
            continue
        res: dict[str, Any] = {"source_table": t.source_table, "target": f"{writer.catalog}.{tgt}.{t.target_table}"}
        try:
            drift = schema_drift(t, live_columns(sql, rc, raw, t.source_table))
            if drift:
                results.append(res | {"status": "blocked", "reason": "schema drift: " + "; ".join(drift)})
                continue
            body = select_sql(t, rc, raw)
            res["sql"] = body
            if dry_run:
                results.append(res | {"status": "planned"})
                continue
            writer.execute(f"CREATE TABLE {q(writer.catalog)}.{q(tgt)}.{q(t.target_table)} COMMENT "
                           f"{sql_string(t.comment)} AS {body}")
            for c in t.kept():
                writer.execute(f"COMMENT ON COLUMN {q(writer.catalog)}.{q(tgt)}.{q(t.target_table)}.{q(c.target_column)} "
                               f"IS {sql_string(c.comment)}")
            results.append(res | {"status": "built", "columns": len(t.kept()),
                                  "types": {c.target_column: result_type(c) for c in t.kept()}})
        except Exception as e:
            results.append(res | {"status": "failed", "reason": f"{type(e).__name__}: {e}"[:800]})
    return results
