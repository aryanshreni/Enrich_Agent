"""Stage 3 Validator: independent checks on a draft glossary (gate input) and on the written rows.

Draft checks (blocking unless noted):
  objects   : every column mapping exists in the LIVE silver schema (information_schema, not the mapping)
  coverage  : every required column (business keys + numeric non-key columns) is mapped or waived
  mapping   : no duplicate terms, no synonym used twice or equal to another term, roles resolve
  evidence  : every card's evidence query re-runs to the rows shown
  critic    : an LLM reviewer checks definitions and caveats against the data (blocker = a wrong fact)
Written checks (after execute): control.glossary has exactly the approved terms for this run, each
mapping resolves in the live schema.
There is no held-out glossary answer key, so no answer_key category here.
"""
from __future__ import annotations

import json
import re
from typing import Any

from agents.validation.report import VCheck, make_report
from agents.validation.validator import critic_checks, evidence_checks, parse_items
from tools.glossary import norm_term, term_id

STAGE = 3


def live_columns(sql, catalog: str, schema: str) -> dict[str, set[str]]:
    out = sql.run(f"SELECT table_name, column_name FROM `{catalog}`.information_schema.columns "
                  f"WHERE table_schema = '{schema}'")
    cols: dict[str, set[str]] = {}
    for t, c in out["rows"]:
        cols.setdefault(t, set()).add(c)
    return cols


def object_checks(glossary, live: dict[str, set[str]]) -> list[VCheck]:
    out = []
    for t in glossary.terms:
        bad = [f"{m.table_name}.{m.column_name}" for m in t.column_mappings
               if m.column_name not in live.get(m.table_name, set())]
        out.append(VCheck(check_id=f"objects:{t.norm()}", category="objects", name=f"{t.term}: mapped columns exist in silver",
                          status="failed" if bad else "passed", expected=len(t.column_mappings),
                          actual=len(t.column_mappings) - len(bad), detail=f"missing: {bad}" if bad else ""))
    return out


def coverage_checks(glossary, cat) -> list[VCheck]:
    from agents.stages.s3_glossary import required_columns

    covered = {(m.table_name, m.column_name) for t in glossary.terms for m in t.column_mappings}
    waived = {(w.table_name, w.column_name) for w in glossary.waivers}
    req = required_columns(cat)
    missing = [f"{t}.{c}" for t, c in req if (t, c) not in covered | waived]
    stray = [f"{w.table_name}.{w.column_name}" for w in glossary.waivers if (w.table_name, w.column_name) not in set(req)]
    return [VCheck(check_id="coverage:required", category="coverage", name="Key and numeric columns are covered or waived",
                   status="failed" if missing else "passed", expected=len(req), actual=len(req) - len(missing),
                   detail=f"not covered: {missing[:40]}" if missing else f"{len(covered & set(req))} mapped, {len(waived)} waived"),
            VCheck(check_id="coverage:waivers", category="coverage", name="Waivers only name required columns",
                   status="failed" if stray else "passed", detail=f"unexpected: {stray}" if stray else "")]


def consistency_checks(glossary) -> list[VCheck]:
    seen: dict[str, str] = {}
    dups = []
    for t in glossary.terms:
        for name in [t.term, *t.synonyms]:
            n = norm_term(name)
            if n in seen and seen[n] != t.term:
                dups.append(f"{name!r} used by {seen[n]!r} and {t.term!r}")
            seen.setdefault(n, t.term)
    terms = [t.norm() for t in glossary.terms]
    dup_terms = sorted({x for x in terms if terms.count(x) > 1})
    entities = {t.norm() for t in glossary.terms if t.kind == "entity"}
    bad_roles = [t.term for t in glossary.terms if t.kind == "role" and norm_term(t.role_of or "") not in entities]
    return [VCheck(check_id="mapping:unique_terms", category="mapping", name="Each term appears once",
                   status="failed" if dup_terms else "passed", detail=str(dup_terms) if dup_terms else ""),
            VCheck(check_id="mapping:synonyms", category="mapping", name="No name or synonym is shared by two terms",
                   status="failed" if dups else "passed", detail="; ".join(dups[:20])),
            VCheck(check_id="mapping:roles", category="mapping", name="Every role term plays an entity term",
                   status="failed" if bad_roles else "passed", detail=f"unresolved: {bad_roles}" if bad_roles else "")]


_NO_COLUMN = re.compile(r"\b(has no|no such|does not have|doesn't have|missing)\b[^.]{0,40}\bcolumn", re.I)


