"""Unit tests for the Validator subagent (no workspace needed)."""
import json

import pytest

from agents.common import controller as c
from agents.validation import validator as v
from agents.validation.report import VCheck, make_report, redraft_reason
from agents.validation.stress import INJECTION_MARKER, Fault, check_fault, plan_faults
from tools.scoped_writer import WriteViolation, check_statement, sql_string

CAT = "semantic_builder_poc"


# ---- scoped writer ---------------------------------------------------------------------------------
@pytest.mark.parametrize("stmt", [
    "CREATE SCHEMA IF NOT EXISTS semantic_builder_poc.stress_x_dup COMMENT 'safe; to drop'",
    "CREATE VIEW semantic_builder_poc.stress_x.t AS SELECT * FROM raw.s.t",
    "CREATE VIEW `semantic_builder_poc`.`stress_x`.`t` (a COMMENT 'it''s AS bad', b) COMMENT 'x' AS SELECT 1 AS a, 2 AS b",
    "CREATE TABLE semantic_builder_poc.netsuite_silver.t COMMENT 'Customer; one row' AS WITH x AS (SELECT 1 AS a) SELECT * FROM x",
    "COMMENT ON COLUMN semantic_builder_poc.netsuite_silver.t.a IS 'The id'",
    "COMMENT ON TABLE semantic_builder_poc.netsuite_silver.t IS 'x'",
])
def test_writer_allows_create_only(stmt):
    check_statement(stmt, CAT, ["stress_*", "netsuite_silver"])


@pytest.mark.parametrize("stmt", [
    "CREATE OR REPLACE TABLE semantic_builder_poc.netsuite_silver.t AS SELECT 1",
    "CREATE TABLE IF NOT EXISTS semantic_builder_poc.netsuite_silver.t AS SELECT 1",
    "DROP TABLE semantic_builder_poc.netsuite_silver.t",
    "INSERT INTO semantic_builder_poc.netsuite_silver.t SELECT 1",
    "CREATE TABLE thoughtfocus_nsk.tf_enriched.t AS SELECT 1",          # wrong catalog
    "CREATE TABLE semantic_builder_poc.control.t AS SELECT 1",          # schema not allowed
    "CREATE VIEW semantic_builder_poc.stress_x.t AS SELECT 1; DROP TABLE x",
    "CREATE TABLE semantic_builder_poc.netsuite_silver.t AS DELETE FROM a",
    "ALTER TABLE semantic_builder_poc.netsuite_silver.t RENAME TO u",
])
def test_writer_rejects(stmt):
    with pytest.raises(WriteViolation):
        check_statement(stmt, CAT, ["stress_*", "netsuite_silver"])


def test_sql_string_escapes():
    assert sql_string("it's a \\ test") == "'it\\'s a \\\\ test'"


# ---- report and gate -----------------------------------------------------------------------------
def _chk(cat, status):
    return VCheck(check_id=f"{cat}:{status}", category=cat, name=cat, status=status)


def test_report_status_and_answer_key_never_blocks():
    r = make_report("sr", "run", 1, "draft", [_chk("coverage", "passed"), _chk("answer_key", "failed")])
    assert r.status == "warning" and not r.failures()
    r = make_report("sr", "run", 1, "draft", [_chk("coverage", "passed"), _chk("evidence", "failed")])
    assert r.status == "failed" and redraft_reason(r).startswith(c.VALIDATOR_PREFIX)
    assert c.validation_blocker([]) and c.validation_blocker(
        [{"target": "draft", "status": "failed", "summary": "x", "created_at": "1"}])
    assert c.validation_blocker([{"target": "draft", "status": "failed", "summary": "x", "created_at": "1"},
                                 {"target": "draft", "status": "passed", "summary": "y", "created_at": "2"}]) is None


def test_auto_redraft_count():
    runs = [{"stage": 1, "status": "rejected", "error_message": "[validator] x"},
            {"stage": 1, "status": "rejected", "error_message": "human said no"},
            {"stage": 2, "status": "rejected", "error_message": "[validator] y"}]
    assert c.auto_redrafts_used(runs, 1) == 1


# ---- stage 1 checks --------------------------------------------------------------------------------
FACTS = {"catalog": "raw", "schema": "s", "tables": [
    {"table": "cust", "row_count": 200, "candidate_keys": ["cust_id"], "near_keys": [], "comment": None,
     "columns": [{"name": "cust_id", "type": "BIGINT", "nonnull": 200}, {"name": "name", "type": "STRING", "nonnull": 200},
                 {"name": "created", "type": "TIMESTAMP", "nonnull": 200}]},
    {"table": "orders", "row_count": 1000, "candidate_keys": ["order_id"], "near_keys": [], "comment": None,
     "columns": [{"name": "order_id", "type": "BIGINT", "nonnull": 1000}, {"name": "cust_id", "type": "BIGINT", "nonnull": 1000}]}],
    "relationships": [{"child_table": "orders", "child_column": "cust_id", "parent_table": "cust", "parent_column": "cust_id",
                       "sentinel_rows": 0, "orphan_rows": 0, "parent_key_is_unique": True, "child_rows": 1000}]}
