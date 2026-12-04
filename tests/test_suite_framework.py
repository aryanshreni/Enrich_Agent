"""Shared framework for stages 3-8: suite config + gating, gold naming, library lookup, glossary model, store arrays."""
import json

import pytest

from agents.common.controller import next_stage_allowed
from agents.common.store import _params, _ph
from agents.common.suite import gold_name, is_suite_config, load_suite_config, name_problems
from tools.glossary import GlossaryTerm, term_id, to_row
from tools.library import lookup

SUITE = """
kind: suite
source_id: tf_suite
description: three sources together
members:
  - {source_id: a, run_id: a-1}
  - {source_id: b, run_id: b-1}
target_location: {catalog: cat}
"""


def sr(stage, status, attempt=1):
    return {"stage": stage, "status": status, "attempt": attempt, "updated_at": "2026-12-04"}


def test_suite_config_defaults_and_detection():
    cfg = load_suite_config(SUITE)
    assert cfg.target_location.gold_schema == "gold" and cfg.target_location.metric_view_schema == "metric_views"
    assert cfg.thresholds.max_orphan_pct_per_role == 1.0 and cfg.thresholds.min_overlap_pct_shared_dim == 50.0
    assert cfg.run_of("b") == "b-1" and is_suite_config(SUITE) and not is_suite_config("source_id: x")
    assert not is_suite_config(None)


@pytest.mark.parametrize("bad", [SUITE.replace("b, run_id: b-1", "a, run_id: b-1"),          # duplicate member
                                 SUITE.replace("source_id: tf_suite", "source_id: a"),       # own member
                                 SUITE.replace("members:", "members: []\nx:")])              # no members
def test_suite_config_rejects(bad):
    with pytest.raises(Exception):
        load_suite_config(bad)


def test_suite_gating():
    members_done = {"a-1": [sr(3, "done")], "b-1": [sr(3, "done")]}
    assert next_stage_allowed(4, [], members_done) == (True, "")
    ok, why = next_stage_allowed(4, [], {"a-1": [sr(3, "done")], "b-1": [sr(3, "awaiting_review")]})
    assert not ok and "b-1" in why
    assert not next_stage_allowed(3, [], members_done)[0]               # stage 3 is per source
    assert not next_stage_allowed(5, [sr(4, "awaiting_review")], members_done)[0]
    assert next_stage_allowed(5, [sr(4, "done")], members_done)[0]
    # a single-source run cannot start a suite stage, but stage 3 still follows stage 2
    assert not next_stage_allowed(4, [sr(3, "done")])[0]
    assert next_stage_allowed(3, [sr(2, "done")])[0]


def test_gold_naming_and_clashes():
    assert gold_name("dim", "employee") == "dim_employee"
    assert gold_name("fact", "timesheet", source_id="sap") == "fact_sap_timesheet"
    assert gold_name("dim", "date", role="approval") == "dim_date_approval"
    with pytest.raises(ValueError):
        gold_name("view", "x")
    probs = name_problems(["dim_employee", "fact_timesheet", "dim_employee", "Bad-Name"], ["fact_timesheet"])
    assert any("planned twice" in p for p in probs) and any("already exists" in p for p in probs)
    assert any("naming" in p for p in probs) and name_problems(["dim_a", "fact_b"], []) == []


def test_library_lookup_ranks_same_source_first():
    entries = [{"entry_id": "1", "entry_type": "stage1_decision", "outcome": "approved", "source_id": "b",
                "summary": "How should timesheet lines with task 0 be handled?", "created_at": "2026-12-01"},
               {"entry_id": "2", "entry_type": "stage1_decision", "outcome": "approved", "source_id": "a",
                "summary": "Which date is the timesheet event date?", "created_at": "2026-12-02"},
               {"entry_id": "3", "entry_type": "stage1_decision", "outcome": "approved", "source_id": "a",
                "summary": "Leave types unrelated", "created_at": "2026-12-02"}]
    got = lookup(entries, "timesheet_date event", source_id="a")
    assert [g["entry_id"] for g in got][0] == "2" and "3" not in [g["entry_id"] for g in got]


def test_glossary_term_rules():
    t = GlossaryTerm(term="Approval date", kind="role", role_of="Date", definition="The day a manager approved the time entry.",
                     column_mappings=[{"table_name": "timesheets", "column_name": "approval_date"}])
    row = to_row(t, source_id="a", run_id="a-1", origin="generated", status="approved", at="now")
    assert row["term_id"] == term_id("a", "approval  DATE") and row["column_mappings"][0]["column_name"] == "approval_date"
    for bad in [dict(term="X term", kind="entity", definition="long enough definition here"),                 # no mapping
                dict(term="X term", kind="role", definition="long enough definition here", is_conceptual=True),  # role w/o role_of
                dict(term="X term", kind="concept", definition="long enough definition here", is_conceptual=True,
                     synonyms=["x term"])]:                                                                   # synonym = term
        with pytest.raises(Exception):
            GlossaryTerm(**bad)


def test_store_binds_struct_arrays_as_json_objects():
    assert _ph("column_mappings", []) == "from_json(:column_mappings, 'array<struct<table_name:string,column_name:string>>')"
    assert _ph("synonyms", []) == "from_json(:synonyms, 'array<string>')"
    p = _params({"column_mappings": [{"table_name": "t", "column_name": "c"}], "synonyms": ["x", 1]})
    assert json.loads(p["column_mappings"]) == [{"table_name": "t", "column_name": "c"}]
    assert json.loads(p["synonyms"]) == ["x", "1"]
