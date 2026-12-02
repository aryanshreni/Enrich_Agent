"""Independent recomputation of profiler findings (Validator).

Every number a finding claims is recomputed with a different query shape from the profiler's
(GROUP BY / NOT EXISTS / count_if instead of hashed COUNT DISTINCT / LEFT JOIN / samples), so a
bug in one path shows up as a mismatch instead of being repeated. Generic: only the finding's own
table and column names are used.
"""
from __future__ import annotations

from typing import Any

from agents.validation.report import VCheck
from tools.readonly_sql import ReadOnlySql

SENTINEL_SQL = "('0','0.0','-1','-1.0','','null','none','n/a','na','nan','unknown')"
NUMERIC = {"TINYINT", "BYTE", "SMALLINT", "SHORT", "INT", "INTEGER", "BIGINT", "LONG", "FLOAT", "REAL",
           "DOUBLE", "DECIMAL", "NUMERIC"}


def q(ident: str) -> str:
    return "`" + ident.replace("`", "``") + "`"


def _fqn(facts: dict[str, Any], table: str) -> str:
    return f"{q(facts['catalog'])}.{q(facts['schema'])}.{q(table)}"


def _table(facts: dict[str, Any], table: str) -> dict[str, Any]:
    return next(t for t in facts["tables"] if t["table"] == table)


def _col_type(facts: dict[str, Any], table: str, column: str) -> str:
    return next(c["type"] for c in _table(facts, table)["columns"] if c["name"] == column)


def _one(sql: ReadOnlySql, text: str) -> dict[str, Any]:
    out = sql.run(text)
    return {k: (int(v) if v is not None and not isinstance(v, (str, bool)) and float(v).is_integer() else v)
            for k, v in zip(out["columns"], out["rows"][0])}


def _compare(fid: str, name: str, expected: dict[str, Any], actual: dict[str, Any], text: str) -> VCheck:
    diffs = {k: (expected[k], actual.get(k)) for k in expected if expected[k] != actual.get(k)}
    return VCheck(check_id=f"recompute:{fid}", category="recompute", name=name,
                  status="failed" if diffs else "passed", expected=expected, actual=actual,
                  detail=("mismatch " + ", ".join(f"{k}: claimed {a}, recomputed {b}" for k, (a, b) in diffs.items()))
                  if diffs else f"recomputed independently: {text[:300]}")


