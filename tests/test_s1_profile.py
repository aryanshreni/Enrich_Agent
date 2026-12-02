"""Unit tests for Stage 1 packet checks, findings and registration (no workspace, no LLM)."""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.common import controller as c  # noqa: E402
from agents.common.packet import validate_packet  # noqa: E402
from agents.profiling.findings import build_findings  # noqa: E402
from agents.stages import s1_profile as s1  # noqa: E402
from tests.test_controller import FakeStore  # noqa: E402
from tools.readonly_sql import ReadOnlySql  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RUN, PATH = "r1", "/Volumes/x/packet.json"
FINDINGS = [{"finding_id": "dupkey:t.k", "suggested_tier": "high"}, {"finding_id": "null:t.c", "suggested_tier": "low"}]
SQL = "SELECT k, id FROM cat.raw.t WHERE k = 9"


def card(**over):
    opt = lambda i, action: {"option_id": i, "label": f"Option {i}", "what_it_means": "m", "pros": ["p"], "cons": ["c"],
                             "what_happens_next": "n", "payload": {"action": action, "table": "t", "key": "k"}}
    d = {"card_key": "dedup:t", "risk_tier": "high", "title": "Keep one row per k?",
         "summary": {"business": "Some rows are copies.", "technical": "near key k"},
         "why_it_matters": {"business": "Counts double.", "technical": "fan-out"},
         "evidence": [{"narrative": "Two rows share k 9.", "query_id": "q1", "sql": SQL, "columns": ["k", "id"],
                       "rows": [[9, 1], [9, 2]]}],
         "options": [opt("A", "dedupe_keep_one"), opt("B", "keep_all_and_flag")],
         "recommendation": {"option_id": "A", "reason": "Copies are identical.", "confidence": "High"},
         "finding_ids": ["dupkey:t.k"]}
    d.update(over)
    return d


def packet(cards=None, bulk=None):
    return validate_packet({"run_id": RUN, "stage": 1, "stage_summary": "s", "artifact_path": PATH, "unlocks": "u",
                            "cards": [card()] if cards is None else cards,
                            "bulk_items": [{"item_key": "nulls", "description": "Drop empty columns", "reason": "empty",
                                            "payload": {"action": "drop_column"}, "finding_ids": ["null:t.c"]}]
                            if bulk is None else bulk})


@pytest.fixture
def sql():
    s = ReadOnlySql("w")
    s.log.entries["q1"] = {"sql": SQL, "row_count": 2, "truncated": False}
    return s


def test_good_packet_passes(sql):
    assert s1.coverage_problems(packet(), FINDINGS, sql, RUN, PATH) == []


def test_uncovered_and_double_covered(sql):
    probs = s1.coverage_problems(packet(bulk=[]), FINDINGS, sql, RUN, PATH)
    assert any("null:t.c" in p and "not covered" in p for p in probs)
    twice = card(card_key="dedup2:t", finding_ids=["dupkey:t.k"])
    probs = s1.coverage_problems(packet(cards=[card(), twice]), FINDINGS, sql, RUN, PATH)
    assert any("covered 2 times" in p for p in probs)


def test_high_finding_in_bulk_rejected(sql):
    bulk = [{"item_key": "all", "description": "d", "reason": "r", "finding_ids": ["dupkey:t.k", "null:t.c"]}]
    probs = s1.coverage_problems(packet(cards=[], bulk=bulk), FINDINGS, sql, RUN, PATH)
    assert any("must be in a card" in p for p in probs)


def test_evidence_must_be_executed(sql):
    bad = card()
    bad["evidence"][0]["query_id"] = "made_up"
    probs = s1.coverage_problems(packet(cards=[bad]), FINDINGS, sql, RUN, PATH)
    assert any("was not run" in p for p in probs)
    edited = copy.deepcopy(card())
    edited["evidence"][0]["sql"] = SQL + " OR 1=1"
    assert any("was not run" in p for p in s1.coverage_problems(packet(cards=[edited]), FINDINGS, sql, RUN, PATH))


