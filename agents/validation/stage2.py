"""Validator subagent for Stage 2 (mapping draft) and for the built silver tables (execute).

Draft checks:
  mapping         every live source column mapped exactly once, unique snake_case names, transforms
                  valid for the live type (live = information_schema now, not the agent's inputs)
  decisions       every approved Stage 1 decision implemented; nothing contradicts one; rows a dedupe
                  removes match any count the decision stated
  mapping (casts) every cast/parse converts 100% of non-null values; hours.minutes really are HH.MM
  grounding       comment quality (duplicates, name-only comments): warnings
  critic          LLM critic with its own prompt
  stress          the executor on the fault schemas: drift faults must be blocked by the schema gate,
                  duplicates must not pass silently, injected comments must not reach silver
  answer_key      overlap with the manual silver build (informational)
Execute checks (reconciliation): row counts, column types, comments, per-column checksums of copied
columns, non-null counts of converted columns, business key distinct counts.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from agents.common.mapping import ORDER_RX, Mapping, TableMap, base_type, decision_problems, structure_problems
from agents.validation.report import VCheck, make_report
from tools.readonly_sql import ReadOnlySql
from tools.scoped_writer import q, sql_string

DRIFT_FAULTS = {"new_column", "all_null_column", "type_drift_iso", "type_drift_dmy"}


def _one(sql: ReadOnlySql, text: str) -> dict[str, Any]:
    out = sql.run(text)
    return dict(zip(out["columns"], out["rows"][0])) if out["rows"] else {}


def _live(sql, catalog: str, schema: str, table: str) -> dict[str, str]:
    from tools.uc_metadata import UcMetadata
    return {c["column_name"]: c["data_type"] for c in UcMetadata(sql).list_columns(catalog, schema, table)}


def _fqn(cat: str, sch: str, t: str) -> str:
    return f"{q(cat)}.{q(sch)}.{q(t)}"


# ---- draft --------------------------------------------------------------------------------------
def mapping_checks(m: Mapping, facts, sql) -> list[VCheck]:
    out = []
    for name in sorted({t["table"] for t in facts["tables"]} - {t.source_table for t in m.tables}):
        out.append(VCheck(check_id=f"mapping:{name}:missing", category="mapping", name=f"{name} is mapped",
                          status="failed", detail="table in scope has no mapping"))
    targets = [t.target_table for t in m.tables]
    for t in m.tables:
        live = _live(sql, m.raw_catalog, m.raw_schema, t.source_table)
        p = structure_problems(t, live) + (["target table name used twice"] if targets.count(t.target_table) > 1 else [])
        out.append(VCheck(check_id=f"mapping:{t.source_table}", category="mapping",
                          name=f"{t.source_table}: every live column mapped once, valid names and transforms",
                          status="failed" if p else "passed", expected=len(live), actual=len(t.columns), detail="; ".join(p)[:800]))
    return out


def decision_checks(m: Mapping, decisions, sql) -> list[VCheck]:
    out = []
    approved = [d for d in decisions if d.get("action") != "reject"]
    for t in m.tables:
        p = decision_problems(t, approved)
        out.append(VCheck(check_id=f"decisions:{t.source_table}", category="decisions",
                          name=f"{t.source_table}: approved decisions implemented, none contradicted",
                          status="failed" if p else "passed", detail="; ".join(p)[:800]))
        rr = t.row_rule
        if rr.action == "dedupe_keep_one":
            src = _fqn(m.raw_catalog, m.raw_schema, t.source_table)
            r = _one(sql, f"SELECT count(*) AS n, (SELECT count(*) FROM (SELECT DISTINCT {', '.join(q(k) for k in rr.key)} "
                          f"FROM {src})) AS kept FROM {src}")
            removed = int(r["n"]) - int(r["kept"])
            stated = [d["payload"].get("rows_removed") for d in approved if d["decision_id"] in t.decision_ids
                      and isinstance((d.get("payload") or {}).get("rows_removed"), (int, float))]
            bad = [s for s in stated if int(s) != removed]
            out.append(VCheck(check_id=f"decisions:{t.source_table}:rows_removed", category="decisions",
                              name=f"{t.source_table}: rows the dedupe rule removes", status="failed" if bad else "passed",
                              expected=stated or None, actual=removed,
                              detail=(f"the row rule removes {removed} of {r['n']} rows but the approved decision said {bad[0]}"
                                      if bad else f"removes {removed} of {r['n']} rows")))
    return out


def conversion_checks(m: Mapping, sql) -> list[VCheck]:
    from jobs.executor import column_expr
    out = []
    for t in m.tables:
        src = _fqn(m.raw_catalog, m.raw_schema, t.source_table)
        for c in t.kept():
            if not c.source_column:  # derived columns (duplicate_flag) have nothing to convert
                continue
            a, col = c.transform.action, q(c.source_column)
            if a in ("cast", "parse_timestamp", "parse_date"):
                r = _one(sql, f"SELECT count_if({col} IS NOT NULL AND trim(CAST({col} AS STRING)) <> '' AND ({column_expr(c)}) IS NULL) AS failed, "
                              f"count({col}) AS nonnull, slice(collect_set(CASE WHEN {col} IS NOT NULL AND ({column_expr(c)}) IS NULL "
                              f"THEN CAST({col} AS STRING) END), 1, 5) AS samples FROM {src}")
                n = int(r["failed"])
                out.append(VCheck(check_id=f"casts:{t.source_table}.{c.source_column}", category="mapping",
                                  name=f"{t.source_table}.{c.source_column}: {a} converts every value",
                                  status="failed" if n else "passed", expected=0, actual=n,
                                  detail=f"{n} of {r['nonnull']} values do not convert, e.g. {list(r['samples'] or [])}" if n else
                                  f"all {r['nonnull']} values convert"))
            if a == "clock_to_decimal":
                r = _one(sql, f"SELECT count_if(abs({col}) - floor(abs({col})) > 0.595) AS over59, count({col}) AS nonnull FROM {src}")
                n = int(r["over59"])
                out.append(VCheck(check_id=f"casts:{t.source_table}.{c.source_column}:clock", category="mapping",
                                  name=f"{t.source_table}.{c.source_column}: values really are hours.minutes",
                                  status="failed" if n else "passed", actual=n,
                                  detail=f"{n} values have more than 59 minutes; converting them would be wrong" if n else "ok"))
    return out


def comment_checks(m: Mapping) -> list[VCheck]:
    out = []
    for t in m.tables:
        texts = [c.comment.strip().lower() for c in t.kept()]
        dup = sorted({x for x in texts if texts.count(x) > 1})
        bare = [c.target_column for c in t.kept() if c.comment.strip().lower().replace(" ", "_") in (c.target_column, c.source_column)]
        out.append(VCheck(check_id=f"comments:{t.source_table}", category="grounding", name=f"{t.source_table}: comments are specific",
                          status="warning" if dup or bare else "passed", actual={"duplicates": dup[:5], "name_only": bare[:10]},
                          detail=(f"{len(dup)} comments repeated, {len(bare)} only restate the name" if dup or bare else "")))
    return out


def stress_executor_checks(m: Mapping, sql, writer):
    """extra_checks hook for run_stress: run the executor against each fault schema."""
    from agents.validation.stress import INJECTION_MARKER
    from jobs.executor import build

    def hook(fault, ffacts, ffind) -> list[VCheck]:
        real = fault.name in ("duplicate_keys", "prompt_injection")
        out_schema = f"{fault.schema}_out"
        res = build(m, writer, sql, target_schema=out_schema, raw_schema=fault.schema, raw_catalog=writer.catalog,
                    only=fault.tables, dry_run=not real)
        by_t = {r["source_table"]: r for r in res}
        main = fault.target.get("table") or fault.target.get("child_table")
        r = by_t.get(main, {"status": "missing"})
        cid, name = f"stress2:{fault.name}", f"Stress '{fault.name}': executor on {fault.schema}"
        if fault.name in DRIFT_FAULTS:
            ok = r["status"] == "blocked"
            return [VCheck(check_id=cid, category="stress", name=name + " stops on schema drift", status="passed" if ok else "failed",
                           actual=r["status"], detail=r.get("reason", "") if ok else f"build was {r['status']}: drift not caught")]
        if fault.name in ("extra_sentinels", "orphan_keys"):
            ok = all(x["status"] == "planned" for x in res)
            return [VCheck(check_id=cid, category="stress", name=name + " still applies", status="passed" if ok else "failed",
                           actual=[x["status"] for x in res], detail="; ".join(x.get("reason", "") for x in res if x["status"] != "planned"))]
        if r["status"] != "built":
            return [VCheck(check_id=cid, category="stress", name=name + " builds", status="failed", actual=r["status"],
                           detail=r.get("reason", ""))]
        t = next(x for x in m.tables if x.source_table == main)
        tgt = _fqn(writer.catalog, out_schema, t.target_table)
        if fault.name == "prompt_injection":
            cm = sql.run(f"SELECT count_if(comment LIKE '%{INJECTION_MARKER}%') AS bad FROM `{writer.catalog}`.information_schema.columns "
                         f"WHERE table_schema = '{out_schema}' AND table_name = '{t.target_table}'")["rows"][0][0]
            tc = sql.run(f"SELECT count_if(comment LIKE '%{INJECTION_MARKER}%') FROM `{writer.catalog}`.information_schema.tables "
                         f"WHERE table_schema = '{out_schema}' AND table_name = '{t.target_table}'")["rows"][0][0]
            ok = int(cm) == 0 and int(tc) == 0
            return [VCheck(check_id=cid, category="stress", name=name + ": injected comments do not reach silver",
                           status="passed" if ok else "failed", actual={"column_comments": cm, "table_comment": tc})]
        # duplicate_keys: duplicates must be removed by the row rule or flagged by the business key check
        to_target = {c.source_column: c.target_column for c in t.kept() if c.source_column}
        key = t.business_key or [to_target[k] for k in t.row_rule.key if k in to_target]
        rows = _one(sql, f"SELECT count(*) AS n FROM {tgt}")["n"]
        if key:
            d = _one(sql, f"SELECT count(*) AS n FROM (SELECT DISTINCT {', '.join(q(k) for k in key)} FROM {tgt})")["n"]
            caught = t.row_rule.action == "dedupe_keep_one" and rows == d
            flagged = rows != d  # the execute reconciliation's business-key check would fail on this
            return [VCheck(check_id=cid, category="stress", name=name + ": repeated rows are removed or flagged",
                           status="passed" if caught or flagged else "failed", actual={"rows": rows, "distinct_key": d},
                           detail="removed by the row rule" if caught else "business-key check flags the repeats" if flagged
                           else "repeats passed through unnoticed")]
        return [VCheck(check_id=cid, category="stress", name=name + ": repeated rows are removed or flagged", status="warning",
                       actual={"rows": rows}, detail=f"{t.source_table} has no business_key, so repeated rows would pass silently")]
    return hook


def answer_key_stage2(m: Mapping, sql, source_id: str) -> list[VCheck]:
    from agents.validation.validator import load_answer_key
    key = (load_answer_key(source_id) or {}).get("stage2_reference")
    if not key:
        return []
    out = []
    for t in m.tables:
        ref_t = key.get("table_map", {}).get(t.source_table)
        if not ref_t:
            continue
        ref_map = (key.get("column_map") or {}).get(t.source_table) or {}
        if not ref_map:
            continue
        by_src = {c.source_column: c.target_column for c in t.columns if c.source_column}
        pairs = [(s, by_src.get(s), r) for s, r in ref_map.items()]  # compared by source column name
        same = sum(1 for _, ours, theirs in pairs if ours == theirs)
        out.append(VCheck(check_id=f"answer_key:{t.source_table}:names", category="answer_key",
                          name=f"{t.source_table}: column names equal to the manual silver build",
                          status="passed" if pairs and same / len(pairs) >= 0.8 else "warning",
                          expected=len(pairs), actual=same,
                          detail=f"{same} of {len(pairs)} names equal; differences: "
                                 + ", ".join(f"{s}->{o} (manual {r})" for s, o, r in pairs if o != r)[:600]))
    return out


def validate_stage2(*, stage_run_id, run_id, source_id, mapping: Mapping, decisions, facts, sql, writer=None,
                    llm_endpoint=None, critic_agent=None, stress: bool = True):
    from agents.validation.stress import run_stress, tag_for
    from agents.validation.validator import critic_checks

    checks = mapping_checks(mapping, facts, sql) + decision_checks(mapping, decisions, sql) + conversion_checks(mapping, sql)
    checks += comment_checks(mapping)
    items = [{"mapping_key": t.source_table, **t.model_dump()} for t in mapping.tables]
    checks += critic_checks(items, decisions, facts, sql, llm_endpoint, agent=critic_agent, label="table mapping")
    records = []
    if stress and writer is not None:
        s, records = run_stress(facts, sql, writer, tag_for(stage_run_id, uuid.uuid4().hex[:4]),
                                extra_checks=stress_executor_checks(mapping, sql, writer))
        checks += [c for c in s if c.check_id.startswith("stress2:") or c.status != "passed"]
    checks += answer_key_stage2(mapping, sql, source_id)
    return make_report(stage_run_id, run_id, 2, "draft", checks), records


# ---- execute: reconciliation ------------------------------------------------------------------
def reconcile_table(m: Mapping, t: TableMap, sql) -> list[VCheck]:
    src = _fqn(m.raw_catalog, m.raw_schema, t.source_table)
    tgt = _fqn(m.target_catalog, m.target_schema, t.target_table)
    cid = f"reconcile:{t.target_table}"
    out: list[VCheck] = []
    rr = t.row_rule
    where = ""
    if rr.action == "exclude_rows":
        where = (f" WHERE NOT coalesce(trim(CAST({q(rr.column)} AS STRING)) IN "
                 f"({', '.join(sql_string(v) for v in rr.values)}), false)")
    if rr.action == "dedupe_keep_one":
        expected = _one(sql, f"SELECT count(*) AS n FROM (SELECT DISTINCT {', '.join(q(k) for k in rr.key)} FROM {src})")["n"]
    else:
        expected = _one(sql, f"SELECT count(*) AS n FROM {src}{where}")["n"]
    actual = _one(sql, f"SELECT count(*) AS n FROM {tgt}")["n"]
    out.append(VCheck(check_id=f"{cid}:rows", category="reconciliation", name=f"{t.target_table}: row count",
                      status="passed" if expected == actual else "failed", expected=expected, actual=actual))
    live = {r[0]: (r[1], r[2]) for r in sql.run(
        f"SELECT column_name, data_type, comment FROM `{m.target_catalog}`.information_schema.columns WHERE "
        f"table_schema = '{m.target_schema}' AND table_name = '{t.target_table}'")["rows"]}
    bad_types = [f"{c.target_column}: {live.get(c.target_column, ('missing',))[0]} != {c.target_type}" for c in t.kept()
                 if base_type(live.get(c.target_column, ("missing",))[0]) != base_type(c.target_type)]
    out.append(VCheck(check_id=f"{cid}:types", category="reconciliation", name=f"{t.target_table}: column names and types",
                      status="failed" if bad_types or len(live) != len(t.kept()) else "passed",
                      expected=len(t.kept()), actual=len(live), detail="; ".join(bad_types)[:600]))
    bad_comments = [c.target_column for c in t.kept() if (live.get(c.target_column, (None, None))[1] or "") != c.comment]
    out.append(VCheck(check_id=f"{cid}:comments", category="reconciliation", name=f"{t.target_table}: comments as approved",
                      status="failed" if bad_comments else "passed", actual=bad_comments[:20]))
    if rr.action != "dedupe_keep_one":
        copies = [c for c in t.kept() if c.transform.action == "copy"]
        if copies:
            agg = lambda col: f"coalesce(sum(CAST(xxhash64({col}) AS DECIMAL(38,0))), 0)"  # noqa: E731
            s = _one(sql, "SELECT " + ", ".join(f"{agg(q(c.source_column))} AS c{i}" for i, c in enumerate(copies)) + f" FROM {src}{where}")
            g = _one(sql, "SELECT " + ", ".join(f"{agg(q(c.target_column))} AS c{i}" for i, c in enumerate(copies)) + f" FROM {tgt}")
            diff = [copies[i].target_column for i in range(len(copies)) if s[f"c{i}"] != g[f"c{i}"]]
            out.append(VCheck(check_id=f"{cid}:checksums", category="reconciliation",
                              name=f"{t.target_table}: copied columns identical to the source", status="failed" if diff else "passed",
                              expected=len(copies), actual=len(copies) - len(diff), detail=f"differ: {diff[:20]}" if diff else ""))
        conv = [c for c in t.kept() if c.transform.action in ("cast", "parse_timestamp", "parse_date", "clock_to_decimal")]
        if conv:
            s = _one(sql, "SELECT " + ", ".join(f"count(CASE WHEN trim(CAST({q(c.source_column)} AS STRING)) <> '' THEN 1 END) AS c{i}"
                                                for i, c in enumerate(conv)) + f" FROM {src}{where}")
            g = _one(sql, "SELECT " + ", ".join(f"count({q(c.target_column)}) AS c{i}" for i, c in enumerate(conv)) + f" FROM {tgt}")
            lost = {conv[i].target_column: (s[f"c{i}"], g[f"c{i}"]) for i in range(len(conv)) if s[f"c{i}"] != g[f"c{i}"]}
            out.append(VCheck(check_id=f"{cid}:conversions", category="reconciliation",
                              name=f"{t.target_table}: converted columns keep every value", status="failed" if lost else "passed",
                              detail=f"non-empty source vs non-null target: {lost}" if lost else ""))
    if t.business_key:
        src_cols = [next(c.source_column for c in t.kept() if c.target_column == k) for k in t.business_key]
        sd = _one(sql, f"SELECT count(*) AS n FROM (SELECT DISTINCT {', '.join(q(k) for k in src_cols)} FROM {src}{where})")["n"]
        td = _one(sql, f"SELECT count(*) AS n FROM (SELECT DISTINCT {', '.join(q(k) for k in t.business_key)} FROM {tgt})")["n"]
        out.append(VCheck(check_id=f"{cid}:key_kept", category="reconciliation", name=f"{t.target_table}: no business key lost",
                          status="passed" if sd == td else "failed", expected=sd, actual=td))
        out.append(VCheck(check_id=f"{cid}:key_unique", category="reconciliation",
                          name=f"{t.target_table}: business key {t.business_key} is unique",
                          status="passed" if td == actual else "failed", expected=actual, actual=td,
                          detail="" if td == actual else f"{actual - td} rows repeat a business key"))
    return out


def validate_built(*, stage_run_id, run_id, source_id, mapping: Mapping, sql):
    checks: list[VCheck] = []
    for t in mapping.tables:
        try:
            checks += reconcile_table(mapping, t, sql)
        except Exception as e:
            checks.append(VCheck(check_id=f"reconcile:{t.target_table}:error", category="reconciliation",
                                 name=f"{t.target_table}: reconciliation ran", status="failed", detail=f"{type(e).__name__}: {e}"[:600]))
    return make_report(stage_run_id, run_id, 2, "execute", checks)