def recompute_finding(f: dict[str, Any], facts: dict[str, Any], sql: ReadOnlySql) -> VCheck:
    kind, fx, fid = f["kind"], f["facts"], f["finding_id"]
    try:
        if kind == "duplicate_key_values":
            t, c = f["tables"][0], q(fx["column"])
            text = (f"SELECT count(*) AS duplicated_values, coalesce(sum(n), 0) AS rows_with_duplicated_values FROM "
                    f"(SELECT {c}, count(*) AS n FROM {_fqn(facts, t)} WHERE {c} IS NOT NULL GROUP BY {c} HAVING count(*) > 1)")
            return _compare(fid, f"Duplicate values of {t}.{fx['column']}",
                            {k: fx[k] for k in ("duplicated_values", "rows_with_duplicated_values")}, _one(sql, text), text)
        if kind == "rows_identical_except_keys":
            t = f["tables"][0]
            keys = set(fx["unique_keys"])
            cols = [c["name"] for c in _table(facts, t)["columns"] if c["name"] not in keys] or \
                   [c["name"] for c in _table(facts, t)["columns"]]
            text = (f"SELECT coalesce(sum(n - 1), 0) AS rows FROM (SELECT count(*) AS n FROM {_fqn(facts, t)} "
                    f"GROUP BY to_json(struct({', '.join(q(c) for c in cols)})))")
            return _compare(fid, f"Rows identical apart from keys in {t}", {"rows": fx["rows"]}, _one(sql, text), text)
        if kind == "clock_like_decimal":
            t, c = f["tables"][0], q(fx["column"])
            text = (f"SELECT count_if(abs({c}) - CAST(abs({c}) AS BIGINT) > 0) AS fractional, "
                    f"count_if(abs({c}) - CAST(abs({c}) AS BIGINT) > 0.595) AS fraction_over_59 FROM {_fqn(facts, t)}")
            return _compare(fid, f"Hours.minutes pattern in {t}.{fx['column']}",
                            {k: fx[k] for k in ("fractional", "fraction_over_59")}, _one(sql, text), text)
        if kind in ("string_holds_numbers", "string_holds_dates"):
            t, c = f["tables"][0], q(fx["column"])
            key = "numeric_like" if kind == "string_holds_numbers" else "date_like"
            if key == "numeric_like":
                test = f"try_cast({c} AS DOUBLE) IS NOT NULL"
            else:  # any accepted text date form (OR of separate parses, not the profiler's coalesce)
                from agents.profiling.profiler import DATE_FORMATS
                test = " OR ".join([f"try_to_timestamp({c}) IS NOT NULL"]
                                   + [f"try_to_timestamp({c}, '{f}') IS NOT NULL" for f in DATE_FORMATS])
            text = f"SELECT count_if({test}) AS {key}, count_if({c} IS NOT NULL) AS nonnull FROM {_fqn(facts, t)}"
            return _compare(fid, f"Text column {t}.{fx['column']} parses as {key}",
                            {key: fx[key], "nonnull": fx["nonnull"]}, _one(sql, text), text)
        if kind == "mostly_null":
            t, c = f["tables"][0], q(fx["column"])
            text = f"SELECT count_if({c} IS NULL) AS nulls, count(1) AS row_count FROM {_fqn(facts, t)}"
            return _compare(fid, f"Empty values in {t}.{fx['column']}", {"nulls": fx["nulls"], "row_count": fx["row_count"]},
                            _one(sql, text), text)
        if kind == "code_fewer_values_than_label":
            t, c, lab = f["tables"][0], q(fx["column"]), q(fx["label_column"])
            text = (f"SELECT (SELECT count(*) FROM (SELECT {c} FROM {_fqn(facts, t)} WHERE {c} IS NOT NULL GROUP BY {c})) "
                    f"AS code_distinct, (SELECT count(*) FROM (SELECT {lab} FROM {_fqn(facts, t)} WHERE {lab} IS NOT NULL "
                    f"GROUP BY {lab})) AS label_distinct")
            return _compare(fid, f"Code {t}.{fx['column']} vs label {fx['label_column']}",
                            {k: fx[k] for k in ("code_distinct", "label_distinct")}, _one(sql, text), text)
        if kind in ("placeholder_key_values", "orphan_key_values", "clean_relationship", "join_to_non_unique_key"):
            return _recompute_relationship(f, facts, sql)
        if kind == "same_name_no_shared_values":
            child, parent = f["tables"]
            cc, pc = fid.split(":", 1)[1].split("->")
            text = (f"SELECT count(*) AS shared FROM (SELECT DISTINCT trim(CAST({q(cc.split('.', 1)[1])} AS STRING)) AS v "
                    f"FROM {_fqn(facts, child)} INTERSECT SELECT DISTINCT trim(CAST({q(pc.split('.', 1)[1])} AS STRING)) "
                    f"FROM {_fqn(facts, parent)})")
            return _compare(fid, f"No shared values {cc} / {pc}", {"shared": 0}, _one(sql, text), text)
    except Exception as e:  # a recompute that cannot run is itself a failure
        return VCheck(check_id=f"recompute:{fid}", category="recompute", name=f"Recompute {fid}", status="failed",
                      detail=f"could not recompute: {type(e).__name__}: {e}"[:500])
    return VCheck(check_id=f"recompute:{fid}", category="recompute", name=f"Recompute {fid}", status="warning",
                  detail=f"no independent recompute rule for kind {kind!r}")


def _recompute_relationship(f: dict[str, Any], facts: dict[str, Any], sql: ReadOnlySql) -> VCheck:
    fx, fid = f["facts"], f["finding_id"]
    ct, cc, pt, pc = fx["child_table"], fx["child_column"], fx["parent_table"], fx["parent_column"]
    numeric = _col_type(facts, ct, cc) in NUMERIC and _col_type(facts, pt, pc) in NUMERIC
    norm = (lambda x: f"CAST({x} AS DOUBLE)") if numeric else (lambda x: f"trim(CAST({x} AS STRING))")
    c, k = q(cc), q(pc)
    text = (f"WITH p AS (SELECT DISTINCT {norm(k)} AS v FROM {_fqn(facts, pt)} WHERE {k} IS NOT NULL), "
            f"c AS (SELECT {norm(c)} AS v, lower(trim(CAST({c} AS STRING))) IN {SENTINEL_SQL} AS s "
            f"FROM {_fqn(facts, ct)} WHERE {c} IS NOT NULL), "
            f"u AS (SELECT * FROM c WHERE NOT EXISTS (SELECT 1 FROM p WHERE p.v = c.v)) "
            f"SELECT (SELECT count(*) FROM c) AS child_rows, count(*) AS unmatched_rows, "
            f"count_if(s) AS sentinel_rows, count_if(NOT s) AS orphan_rows FROM u")
    got = _one(sql, text)
    ptext = (f"SELECT count(*) = count({k}) AND count({k}) = count(DISTINCT {k}) AS parent_key_is_unique "
             f"FROM {_fqn(facts, pt)}")
    got |= _one(sql, ptext)
    expected = {"child_rows": fx["child_rows"], "sentinel_rows": fx["sentinel_rows"], "orphan_rows": fx["orphan_rows"],
                "parent_key_is_unique": fx["parent_key_is_unique"]}
    return _compare(fid, f"Key match {ct}.{cc} -> {pt}.{pc}", expected, got, text)
