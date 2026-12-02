"""Turn profiler facts into a short, deterministic list of findings for the Stage 1 agent.

The full facts are large (hundreds of KB). The agent gets this compact list plus a table overview,
and drills into details with tools. Each finding has a stable id, a suggested risk tier, the facts
that triggered it and the query ids behind them. The packet must cover every high and medium
finding with a review card (checked in s1_profile.coverage_problems).

Generic by construction: rules look only at statistics, never at table or column names.
"""
from __future__ import annotations

from typing import Any

MOSTLY_NULL = 0.95


def _f(fid: str, kind: str, tier: str, tables: list[str], summary: str, facts: dict[str, Any], evidence: list[str]):
    return {"finding_id": fid, "kind": kind, "suggested_tier": tier, "tables": tables, "summary": summary,
            "facts": facts, "evidence_query_ids": evidence}


def build_findings(facts: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in facts["tables"]:
        name, n = t["table"], t["row_count"]
        for nk in t["near_keys"]:
            out.append(_f(
                f"dupkey:{name}.{nk['column']}", "duplicate_key_values", "high", [name],
                f"{nk['column']} is almost unique in {name} but {nk['duplicated_values']} values appear more than once "
                f"({nk['rows_with_duplicated_values']} rows); {nk['pure_copy_values']} of them are exact copies apart from "
                f"the unique key columns {t['candidate_keys']}.",
                {k: nk[k] for k in ("column", "duplicated_values", "rows_with_duplicated_values", "pure_copy_values",
                                    "sample_values")} | {"row_count": n, "unique_keys": t["candidate_keys"]},
                [nk["evidence"]]))
        if t.get("duplicate_rows_except_keys"):
            out.append(_f(
                f"duprows:{name}", "rows_identical_except_keys", "medium", [name],
                f"{t['duplicate_rows_except_keys']} rows in {name} are identical to another row in every column except the "
                f"unique key columns {t['candidate_keys']}.",
                {"rows": t["duplicate_rows_except_keys"], "row_count": n, "unique_keys": t["candidate_keys"],
                 "exact_duplicate_rows": t.get("exact_duplicate_rows")},
                [t["evidence"]["duplicates"]]))
        for c in t["columns"]:
            if c.get("clock_like"):
                out.append(_f(
                    f"clock:{name}.{c['name']}", "clock_like_decimal", "high", [name],
                    f"{name}.{c['name']} has {c['fractional']} non-whole values and none has a fractional part above .59, "
                    f"which is what hours.minutes values look like (7.30 meaning 7 h 30 min).",
                    {"column": c["name"], "fractional": c["fractional"], "fraction_over_59": c["fraction_over_59"],
                     "min": c.get("min"), "max": c.get("max"), "nonnull": c["nonnull"]},
                    [c["evidence"]]))
            if c["type"] == "STRING" and c["nonnull"]:
                for kind, k in (("string_holds_numbers", "numeric_like"), ("string_holds_dates", "date_like")):
                    if c.get(k) == c["nonnull"] - (c.get("empties") or 0) and c.get(k):
                        out.append(_f(
                            f"{k}:{name}.{c['name']}", kind, "low", [name],
                            f"{name}.{c['name']} is text but every non-empty value parses as a "
                            f"{'number' if k == 'numeric_like' else 'date or timestamp'}.",
                            {"column": c["name"], k: c[k], "nonnull": c["nonnull"], "empties": c.get("empties")}
                            | ({"date_formats": c["date_formats"]} if k == "date_like" and c.get("date_formats") else {}),
                            [c["evidence"]]))
                        break
            if n and c["nulls"] / n >= MOSTLY_NULL:
                out.append(_f(
                    f"null:{name}.{c['name']}", "mostly_null", "low", [name],
                    f"{name}.{c['name']} is empty in {c['nulls']} of {n} rows.",
                    {"column": c["name"], "nulls": c["nulls"], "row_count": n}, [c["evidence"]]))
        out += code_label_findings(t)

    for r in facts["relationships"]:
        pair = f"{r['child_table']}.{r['child_column']}->{r['parent_table']}.{r['parent_column']}"
        base = {k: r[k] for k in ("child_table", "child_column", "parent_table", "parent_column", "parent_key_is_unique",
                                  "child_rows", "matched_rows", "sentinel_rows", "orphan_rows", "orphan_distinct")}
        ev = [r["evidence"]["overlap"], r["evidence"]["unmatched"]]
        tables = [r["child_table"], r["parent_table"]]
        if r["sentinel_rows"]:
            vals = [u for u in r["unmatched_sample"] if u["sentinel"]]
            out.append(_f(f"sentinel:{pair}", "placeholder_key_values", "high", tables,
                          f"{r['sentinel_rows']} rows of {r['child_table']}.{r['child_column']} hold placeholder values "
                          f"{[v['value'] for v in vals]} that match no {r['parent_table']}.{r['parent_column']}.",
                          base | {"placeholder_values": vals}, ev))
        if r["orphan_rows"]:
            vals = [u for u in r["unmatched_sample"] if not u["sentinel"]]
            out.append(_f(f"orphan:{pair}", "orphan_key_values", "high", tables,
                          f"{r['orphan_rows']} rows of {r['child_table']}.{r['child_column']} ({r['orphan_distinct']} distinct "
                          f"values) have no matching {r['parent_table']}.{r['parent_column']}.",
                          base | {"orphan_values": vals, "sample_complete": r["unmatched_sample_complete"]}, ev))
        if not r["parent_key_is_unique"]:
            out.append(_f(f"nonunique_parent:{pair}", "join_to_non_unique_key", "medium", tables,
                          f"{r['child_table']}.{r['child_column']} joins to {r['parent_table']}.{r['parent_column']}, which is "
                          f"not unique, so a join can multiply rows until duplicates are resolved.", base, ev))
        if not (r["sentinel_rows"] or r["orphan_rows"]) and r["parent_key_is_unique"]:
            out.append(_f(f"join:{pair}", "clean_relationship", "low", tables,
                          f"Every {r['child_table']}.{r['child_column']} value matches a {r['parent_table']}."
                          f"{r['parent_column']}.", base, ev))
    for r in facts.get("rejected_candidates", []):
        pair = f"{r['child_table']}.{r['child_column']}->{r['parent_table']}.{r['parent_column']}"
        out.append(_f(f"nolink:{pair}", "same_name_no_shared_values", "low", [r["child_table"], r["parent_table"]],
                      f"{r['child_table']}.{r['child_column']} and {r['parent_table']}.{r['parent_column']} share a name but "
                      f"no values, so they are not treated as a relationship.",
                      {"child_rows": r["child_rows"]}, [r["evidence"]["overlap"]]))
    return out


def code_label_pairs(t: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(code column, label column) pairs by naming convention only: `<x>_code` next to `<x>`."""
    by_name = {c["name"].lower(): c for c in t["columns"]}
    return [(c, by_name[c["name"].lower()[:-5]]) for c in t["columns"]
            if c["name"].lower().endswith("_code") and c["name"].lower()[:-5] in by_name]


def code_label_findings(t: dict[str, Any]) -> list[dict[str, Any]]:
    """A code column with FEWER distinct values than its label column cannot identify the label: at least
    one code stands for several labels (e.g. a multi-value status stored as true/false). Added 2026-12-02
    after the Keka answer key showed the profiler missed BOOLEAN-coded statuses."""
    out = []
    name = t["table"]
    for code, label in code_label_pairs(t):
        cd, ld = code.get("distinct") or 0, label.get("distinct") or 0
        if code.get("nonnull") and label.get("nonnull") and 0 < cd < ld:
            out.append(_f(
                f"codelabel:{name}.{code['name']}", "code_fewer_values_than_label", "high", [name],
                f"{name}.{code['name']} ({code['type']}) has {cd} distinct values but its label column {label['name']} "
                f"has {ld}, so some codes stand for more than one label and the code cannot be used on its own.",
                {"column": code["name"], "label_column": label["name"], "code_type": code["type"], "code_distinct": cd,
                 "label_distinct": ld, "label_values": [v for v, _ in (label.get("top_values") or [])][:20]},
                [code["evidence"]]))
    return out


def table_overview(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """One line per table: size, keys and column names with types (no per-column statistics)."""
    return [{"table": t["table"], "comment": t.get("comment"), "row_count": t["row_count"],
             "unique_keys": t["candidate_keys"], "near_keys": [nk["column"] for nk in t["near_keys"]],
             "columns": [f"{c['name']}:{c['type']}" for c in t["columns"]]} for t in facts["tables"]]


def column_detail(facts: dict[str, Any], table: str, column: str | None = None) -> Any:
    """Drill-down tool: full statistics for one table, or one column."""
    t = next((x for x in facts["tables"] if x["table"] == table), None)
    if t is None:
        return {"error": f"unknown table {table}; known: {[x['table'] for x in facts['tables']]}"}
    if column is None:
        return {k: v for k, v in t.items() if k != "columns"} | {
            "columns": [{k: v for k, v in c.items() if k not in ("evidence", "top_values_evidence")} for c in t["columns"]]}
    c = next((x for x in t["columns"] if x["name"] == column), None)
    return c if c is not None else {"error": f"unknown column {column} in {table}"}