def test_payload_action_must_be_allowed(sql):
    bad = card()
    bad["options"][1]["payload"]["action"] = "delete_everything"
    probs = s1.coverage_problems(packet(cards=[bad]), FINDINGS, sql, RUN, PATH)
    assert any("not an allowed action" in p for p in probs)


def test_wrong_run_or_path(sql):
    assert s1.coverage_problems(packet(), FINDINGS, sql, "other", PATH)


def test_findings_from_facts():
    col = lambda name, **kw: {"name": name, "type": "INT", "nonnull": 10, "nulls": 0, "evidence": "q", **kw}
    facts = {"tables": [{"table": "t", "row_count": 10, "candidate_keys": ["id"], "duplicate_rows_except_keys": 1,
                         "evidence": {"duplicates": "qd"},
                         "near_keys": [{"column": "k", "duplicated_values": 1, "rows_with_duplicated_values": 2,
                                        "pure_copy_values": 1, "sample_values": ["9"], "evidence": "qn"}],
                         "columns": [col("id"), col("k"), col("hours", type="DOUBLE", fractional=5, fraction_over_59=0,
                                                              clock_like=True), col("notes", nulls=10, nonnull=0)]}],
             "relationships": [{"child_table": "c", "child_column": "t_k", "parent_table": "t", "parent_column": "k",
                                "parent_key_is_unique": False, "child_rows": 5, "matched_rows": 3, "sentinel_rows": 1,
                                "orphan_rows": 1, "orphan_distinct": 1, "unmatched_sample_complete": True,
                                "unmatched_sample": [{"value": "0", "rows": 1, "sentinel": True},
                                                     {"value": "77", "rows": 1, "sentinel": False}],
                                "evidence": {"overlap": "qo", "unmatched": "qu"}}]}
    kinds = {f["kind"] for f in build_findings(facts)}
    assert kinds == {"duplicate_key_values", "rows_identical_except_keys", "clock_like_decimal", "mostly_null",
                     "placeholder_key_values", "orphan_key_values", "join_to_non_unique_key"}


def test_packet_builder(sql):
    import json
    b = s1.PacketBuilder(FINDINGS, sql)
    assert b.uncovered() == ["dupkey:t.k", "null:t.c"]
    r = b.add_card(json.dumps(card()))
    assert r["accepted"] and r["uncovered_findings"] == ["null:t.c"]
    # a second card claiming the same finding is rejected
    assert not b.add_card(json.dumps(card(card_key="other")))["accepted"]
    # resubmitting the same card_key replaces it
    assert b.add_card(json.dumps(card(title="Keep one row per k value?")))["accepted"] and len(b.cards) == 1
    # high-risk finding cannot go in a bulk item; low one can
    hi = {"item_key": "x", "description": "d", "reason": "r", "finding_ids": ["dupkey:t.k"]}
    assert not b.add_bulk_item(json.dumps(hi))["accepted"]
    lo = {"item_key": "nulls", "description": "d", "reason": "r", "finding_ids": ["null:t.c"]}
    assert b.add_bulk_item(lo)["uncovered_findings"] == []  # dict accepted as well as a string
    p = b.assemble(s1.PacketHeader(stage_summary="s", unlocks="u"), RUN, PATH)
    assert s1.coverage_problems(p, FINDINGS, sql, RUN, PATH) == []
    with pytest.raises(Exception):
        b.add_card("{not json")


def test_register_source_is_create_only():
    store = FakeStore()
    ctl = c.Controller(store)
    text = open(os.path.join(ROOT, "config", "sources", "netsuite.yaml")).read()
    assert ctl.register_source(text, "me") == "netsuite"
    assert store.get("sources", "netsuite")["raw_schema"] == "tf_gpt_keka_ns_raw_daily"
    with pytest.raises(ValueError):
        ctl.register_source(text, "me")
