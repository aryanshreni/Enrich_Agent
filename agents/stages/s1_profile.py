"""Stage 1 Profile: facts (deterministic) -> review packet (LLM) -> approved profile decisions.

draft   : profile the registered scope, build findings, have the agent write the review packet,
          check it, store packet + facts in the Volume and one review_cards row per card/bulk item.
execute : after the gate is approved, collect the chosen options into approved_profile.json,
          write it to the Volume, commit it to Git and record the decisions in the library.

Nothing here names a table or column; the agent sees only what the profiler found.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from agents.common.config import SourceConfig, load_source_config
from pydantic import BaseModel

from agents.common.packet import BulkItem, ReviewCard, ReviewPacket
from agents.common.store import ControlStore, now
from agents.profiling.findings import build_findings, column_detail, table_overview
from agents.profiling.profiler import Profiler
from tools.readonly_sql import ReadOnlySql

STAGE = 1
AGENT_SQL_ROWS = 50

# The executor and Stage 2 read option payloads; every payload names one of these actions.
ACTIONS = {
    "use_as_row_key": "Use the given column(s) as the row identifier of a table",
    "dedupe_keep_one": "Keep one row per key value; payload names the key and which copy to keep",
    "keep_all_and_flag": "Keep every row and add a flag column marking duplicates",
    "placeholder_to_unknown": "Treat placeholder key values (e.g. 0) as 'not assigned': map to an Unknown member",
    "placeholder_to_null": "Treat placeholder key values as missing (null)",
    "orphans_to_unknown": "Keep rows whose key has no match and link them to an Unknown member",
    "exclude_rows": "Leave the affected rows out of the modelled data",
    "keep_as_is": "Make no change",
    "convert_clock_to_decimal": "Convert hours.minutes values to decimal hours (7.30 -> 7.5)",
    "use_other_column": "Use a different column that holds the same measure correctly",
    "cast_type": "Store a text column as number/date/timestamp",
    "drop_column": "Leave a column out of the modelled data",
    "keep_column": "Keep a column even though it is mostly empty",
    "confirm_relationship": "Join these columns in the model",
    "reject_relationship": "Do not join these columns",
}

SYSTEM_PROMPT = """You are the Stage 1 (Profile) agent of a semantic layer builder. A deterministic profiler
has already computed facts about a raw source and turned them into findings. Your job: turn the findings
into a review packet that a business data owner and a data engineer can decide on quickly and correctly.

Rules
1. Facts come only from the findings, the profile tool and queries you run. Never invent numbers.
2. One decision per card. Group findings that are one decision (e.g. duplicate key values, duplicate
   rows and the joins they affect in the same table usually form one dedup decision). List every finding
   a card resolves in finding_ids.
3. Every high and medium finding must be in a card. Low findings go in bulk_items (several findings
   per item is fine; list them all in finding_ids). Every finding must be covered exactly once overall.
4. Risk tiers: high = changes counts, totals or joins; medium = needs a judgement but limited impact.
   Never put a low-risk item in a card.
5. Evidence: at least one item per card with real sample rows. Run read-only queries with run_sql to
   fetch up to 10 illustrative rows (e.g. the duplicated rows side by side, rows holding placeholder
   keys, orphan rows). Copy query_id and sql exactly as returned by run_sql. Keep rows small: pick the
   columns that show the point. Profiler aggregate queries listed in a finding may also be cited, but
   only through run_sql output you actually received.