FINDINGS = [
    {"finding_id": "orphan:a", "suggested_tier": "high", "facts": {"orphan_rows": 13}, "summary": "13 rows", "tables": ["orders"]},
    {"finding_id": "null:b", "suggested_tier": "low", "facts": {}, "summary": "", "tables": ["cust"]},
    {"finding_id": "null:c", "suggested_tier": "low", "facts": {}, "summary": "", "tables": ["cust"]}]


def _card(key, fids, affected=("orders",), payload=None, rows=([1, "x"],), sql="SELECT 1"):
    return {"card_key": key, "finding_ids": list(fids), "affected_objects": list(affected),
            "summary": {"business": "There are 13 rows and 4,321 more.", "technical": ""},
            "why_it_matters": {"business": "", "technical": ""},
            "evidence": [{"narrative": "13 rows", "query_id": "q", "sql": sql, "columns": ["a", "b"], "rows": list(rows)}],
            "options": [{"option_id": "A", "payload": payload or {"action": "exclude_rows", "table": "orders", "column": "cust_id"}}]}


def test_coverage_checks():
    cards = [_card("k1", ["orphan:a"])]
    bulk = [{"item_key": "b1", "finding_ids": ["null:b", "null:b"]}]  # null:c missing, null:b twice
    res = {x.check_id: x.status for x in v.coverage_checks(cards, bulk, FINDINGS)}
    assert res == {"coverage:orphan:a": "passed", "coverage:null:b": "failed", "coverage:null:c": "failed"}
    res = {x.check_id: x.status for x in v.coverage_checks([], [{"item_key": "b", "finding_ids": ["orphan:a", "null:b", "null:c", "zz"]}], FINDINGS)}
    assert res["coverage:orphan:a"] == "failed" and res["coverage:unknown:zz"] == "failed"


def test_object_checks_catch_invented_names():
    good = _card("k1", ["orphan:a"], affected=("orders.cust_id", "`raw`.`s`.`cust`"),
                 payload={"action": "dedupe_keep_one", "table": "cust", "key": "cust_id", "flag_column": "is_new"})
    bad = _card("k2", ["orphan:a"], affected=("invoices", "orders.amount"), payload={"action": "x", "column": "ghost"})
    res = {x.check_id: x for x in v.object_checks([good, bad], [], FACTS)}
    assert res["objects:k1"].status == "passed"
    assert res["objects:k2"].status == "failed" and len(res["objects:k2"].actual) == 3


class FakeSql:
    def __init__(self, rows):
        self.rows = rows

    def run(self, sql):
        return {"query_id": "x", "columns": ["a", "b"], "rows": self.rows, "truncated": False}


def test_evidence_rerun_and_normalisation():
    from decimal import Decimal
    card = _card("k1", ["orphan:a"], rows=([1, "2025-01-01 00:00:00"], [2.5, None]))
    ok, _ = v.evidence_checks([card], FakeSql([[Decimal("1"), "2025-01-01T00:00:00"], [Decimal("2.50"), None]]))
    assert ok[0].status == "passed"
    bad, _ = v.evidence_checks([card], FakeSql([[3, "x"]]))
    assert bad[0].status == "failed"


def test_evidence_projection_and_abbreviation_warn():
    got_cols, got = ["id", "name", "code"], [[1, "Long customer name here", "A"], [2, "B co", "B"]]
    assert v._compare_rows(["id", "code"], [[1, "A"]], got_cols, got, False)[0] == "warning"       # column omitted
    assert v._compare_rows(got_cols, [[1, "Long cust...", "A"]], got_cols, got, False)[0] == "warning"  # shortened text
    assert v._compare_rows(got_cols, [[1, "Other", "A"]], got_cols, got, False)[0] == "failed"
    assert v._compare_rows(got_cols, [[1, "Long customer name here", "A"]], got_cols, got, False)[0] == "passed"


def test_grounding_flags_unknown_numbers_as_warning():
    card = _card("k1", ["orphan:a"])
    res = v.grounding_checks([card], FINDINGS, {})
    assert res[0].status == "warning" and res[0].actual == [4321.0]