def _critic_agent(glossary, sql, live: dict[str, set[str]], endpoint: str):
    """Critic tools: read-only SQL on silver plus the LIVE column list (so it never guesses columns)."""
    from agents.common.llm import Tool, ToolAgent

    def run_sql(query: str) -> dict[str, Any]:
        out = sql.run(query)
        return {"query_id": out["query_id"], "columns": out["columns"], "rows": out["rows"][:50], "truncated": out["truncated"]}

    def get_table(table: str) -> dict[str, Any]:
        return {"table": table, "columns": sorted(live[table])} if table in live else {"error": f"tables: {sorted(live)}"}

    fq = f"{glossary.silver_catalog}.{glossary.silver_schema}"
    obj = {"type": "object"}
    tools = [Tool("run_sql", f"Run one read-only SELECT against {fq}.<table> (fully qualified).",
                  {**obj, "properties": {"query": {"type": "string"}}, "required": ["query"]}, run_sql),
             Tool("get_table", "The live column names of one silver table (authoritative).",
                  {**obj, "properties": {"table": {"type": "string"}}, "required": ["table"]}, get_table)]
    return ToolAgent(endpoint=endpoint, tools=tools, max_turns=60, max_repair_attempts=2)


def ground_critic(checks: list[VCheck], glossary, live: dict[str, set[str]]) -> list[VCheck]:
    """A critic blocker that says a mapped column does not exist is overruled when every mapping of
    that term resolves in the live schema (the deterministic objects check is authoritative)."""
    ok = {f"term:{t.norm().replace(' ', '_')}" for t in glossary.terms
          if all(m.column_name in live.get(m.table_name, set()) for m in t.column_mappings)}
    for c in checks:
        key = c.check_id.split(":", 1)[1].rsplit(":", 1)[0] if c.check_id.startswith("critic:") else ""
        if c.status == "failed" and key in ok and _NO_COLUMN.search(c.detail or ""):
            c.status = "warning"
            c.detail = "[overruled: every mapped column exists in information_schema] " + (c.detail or "")
    return checks


def stage3_critic(glossary, sql, endpoint: str | None, agent=None, live: dict[str, set[str]] | None = None) -> list[VCheck]:
    """Reuse the shared critic: items are the terms; it must check facts in definitions/caveats."""
    if agent is None and endpoint and live is not None:
        agent = _critic_agent(glossary, sql, live, endpoint)
    items = [{"item_key": f"term:{t.norm().replace(' ', '_')}", "term": t.term, "kind": t.kind, "definition": t.definition,
              "alternative_definition": t.alternative_definition, "caveats": t.caveats, "synonyms": t.synonyms,
              "role_of": t.role_of, "maps_to": [f"{m.table_name}.{m.column_name}" for m in t.column_mappings]}
             for t in glossary.terms]
    facts = {"catalog": glossary.silver_catalog, "schema": glossary.silver_schema, "tables": []}
    findings = [{"note": "Glossary review: a blocker is a definition, caveat or mapping that the data contradicts "
                         "(wrong unit, wrong population, wrong meaning of a status value, a role mapped to the wrong "
                         "column). Wording preferences are not issues."}]
    out = critic_checks(items, findings, facts, sql, endpoint, agent=agent, label="glossary term")
    return ground_critic(out, glossary, live) if live is not None else out


def validate_stage3(*, stage_run_id: str, run_id: str, glossary, cat, card_rows, sql, llm_endpoint: str | None,
                    critic_agent=None):
    live = live_columns(sql, glossary.silver_catalog, glossary.silver_schema)
    cards, _ = parse_items(card_rows)
    ev, _ = evidence_checks(cards, sql)
    checks = (object_checks(glossary, live) + coverage_checks(glossary, cat) + consistency_checks(glossary) + ev
              + stage3_critic(glossary, sql, llm_endpoint, agent=critic_agent, live=live))
    return make_report(stage_run_id, run_id, STAGE, "draft", checks)


def validate_written(*, stage_run_id: str, run_id: str, glossary, rows: list[dict[str, Any]], sql):
    live = live_columns(sql, glossary.silver_catalog, glossary.silver_schema)
    want = {term_id(glossary.source_id, t.term): t for t in glossary.terms}
    got = {r["term_id"]: r for r in rows if r["approval_status"] == "approved"}
    missing, extra = sorted(set(want) - set(got)), sorted(set(got) - set(want))
    stale = [k for k in want if k in got and got[k]["run_id"] != run_id]
    checks = [VCheck(check_id="reconciliation:terms", category="reconciliation", name="Approved terms written to control.glossary",
                     status="failed" if (missing or extra or stale) else "passed", expected=len(want), actual=len(got),
                     detail=json.dumps({"missing": missing[:20], "extra": extra[:20], "other_run": stale[:20]}))]
    for k, t in want.items():
        r = got.get(k)
        if r is None:
            continue
        maps = [(m["table_name"], m["column_name"]) for m in (r.get("column_mappings") or [])]
        bad = [f"{a}.{b}" for a, b in maps if b not in live.get(a, set())]
        same = sorted(maps) == sorted((m.table_name, m.column_name) for m in t.column_mappings)
        checks.append(VCheck(check_id=f"reconciliation:{k}", category="reconciliation",
                             name=f"{t.term}: stored mappings equal the approved ones and resolve",
                             status="passed" if same and not bad else "failed",
                             detail="" if same and not bad else f"same={same} unresolved={bad}"))
    return make_report(stage_run_id, run_id, STAGE, "execute", checks)
