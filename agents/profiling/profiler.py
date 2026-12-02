"""Stage 1 deterministic profiler: computes facts, never interprets them.

Everything here is generic: no table, column or domain names. The Stage 1 agent receives these
facts (each tied to the query_id that produced it) and turns them into review cards.

Facts per table:   row count; per column non-null, distinct, empties, zeros/negatives, min/max,
                   numeric-like and date-like strings, top values for low-cardinality columns;
                   candidate keys (unique, non-null) and near keys (id-like, >= near_key_ratio unique);
                   exact duplicate rows and rows duplicated on everything except the unique keys;
                   for each near key, how many duplicated values are pure copies.
Facts across tables: for each name-matched (child column -> parent key) pair, value overlap, orphan
                   values and sentinel-looking values (0, -1, empty).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from agents.common.config import Scope, _ident
from tools.readonly_sql import ReadOnlySql
from tools.uc_metadata import UcMetadata

NUMERIC = {"TINYINT", "BYTE", "SMALLINT", "SHORT", "INT", "INTEGER", "BIGINT", "LONG", "FLOAT", "REAL",
           "DOUBLE", "DECIMAL", "NUMERIC"}
FRACTIONAL = {"FLOAT", "REAL", "DOUBLE", "DECIMAL", "NUMERIC"}
TEMPORAL = {"DATE", "TIMESTAMP", "TIMESTAMP_NTZ"}
SIMPLE = NUMERIC | TEMPORAL | {"STRING", "BOOLEAN"}
SENTINELS = {"0", "0.0", "-1", "-1.0", "", "null", "none", "n/a", "na", "nan", "unknown"}
ID_TOKENS = {"id", "key", "code", "no", "number", "num"}
# Text date formats tried after the default ISO parse. Added 2026-12-01 after the Validator's
# type_drift_dmy stress test showed d/M/yyyy text dates went undetected.
DATE_FORMATS = ("d/M/yyyy[ H:mm[:ss]]", "M/d/yyyy[ H:mm[:ss]]", "yyyy/M/d[ H:mm[:ss]]", "d-M-yyyy[ H:mm[:ss]]")


def date_parse_expr(col: str) -> str:
    """Timestamp from text in the default ISO form or any DATE_FORMATS pattern (null if none parse)."""
    return "coalesce(" + ", ".join([f"try_to_timestamp({col})"] + [f"try_to_timestamp({col}, '{f}')" for f in DATE_FORMATS]) + ")"


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]


def is_id_like(name: str) -> bool:
    toks = tokens(name)
    return bool(toks) and (toks[-1] in ID_TOKENS or name.lower().endswith("id"))


def name_match(child_col: str, parent_key: str) -> bool:
    """Child column name refers to the parent key name (same name, or the key name with a prefix).
    Single-token keys such as `id` carry no meaning across tables, so they never match by name."""
    c, p = child_col.lower(), parent_key.lower()
    if len(tokens(p)) < 2:
        return False
    return c == p or c.endswith("_" + p)


def is_sentinel(value: Any) -> bool:
    return value is None or str(value).strip().lower() in SENTINELS


def q(ident: str) -> str:
    return "`" + ident.replace("`", "``") + "`"


def _plain(v: Any) -> Any:
    """Connector values -> JSON-safe Python (arrays arrive as numpy arrays; dates, decimals as objects)."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if hasattr(v, "tolist"):
        return _plain(v.tolist())
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def base_type(data_type: str) -> str:
    return re.split(r"[(<]", data_type.strip().upper(), maxsplit=1)[0]