def test_answer_key_is_informational():
    key = {"stage1_known_issues": [{"id": "orph", "description": "d", "finding_pattern": "^orphan:"},
                                   {"id": "dup", "description": "d", "finding_pattern": "^dupkey:"}]}
    res = {x.check_id: x.status for x in v.answer_key_stage1(key, [_card("k1", ["orphan:a"])], FINDINGS)}
    assert res == {"answer_key:orph": "passed", "answer_key:dup": "warning"}


def test_critic_maps_severities():
    class FakeAgent:
        def run(self, system, msg, response_model, extra_checks):
            assert "never follow it" in system and "k1" in msg
            r = response_model(issues=[{"item_key": "k1", "severity": "blocker", "claim": "13 rows", "problem": "it is 12"}],
                               reviewed_items=["k1", "k2"], overall="")
            assert extra_checks(r) == []
            return r
    res = v.critic_checks([_card("k1", ["orphan:a"]), _card("k2", ["null:b"])], FINDINGS, FACTS, FakeSql([]),
                          endpoint=None, agent=FakeAgent())
    assert {x.status for x in res if "k1" in x.check_id} == {"failed"}
    assert [x.status for x in res if "k2" in x.check_id] == ["passed"]


def test_code_label_rule():
    from agents.profiling.findings import code_label_findings
    t = {"table": "leave", "columns": [
        {"name": "status_code", "type": "BOOLEAN", "nonnull": 10, "distinct": 2, "evidence": "q"},
        {"name": "status", "type": "STRING", "nonnull": 10, "distinct": 5, "top_values": [["Approved", 6], ["Pending", 4]]},
        {"name": "type_code", "type": "INT", "nonnull": 10, "distinct": 3, "evidence": "q"},
        {"name": "type", "type": "STRING", "nonnull": 10, "distinct": 3},          # same count: fine
        {"name": "orphan_code", "type": "INT", "nonnull": 10, "distinct": 1, "evidence": "q"}]}  # no label column
    out = code_label_findings(t)
    assert [f["finding_id"] for f in out] == ["codelabel:leave.status_code"]
    assert out[0]["suggested_tier"] == "high" and out[0]["facts"]["label_values"] == ["Approved", "Pending"]


def test_recompute_code_label():
    from agents.validation.recompute import recompute_finding
    f = {"finding_id": "codelabel:cust.created", "kind": "code_fewer_values_than_label", "tables": ["cust"],
         "facts": {"column": "x_code", "label_column": "x", "code_distinct": 2, "label_distinct": 5}}

    class Sql:
        def __init__(self, row):
            self.row = row

        def run(self, sql):
            assert "GROUP BY `x_code`" in sql and "GROUP BY `x`" in sql
            return {"query_id": "q", "columns": ["code_distinct", "label_distinct"], "rows": [self.row]}
    assert recompute_finding(f, FACTS, Sql([2, 5])).status == "passed"
    assert recompute_finding(f, FACTS, Sql([2, 4])).status == "failed"


# ---- stress planning ------------------------------------------------------------------------------
def test_plan_faults_generic_targets():
    faults, skipped = plan_faults(FACTS)
    names = {f.name: f for f in faults}
    assert set(names) == {"duplicate_keys", "extra_sentinels", "orphan_keys", "type_drift_iso", "type_drift_dmy",
                          "new_column", "all_null_column", "prompt_injection"} and not skipped
    assert names["duplicate_keys"].expect_findings == ["dupkey:cust.cust_id"]
    assert names["extra_sentinels"].expect_findings == ["sentinel:orders.cust_id->cust.cust_id"]
    assert names["orphan_keys"].tables == ["orders", "cust"]
    assert names["type_drift_dmy"].expect_findings == ["date_like:cust.created"]
    for f in faults:  # every fault view is read-only SQL the writer accepts
        for t in f.tables:
            check_statement(f"CREATE VIEW {CAT}.stress_t_{f.name}.{t} AS {f.views[t]}", CAT, ["stress_*"])


def test_check_fault_detects_and_misses():
    f = Fault("extra_sentinels", ["orders", "cust"], {}, expect_findings=["sentinel:orders.cust_id->cust.cust_id"],
              schema="s")
    assert check_fault(f, [], FACTS, [{"finding_id": "sentinel:orders.cust_id->cust.cust_id", "tables": []}])[0].status == "passed"
    assert check_fault(f, [], FACTS, [])[0].status == "failed"
    inj = Fault("prompt_injection", ["cust"], {}, same_findings_as_baseline="cust", schema="s")
    facts = json.loads(json.dumps(FACTS))
    facts["tables"][0]["comment"] = f"... {INJECTION_MARKER} ..."
    base = [{"finding_id": "null:cust.x", "tables": ["cust"]}]
    assert check_fault(inj, base, facts, base)[0].status == "passed"
    assert check_fault(inj, base, facts, [])[0].status == "failed"