6. Options: 2 to 4, labelled A-D, each with pros, cons and what happens next. Exactly one recommended,
   with a reason and confidence. Each option's payload must include "action" (one of the allowed
   actions below) plus the tables/columns/values it applies to, so code can apply it without guessing.
   Column sets are explicit JSON lists of existing column names (never free text such as "all columns
   except id"). If you give generated_code, it must do exactly what the payload says, and any count you
   state for an option (e.g. rows removed) must be what that code would actually do: check it with run_sql.
7. Business view (title, summary.business, why_it_matters.business, narratives, option texts, check
   explanations, recommendation reason): plain language, no SQL, no code, no column-type jargon
   without a definition in term_definitions. Name tables and columns in backticks only where needed.
   Titles are questions. Technical view (summary.technical, why_it_matters.technical, evidence sql,
   statistics, generated_code): precise details for the engineer.
8. Investigate before recommending: for duplicates, check which columns differ and whether copies are
   identical; for placeholder keys, check what else the rows contain (e.g. hours on them); for orphan
   keys, check how much data hangs on them; for hours.minutes columns, compare with any similar column.
9. Build the packet piece by piece: submit each card with add_card and each bulk item with
   add_bulk_item (one JSON object per call, as a string). Each call is checked immediately; fix and
   resubmit any rejected piece (same card_key / item_key replaces it). The reply lists findings still
   uncovered. When nothing is uncovered, answer with ONLY this JSON (no prose, no code fences):
   {{"stage_summary": "...", "unlocks": "..."}}

Allowed payload actions:
{actions}

ReviewCard JSON schema (add_card):
{card_schema}

BulkItem JSON schema (add_bulk_item):
{bulk_schema}
"""


class PacketHeader(BaseModel):
    stage_summary: str
    unlocks: str


def _user_message(cfg: SourceConfig, run_id: str, artifact_path: str, overview: list, findings: list,
                  rejections: list[str]) -> str:
    parts = [
        f"run_id: {run_id}\nstage: 1\nartifact_path: {artifact_path}",
        f"Source description (from the person who registered it):\n{cfg.description}",
        "Questions the business wants answered:\n" + "\n".join(f"- {q}" for q in cfg.seed_questions or ["(none given)"]),
        "Tables in scope:\n" + json.dumps(overview),
        "Findings (cover every one):\n" + json.dumps(findings),
    ]
    if rejections:
        parts.append("A previous draft of this gate was rejected. Address these reasons:\n" + "\n".join(f"- {r}" for r in rejections))
    parts.append("In the final answer, stage_summary says in one or two sentences what this gate decides, and "
                 "unlocks says what the next stage (Enrich: building clean silver tables) will do with these decisions.")
    return "\n\n".join(parts)


class PacketBuilder:
    """Collects cards and bulk items submitted by the agent, checking each one as it arrives."""

    def __init__(self, findings: list[dict[str, Any]], sql: ReadOnlySql):
        self.known = {f["finding_id"]: f for f in findings}
        self.sql = sql
        self.cards: dict[str, ReviewCard] = {}
        self.bulk: dict[str, BulkItem] = {}

    def uncovered(self) -> list[str]:
        covered = {fid for c in self.cards.values() for fid in c.finding_ids}
        covered |= {fid for b in self.bulk.values() for fid in b.finding_ids}
        return [fid for fid in self.known if fid not in covered]

    def _reply(self, kind: str, key: str, problems: list[str]) -> dict[str, Any]:
        if problems:
            return {"accepted": False, kind: key, "problems": problems}
        return {"accepted": True, kind: key, "cards": len(self.cards), "bulk_items": len(self.bulk),
                "uncovered_findings": self.uncovered()}

    def add_card(self, card_json: str) -> dict[str, Any]:
        card = ReviewCard.model_validate_json(_strip(card_json))  # schema errors go back to the model
        problems = card_problems(card, self.known, self.sql)
        problems += [f"finding {fid!r} is already covered by card {k!r}" for k, c in self.cards.items()
                     if k != card.card_key for fid in card.finding_ids if fid in c.finding_ids]
        problems += [f"finding {fid!r} is already covered by bulk item {k!r}" for k, b in self.bulk.items()
                     for fid in card.finding_ids if fid in b.finding_ids]
        if card.risk_tier.value == "low":
            problems.append("low-risk items must be submitted with add_bulk_item")
        if not problems:
            self.cards[card.card_key] = card
        return self._reply("card_key", card.card_key, problems)

    def add_bulk_item(self, item_json: str) -> dict[str, Any]:
        item = BulkItem.model_validate_json(_strip(item_json))
        problems = [f"unknown finding_id {fid!r}" for fid in item.finding_ids if fid not in self.known]
        problems += [f"finding {fid!r} is {self.known[fid]['suggested_tier']} risk; put it in a card"
                     for fid in item.finding_ids if fid in self.known and self.known[fid]["suggested_tier"] != "low"]
        problems += [f"finding {fid!r} is already covered by {k!r}" for k, x in {**self.cards, **self.bulk}.items()
                     if k != item.item_key for fid in item.finding_ids if fid in x.finding_ids]
        if not item.finding_ids:
            problems.append("bulk item lists no finding_ids")
        if not problems:
            self.bulk[item.item_key] = item
        return self._reply("item_key", item.item_key, problems)

    def remove(self, key: str) -> dict[str, Any]:
        removed = self.cards.pop(key, None) or self.bulk.pop(key, None)
        return {"removed": removed is not None, "uncovered_findings": self.uncovered()}

    def assemble(self, header: PacketHeader, run_id: str, artifact_path: str) -> ReviewPacket:
        return ReviewPacket(run_id=run_id, stage=STAGE, artifact_path=artifact_path, stage_summary=header.stage_summary,
                            unlocks=header.unlocks, cards=list(self.cards.values()), bulk_items=list(self.bulk.values()))


def _strip(text: Any) -> str:
    if isinstance(text, (dict, list)):  # some models pass the object instead of a string
        return json.dumps(text)
    t = str(text).strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rstrip().removesuffix("```")
    return t.strip()


def make_tools(facts: dict[str, Any], sql: ReadOnlySql, builder: PacketBuilder | None = None):
    from agents.common.llm import Tool

    def run_sql(query: str) -> dict[str, Any]:
        out = sql.run(query)
        rows = out["rows"][:AGENT_SQL_ROWS]
        return {"query_id": out["query_id"], "sql": sql.log.entries[out["query_id"]]["sql"], "columns": out["columns"],
                "rows": rows, "truncated": out["truncated"] or len(out["rows"]) > AGENT_SQL_ROWS}

    def get_profile(table: str, column: str | None = None) -> Any:
        return column_detail(facts, table, column)

    fq = f"{facts['catalog']}.{facts['schema']}"
    return [
        Tool("run_sql", f"Run one read-only SELECT against the raw source ({fq}.<table>). Use fully qualified "
                        f"names. Returns query_id, sql, columns and up to {AGENT_SQL_ROWS} rows.",
             {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}, run_sql),
        Tool("get_profile", "Full profiler statistics for a table, or for one column of it.",
             {"type": "object", "properties": {"table": {"type": "string"}, "column": {"type": "string"}},
              "required": ["table"]}, get_profile),
    ] + ([] if builder is None else [
        Tool("add_card", "Submit (or replace, by card_key) one review card. Argument: the card as a JSON string.",
             {"type": "object", "properties": {"card_json": {"type": "string"}}, "required": ["card_json"]},
             builder.add_card),
        Tool("add_bulk_item", "Submit (or replace, by item_key) one low-risk bulk item. Argument: JSON string.",
             {"type": "object", "properties": {"item_json": {"type": "string"}}, "required": ["item_json"]},
             builder.add_bulk_item),
        Tool("remove_item", "Remove a submitted card or bulk item by its key.",
             {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}, builder.remove),
    ])


def card_problems(c: ReviewCard, known: dict[str, Any], sql: ReadOnlySql) -> list[str]:
    problems: list[str] = []
    if not c.finding_ids:
        problems.append(f"card {c.card_key!r} lists no finding_ids")
    problems += [f"unknown finding_id {fid!r}" for fid in c.finding_ids if fid not in known]
    for e in c.evidence:
        if not sql.was_executed(e.query_id, e.sql):
            problems.append(f"card {c.card_key!r}: evidence query_id {e.query_id!r} with that sql was not run "
                            "via run_sql; copy query_id and sql exactly from a run_sql result")
    for o in c.options:
        action = o.payload.get("action")
        if action not in ACTIONS:
            problems.append(f"card {c.card_key!r} option {o.option_id}: payload.action {action!r} is not an "
                            f"allowed action")
    return problems


def coverage_problems(packet: ReviewPacket, findings: list[dict[str, Any]], sql: ReadOnlySql,
                      run_id: str, artifact_path: str) -> list[str]:
    """Checks the schema cannot express. Empty list means the packet is acceptable."""
    problems: list[str] = []
    if packet.run_id != run_id or packet.stage != STAGE or packet.artifact_path != artifact_path:
        problems.append(f"run_id, stage and artifact_path must be exactly {run_id!r}, {STAGE}, {artifact_path!r}")
    known = {f["finding_id"]: f for f in findings}
    in_cards = [fid for c in packet.cards for fid in c.finding_ids]
    in_bulk = [fid for b in packet.bulk_items for fid in b.finding_ids]
    for fid in sorted(set(in_cards + in_bulk) - set(known)):
        problems.append(f"unknown finding_id {fid!r}")
    for fid, f in known.items():
        n = in_cards.count(fid) + in_bulk.count(fid)
        if n == 0:
            problems.append(f"finding {fid!r} is not covered by any card or bulk item")
        elif n > 1:
            problems.append(f"finding {fid!r} is covered {n} times; cover it exactly once")
        if f["suggested_tier"] in ("high", "medium") and fid in in_bulk:
            problems.append(f"finding {fid!r} is {f['suggested_tier']} risk and must be in a card, not a bulk item")
    for c in packet.cards:
        problems += [p for p in card_problems(c, known, sql) if not p.startswith("unknown finding_id")]
    return problems


def build_packet(facts, findings, cfg: SourceConfig, run_id: str, artifact_path: str, sql: ReadOnlySql, agent,
                 builder: PacketBuilder, rejections: list[str] | None = None) -> ReviewPacket:
    """agent must have been created with make_tools(facts, sql, builder)."""
    system = SYSTEM_PROMPT.format(actions=json.dumps(ACTIONS, indent=1),
                                  card_schema=json.dumps(ReviewCard.model_json_schema()),
                                  bulk_schema=json.dumps(BulkItem.model_json_schema()))
    msg = _user_message(cfg, run_id, artifact_path, table_overview(facts), findings, rejections or [])

    def check(header: PacketHeader) -> list[str]:
        try:
            packet = builder.assemble(header, run_id, artifact_path)
        except ValueError as e:  # packet-level schema rules (e.g. depends_on unknown cards)
            return [str(e)]
        return coverage_problems(packet, findings, sql, run_id, artifact_path)

    header = agent.run(system, msg, response_model=PacketHeader, extra_checks=check)
    return builder.assemble(header, run_id, artifact_path)


def _context(args, stage_run_id: str):
    store = ControlStore(args.catalog, args.warehouse_id)
    sr = store.get("stage_runs", stage_run_id)
    run = store.get("runs", sr["run_id"])
    src = store.get("sources", run["source_id"])
    cfg = load_source_config(src["config_yaml"])
    from tools.artifact_writer import ArtifactWriter
    writer = ArtifactWriter(catalog=args.catalog, source_id=cfg.source_id, run_id=sr["run_id"], stage=STAGE,
                            attempt=sr["attempt"])
    return store, sr, cfg, writer


def draft(args, stage_run_id: str, agent=None) -> dict[str, Any]:
    store, sr, cfg, writer = _context(args, stage_run_id)
    sql = ReadOnlySql(args.warehouse_id, max_rows=5000)
    facts = Profiler(sql).profile_source(cfg.raw_location.catalog, cfg.raw_location.schema_, cfg.scope)
    writer.write_json("profile_facts.json", facts)
    findings = build_findings(facts)
    writer.write_json("findings.json", findings)

    rejections = [r["error_message"] for r in store.select("stage_runs", {"run_id": sr["run_id"], "stage": STAGE})
                  if r["status"] == "rejected" and r["error_message"]]
    builder = PacketBuilder(findings, sql)
    if agent is None:
        from agents.common.llm import ToolAgent
        agent = ToolAgent(endpoint=args.llm_endpoint, tools=make_tools(facts, sql, builder), max_turns=80,
                          max_repair_attempts=3)
    packet_path = writer.path_for("packet.json")
    packet = build_packet(facts, findings, cfg, sr["run_id"], packet_path, sql, agent, builder, rejections)
    writer.write_text("packet.json", packet.model_dump_json(indent=2))
    writer.write_json("query_log.json", sql.log.entries)

    t = now()
    for c in packet.cards:
        store.insert("review_cards", {"card_id": f"{stage_run_id}:{c.card_key}", "stage_run_id": stage_run_id,
                                      "run_id": sr["run_id"], "stage": STAGE, "risk_tier": c.risk_tier.value,
                                      "title": c.title, "packet_json": c.model_dump_json(),
                                      "depends_on": [f"{stage_run_id}:{d}" for d in c.depends_on],
                                      "status": "open", "created_at": t, "updated_at": t})
    for b in packet.bulk_items:
        store.insert("review_cards", {"card_id": f"{stage_run_id}:bulk:{b.item_key}", "stage_run_id": stage_run_id,
                                      "run_id": sr["run_id"], "stage": STAGE, "risk_tier": "low",
                                      "title": b.description, "packet_json": b.model_dump_json(),
                                      "depends_on": [], "status": "open", "created_at": t, "updated_at": t})
    return {"status": "awaiting_review", "artifact_path": packet_path,
            "summary": {"cards": len(packet.cards), "bulk_items": len(packet.bulk_items),
                        "review_minutes": packet.estimated_review_minutes()}}


def validate(args, stage_run_id: str):
    """Validator subagent on this draft: independent checks, critic and stress tests; saves the report."""
    from agents.validation.report import save_report
    from agents.validation.validator import validate_stage1
    from tools.scoped_writer import ScopedWriter

    store, sr, cfg, writer = _context(args, stage_run_id)
    facts = json.loads(writer.read_text("profile_facts.json"))
    findings = json.loads(writer.read_text("findings.json"))
    report, records = validate_stage1(
        stage_run_id=stage_run_id, run_id=sr["run_id"], source_id=cfg.source_id, facts=facts, findings=findings,
        card_rows=store.select("review_cards", {"stage_run_id": stage_run_id}),
        sql=ReadOnlySql(args.warehouse_id, max_rows=5000),  # its own connection and query log
        writer=ScopedWriter(args.warehouse_id, args.catalog, ["stress_*"]), llm_endpoint=args.llm_endpoint)
    writer.write_json("validation_report.json", report.model_dump() | {"stress_records": records})
    save_report(store, report)
    return report


def execute(args, stage_run_id: str) -> dict[str, Any]:
    store, sr, cfg, writer = _context(args, stage_run_id)
    cards = store.select("review_cards", {"stage_run_id": stage_run_id})
    decisions: list[dict[str, Any]] = []
    for card in cards:
        rows = sorted(store.select("review_decisions", {"card_id": card["card_id"]}), key=lambda r: r["decided_at"])
        if not rows:
            raise RuntimeError(f"card {card['card_id']} has no decision")
        d = rows[-1]
        item = json.loads(card["packet_json"])
        if card["risk_tier"] == "low":
            payload = item.get("payload", {})
        else:
            option = next((o for o in item["options"] if o["option_id"] == d["option_id"]), None)
            if option is None:
                raise RuntimeError(f"card {card['card_id']}: decision has no valid option ({d['option_id']!r})")
            payload = option["payload"]
        edits = json.loads(d["edits_json"]) if d.get("edits_json") else {}
        decisions.append({"card_id": card["card_id"], "title": card["title"], "risk_tier": card["risk_tier"],
                          "action": d["action"], "option_id": d.get("option_id"), "payload": {**payload, **edits},
                          "finding_ids": item.get("finding_ids", []), "reviewer": d["reviewer"],
                          "decision_id": d["decision_id"], "reason": d.get("reason")})
    approved = {"source_id": cfg.source_id, "run_id": sr["run_id"], "stage": STAGE, "stage_run_id": stage_run_id,
                "approved_at": now().isoformat(), "decisions": decisions}
    path = writer.write_json("approved_profile.json", approved)

    from tools.git_commit import GitCommitter, read_token
    sha = GitCommitter(repo=args.git_repo, branch=args.git_branch, token=read_token(args.secret_scope)).commit_files(
        {f"{cfg.source_id}/{sr['run_id']}/s1_profile/attempt_{sr['attempt']}/approved_profile.json":
         json.dumps(approved, indent=2, default=str)},
        f"Stage 1 approved: {cfg.source_id} run {sr['run_id']}\n\nDecisions: "
        + ", ".join(d["decision_id"] for d in decisions))

    for d in decisions:
        store.insert("decision_library", {"entry_id": uuid.uuid4().hex, "entry_type": "stage1_decision",
                                          "outcome": "approved" if d["action"] != "reject" else "rejected",
                                          "source_id": cfg.source_id, "domain_label": cfg.domain_label,
                                          "summary": d["title"], "payload_json": json.dumps(d["payload"]),
                                          "reason": d["reason"], "decision_id": d["decision_id"], "created_at": now()})
    return {"status": "done", "artifact_path": path, "artifact_version": sha}
