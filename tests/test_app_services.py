"""App services and renderer tests (fake store, fake jobs client; no Streamlit, no workspace)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.common.config import load_source_config  # noqa: E402
from agents.common.controller import TransitionError  # noqa: E402
from app import render  # noqa: E402
from app.services import ReviewError, Services, build_config_yaml  # noqa: E402
from tests.test_controller import FakeStore  # noqa: E402
from tests.test_s1_profile import card as make_card  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class FakeJobs:
    def __init__(self):
        self.calls = []

    def run_now(self, job_id, job_parameters):
        self.calls.append(job_parameters)
        return type("R", (), {"run_id": len(self.calls)})()


@pytest.fixture
def env():
    store, jobs = FakeStore(), FakeJobs()
    s = Services(store=store, jobs=jobs, job_id=1)
    s.register_source(open(os.path.join(ROOT, "config", "sources", "netsuite.yaml")).read(), "me")
    run_id = s.start_run("netsuite", "me")
    sr = s.progress(run_id)[0]["stage_run_id"]
    s.ctl.transition(sr, "drafting")
    s.ctl.transition(sr, "awaiting_review", artifact_path="/Volumes/x/packet.json")
    hi, dep = make_card(), make_card(card_key="dep", title="Second")
    rows = [("c1", "high", hi, []), ("c2", "medium", dep, ["c1"]),
            ("b1", "low", {"item_key": "b1", "description": "Drop empty col", "reason": "empty",
                          "payload": {"action": "drop_column"}, "finding_ids": ["null:t.c"]}, []),
            ("b2", "low", {"item_key": "b2", "description": "Drop another", "reason": "empty",
                          "payload": {"action": "drop_column"}, "finding_ids": ["null:t.d"]}, [])]
    for cid, tier, body, deps in rows:
        store.insert("review_cards", {"card_id": cid, "stage_run_id": sr, "risk_tier": tier, "status": "open",
                                      "title": body.get("title") or body["description"], "depends_on": deps,
                                      "packet_json": json.dumps(body), "updated_at": "t"})
    return s, jobs, run_id, sr


def test_registration_form_yaml_is_valid():
    form = {"source_id": "crm", "raw_catalog": "cat", "raw_schema": "raw", "target_catalog": "tgt",
            "description": "CRM export", "include_tables": "acct_*\ncontacts", "exclude_tables": "",
            "seed_questions": "How many accounts?\n", "data_engineer": "a@x", "data_owner": "b@x", "analyst": "c@x"}
    cfg = load_source_config(build_config_yaml(form))
    assert cfg.source_id == "crm" and cfg.target_location.silver_schema == "crm_silver"
    assert cfg.seed_questions == ["How many accounts?"]


def test_start_run_launches_draft_and_blocks_double_start(env):
    s, jobs, run_id, sr = env
    assert jobs.calls[0] == {"run_id": run_id, "stage": "1", "action": "draft"}
    with pytest.raises(TransitionError):
        s.start_stage(run_id, 1)  # awaiting_review: reject first
    with pytest.raises(TransitionError):
        s.start_stage(run_id, 2)  # stage 1 not done yet
    with pytest.raises(TransitionError):
        s.start_stage(run_id, 3)  # implemented, but stage 2 is not done
    with pytest.raises(ReviewError):
        s.start_stage(run_id, 4)  # not implemented yet
    assert [a["kind"] for a in s.next_actions(run_id)] == ["review"]


def test_gate_view(env):
    s, _, _, sr = env
    g = s.gate(sr)
    assert [c["card_id"] for c in g["cards"]] == ["c1", "c2"]
    assert [b["card_id"] for b in g["bulk"]] == ["b2", "b1"]  # sorted by title within a tier
    assert g["cards"][1]["blocked_by"] and g["can_review"] and len(g["blockers"]) == 5
    assert g["blockers"][-1].startswith("Validator:") and g["validation"] is None


def test_decision_rules_and_full_gate(env):
    s, jobs, run_id, sr = env
    with pytest.raises(ReviewError):
        s.record_decision("c1", "me", "data_owner", "choose", option_id="Z")  # not an option
    with pytest.raises(ReviewError):
        s.record_decision("c2", "me", "data_owner", "choose", option_id="A")  # depends on c1
    with pytest.raises(ReviewError):
        s.record_decision("c1", "me", "data_owner", "defer")  # defer needs a reason
    with pytest.raises(ReviewError):
        s.record_decision("c1", "me", "boss", "choose", option_id="A")  # unknown role
    with pytest.raises(ReviewError):
        s.record_decision("b1", "me", "analyst", "choose", option_id="A")  # bulk items are approved, not chosen
    s.record_decision("c1", "me", "data_owner", "choose", option_id="B", clarity_rating=False, clarity_comment="jargon")
    s.record_decision("c2", "me", "data_owner", "defer", reason="ask finance")
    assert s.bulk_approve(sr, "me", "data_engineer") == 2
    with pytest.raises(TransitionError):
        s.approve_gate(sr)  # c2 deferred
    s.record_decision("c2", "me", "data_owner", "choose", option_id="A")
    g = s.gate(sr)
    assert g["blockers"] == ["Validator: the Validator has not checked this attempt yet"]
    assert g["cards"][0]["latest_decision"]["option_id"] == "B"
    assert g["cards"][0]["latest_decision"]["clarity_rating"] is False
    with pytest.raises(TransitionError, match="Validator"):
        s.approve_gate(sr)  # no Validator report yet
    s.store.insert("validation_reports", {"report_id": "v1", "stage_run_id": sr, "target": "draft", "status": "passed",
                                          "summary": "ok", "created_at": "2026-12-01T00:00:00",
                                          "checks_json": json.dumps([{"category": "coverage", "status": "passed"}])})
    g = s.gate(sr)
    assert g["blockers"] == [] and g["validation"]["draft"]["by_category"] == {"coverage": {"passed": 1, "warning": 0, "failed": 0}}
    assert s.approve_gate(sr)
    assert jobs.calls[-1] == {"run_id": run_id, "stage": "1", "action": "execute"}
    with pytest.raises(ReviewError):
        s.record_decision("c1", "me", "data_owner", "choose", option_id="A")  # gate closed


def test_reject_then_redraft(env):
    s, jobs, run_id, sr = env
    with pytest.raises(ReviewError):
        s.reject_gate(sr, "  ")
    s.reject_gate(sr, "Split the customer card by table")
    assert [a["kind"] for a in s.next_actions(run_id)] == ["redraft"]
    row = s.start_stage(run_id, 1)
    assert row["attempt"] == 2 and jobs.calls[-1]["action"] == "draft"
    assert s.progress(run_id)[0]["status"] == "pending"


def test_business_view_hides_technical_detail():
    c = make_card()
    c["options"][0]["generated_code"] = "SELECT DISTINCT * FROM t"
    biz = json.dumps(render.business_sections(c))
    tech = json.dumps(render.technical_sections(c))
    assert "SELECT" not in biz and "payload" not in biz and "dedupe_keep_one" not in biz
    assert "SELECT k, id" in tech and "dedupe_keep_one" in tech and "SELECT DISTINCT" in tech
    assert "Two rows share k 9." in biz  # evidence narrative and rows stay in the business view