@dataclass
class Profiler:
    sql: ReadOnlySql
    near_key_ratio: float = 0.95
    top_values_max_distinct: int = 20
    top_n: int = 10
    orphan_sample: int = 20
    queries: dict[str, str] = field(default_factory=dict)

    def _query(self, text: str) -> tuple[str, list[dict[str, Any]]]:
        out = self.sql.run(text)
        if out["truncated"]:
            raise RuntimeError(f"profiling query was truncated; raise ReadOnlySql.max_rows: {text[:200]}")
        self.queries[out["query_id"]] = text
        return out["query_id"], [dict(zip(out["columns"], (_plain(v) for v in r))) for r in out["rows"]]

    # ---- source --------------------------------------------------------------------------------
    def profile_source(self, catalog: str, schema: str, scope: Scope) -> dict[str, Any]:
        meta = UcMetadata(self.sql)
        tables = []
        for t in meta.list_tables(catalog, schema):
            if scope.selects(t["table_name"]):
                cols = meta.list_columns(catalog, schema, t["table_name"])
                tables.append(self.profile_table(catalog, schema, t, cols))
        pairs = self.relationships(tables)
        return {"catalog": catalog, "schema": schema, "tables": tables,
                "relationships": [r for r in pairs if r["matched_distinct"] > 0],
                "rejected_candidates": [r for r in pairs if r["matched_distinct"] == 0],  # same name, no shared values
                "queries": dict(self.queries)}

    # ---- one table -----------------------------------------------------------------------------
    def profile_table(self, catalog: str, schema: str, table: dict[str, Any], cols: list[dict[str, Any]]) -> dict[str, Any]:
        name = _ident(table["table_name"])
        fqn = f"{q(_ident(catalog))}.{q(_ident(schema))}.{q(name)}"
        columns = [{"name": c["column_name"], "data_type": c["data_type"], "type": base_type(c["data_type"]),
                    "comment": c.get("comment")} for c in cols]

        exprs = ["count(*) AS row_count"]
        for i, c in enumerate(columns):
            col, t = q(c["name"]), c["type"]
            exprs.append(f"count({col}) AS c{i}_nonnull")
            if t in SIMPLE:
                exprs.append(f"count(DISTINCT {col}) AS c{i}_distinct")
            if t in NUMERIC:
                exprs += [f"min({col}) AS c{i}_min", f"max({col}) AS c{i}_max",
                          f"count_if({col} = 0) AS c{i}_zeros", f"count_if({col} < 0) AS c{i}_negatives"]
                if t in FRACTIONAL:
                    # fractional parts never above .59 suggest a clock value (hours.minutes), not a decimal
                    exprs += [f"count_if({col} <> floor({col})) AS c{i}_fractional",
                              f"count_if(abs({col}) - floor(abs({col})) > 0.595) AS c{i}_fraction_over_59"]
            elif t in TEMPORAL:
                exprs += [f"min({col}) AS c{i}_min", f"max({col}) AS c{i}_max"]
            elif t == "STRING":
                exprs += [f"count_if(trim({col}) = '') AS c{i}_empties",
                          f"count(try_cast({col} AS DOUBLE)) AS c{i}_numeric_like",
                          f"count({date_parse_expr(col)}) AS c{i}_date_like",
                          f"count(try_to_timestamp({col})) AS c{i}_df_iso",
                          *[f"count(try_to_timestamp({col}, '{f}')) AS c{i}_df{j}" for j, f in enumerate(DATE_FORMATS)],
                          f"max(length({col})) AS c{i}_max_length"]
        stats_qid, rows = self._query(f"SELECT {', '.join(exprs)} FROM {fqn}")
        s = rows[0]
        n = int(s["row_count"])
        for i, c in enumerate(columns):
            for k in ("nonnull", "distinct", "min", "max", "zeros", "negatives", "empties", "numeric_like",
                      "date_like", "max_length", "fractional", "fraction_over_59"):
                if f"c{i}_{k}" in s:
                    v = s[f"c{i}_{k}"]
                    c[k] = v if k in ("min", "max") else (None if v is None else int(v))
            c["nulls"] = n - c["nonnull"]
            if f"c{i}_df_iso" in s and c.get("date_like"):
                # how many values each format parses, so Stage 2 can choose the cast
                c["date_formats"] = {"iso": int(s[f"c{i}_df_iso"] or 0),
                                     **{f: int(s.get(f"c{i}_df{j}") or 0) for j, f in enumerate(DATE_FORMATS)}}
            if c.get("fractional"):
                c["clock_like"] = c.get("fraction_over_59") == 0
            c["id_like"] = is_id_like(c["name"])
            c["evidence"] = stats_qid

        keys = [c["name"] for c in columns if n > 0 and c.get("distinct") == n and c["nonnull"] == n]
        near = [c["name"] for c in columns
                if c["id_like"] and c["name"] not in keys and c.get("distinct") and c["nonnull"]
                and c["distinct"] / c["nonnull"] >= self.near_key_ratio and c["distinct"] < c["nonnull"]]

        out: dict[str, Any] = {"table": name, "fqn": f"{catalog}.{schema}.{name}", "table_type": table.get("table_type"),
                               "comment": table.get("comment"), "row_count": n, "columns": columns,
                               "candidate_keys": keys, "near_keys": [], "evidence": {"stats": stats_qid}}
        if n == 0:
            return out

        all_cols = ", ".join(q(c["name"]) for c in columns)
        non_key = [c["name"] for c in columns if c["name"] not in keys] or [c["name"] for c in columns]
        non_key_cols = ", ".join(q(x) for x in non_key)
        dup_qid, d = self._query(
            f"SELECT count(*) - count(DISTINCT xxhash64(to_json(struct({all_cols})))) AS exact_duplicate_rows, "
            f"count(*) - count(DISTINCT xxhash64(to_json(struct({non_key_cols})))) AS duplicate_rows_except_keys "
            f"FROM {fqn}")
        out["exact_duplicate_rows"] = int(d[0]["exact_duplicate_rows"])
        out["duplicate_rows_except_keys"] = int(d[0]["duplicate_rows_except_keys"])
        out["evidence"]["duplicates"] = dup_qid

        for k in near:
            kq = q(k)
            qid, r = self._query(
                f"SELECT count(*) AS duplicated_values, sum(cnt) AS rows_with_duplicated_values, "
                f"count_if(variants = 1) AS pure_copy_values, slice(collect_list(CAST(k AS STRING)), 1, {self.top_n}) AS sample_values "
                f"FROM (SELECT {kq} AS k, count(*) AS cnt, count(DISTINCT xxhash64(to_json(struct({non_key_cols})))) AS variants "
                f"FROM {fqn} WHERE {kq} IS NOT NULL GROUP BY {kq} HAVING count(*) > 1)")
            r0 = r[0]
            out["near_keys"].append({"column": k, "duplicated_values": int(r0["duplicated_values"]),
                                     "rows_with_duplicated_values": int(r0["rows_with_duplicated_values"] or 0),
                                     "pure_copy_values": int(r0["pure_copy_values"] or 0),
                                     "sample_values": r0["sample_values"] or [], "evidence": qid})

        low = [c for c in columns if c["type"] in SIMPLE and c["type"] not in TEMPORAL
               and 0 < (c.get("distinct") or 0) <= self.top_values_max_distinct]
        if low:
            parts = [f"SELECT '{c['name']}' AS column_name, v, n FROM (SELECT CAST({q(c['name'])} AS STRING) AS v, count(*) AS n, "
                     f"row_number() OVER (ORDER BY count(*) DESC) AS rk FROM {fqn} GROUP BY {q(c['name'])}) WHERE rk <= {self.top_n}"
                     for c in low]
            qid, r = self._query(" UNION ALL ".join(parts))
            by_col: dict[str, list] = {}
            for row in r:
                by_col.setdefault(row["column_name"], []).append([row["v"], int(row["n"])])
            for c in low:
                c["top_values"] = sorted(by_col.get(c["name"], []), key=lambda x: -x[1])
                c["top_values_evidence"] = qid
        return out

    # ---- across tables -------------------------------------------------------------------------
    def relationships(self, tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parents = []
        for t in tables:
            cols = {c["name"]: c for c in t["columns"]}
            for k in t["candidate_keys"] + [nk["column"] for nk in t["near_keys"]]:
                if cols[k]["id_like"]:
                    parents.append((t, cols[k]))
        out = []
        for child in tables:
            for col in child["columns"]:
                if col["type"] not in SIMPLE or not col["nonnull"]:
                    continue
                for parent, key in parents:
                    if parent["table"] == child["table"] or not name_match(col["name"], key["name"]):
                        continue
                    out.append(self._overlap(child, col, parent, key))
        return out

    def _overlap(self, child, col, parent, key) -> dict[str, Any]:
        numeric = col["type"] in NUMERIC and key["type"] in NUMERIC
        norm = (lambda x: f"CAST({x} AS DOUBLE)") if numeric else (lambda x: f"trim(CAST({x} AS STRING))")
        cf = ".".join(q(p) for p in child["fqn"].split("."))
        pf = ".".join(q(p) for p in parent["fqn"].split("."))
        c, k = q(col["name"]), q(key["name"])
        cte = (f"WITH f AS (SELECT {norm(c)} AS v, CAST({c} AS STRING) AS raw, count(*) AS n FROM {cf} "
               f"WHERE {c} IS NOT NULL GROUP BY 1, 2), p AS (SELECT DISTINCT {norm(k)} AS v FROM {pf} WHERE {k} IS NOT NULL) ")
        qid, r = self._query(
            cte + "SELECT count(*) AS child_distinct, sum(f.n) AS child_rows, count_if(p.v IS NOT NULL) AS matched_distinct, "
                  "coalesce(sum(CASE WHEN p.v IS NOT NULL THEN f.n END), 0) AS matched_rows FROM f LEFT JOIN p ON f.v = p.v")
        s = {k2: int(v or 0) for k2, v in r[0].items()}
        oqid, orphans = self._query(
            cte + f"SELECT f.raw AS value, f.n AS rows FROM f LEFT ANTI JOIN p ON f.v = p.v ORDER BY f.n DESC, f.raw LIMIT {self.orphan_sample}")
        unmatched = [{"value": o["value"], "rows": int(o["rows"]), "sentinel": is_sentinel(o["value"])} for o in orphans]
        sentinel_rows = sum(u["rows"] for u in unmatched if u["sentinel"])
        unmatched_rows = s["child_rows"] - s["matched_rows"]
        return {
            "child_table": child["table"], "child_column": col["name"], "parent_table": parent["table"],
            "parent_column": key["name"], "parent_key_is_unique": key["name"] in parent["candidate_keys"],
            **s, "unmatched_rows": unmatched_rows, "sentinel_rows": sentinel_rows,
            "orphan_rows": unmatched_rows - sentinel_rows,
            "orphan_distinct": s["child_distinct"] - s["matched_distinct"] - sum(1 for u in unmatched if u["sentinel"]),
            "unmatched_sample": unmatched, "unmatched_sample_complete": len(orphans) < self.orphan_sample,
            "match_rate_rows": round(s["matched_rows"] / s["child_rows"], 4) if s["child_rows"] else None,
            "evidence": {"overlap": qid, "unmatched": oqid},
        }
