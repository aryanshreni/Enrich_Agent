"""Unit tests for the stage controller and control store (in-memory fake, no workspace)."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.common import controller as c  # noqa: E402
from agents.common.store import PRIMARY_KEYS, ControlStore, _check  # noqa: E402

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def sr(stage, attempt, status, minutes=0):
    return {"stage_run_id": f"r-s{stage}-a{attempt}", "run_id": "r", "stage": stage, "attempt": attempt,
            "status": status, "updated_at": T0 + timedelta(minutes=minutes)}


@pytest.mark.parametrize("cur,target,ok", [
    ("pending", "drafting", True), ("drafting", "awaiting_review", True), ("awaiting_review", "approved", True),
    ("approved", "executing", True), ("executing", "done", True), ("drafting", "failed", True),
    ("awaiting_review", "rejected", True), ("done", "stale", True),
    ("pending", "approved", False), ("drafting", "done", False), ("awaiting_review", "executing", False),
    ("rejected", "drafting", False), ("failed", "drafting", False), ("done", "approved", False),
    ("stale", "done", False),
])
def test_transitions(cur, target, ok):
    assert c.can_transition(cur, target) is ok


def test_stage_gating():
    assert c.next_stage_allowed(1, [])[0]
    assert not c.next_stage_allowed(2, [])[0]
    assert not c.next_stage_allowed(2, [sr(1, 1, "awaiting_review")])[0]
    assert c.next_stage_allowed(2, [sr(1, 1, "done")])[0]
    # latest attempt wins: attempt 2 of stage 1 failed, so stage 2 is blocked again
    assert not c.next_stage_allowed(2, [sr(1, 1, "done"), sr(1, 2, "failed", 5)])[0]
    # cannot start a stage that is currently drafting
    assert not c.next_stage_allowed(1, [sr(1, 1, "drafting")])[0]
    assert not c.next_stage_allowed(9, [])[0]


def test_gate_blockers():
    cards = [{"title": "A?", "status": "decided"}, {"title": "B?", "status": "deferred"}, {"title": "C?", "status": "open"}]
    assert c.gate_blockers(cards) == ["B? (deferred)", "C? (open)"]
    assert c.gate_blockers(cards[:1]) == []


def test_store_rejects_unknown_tables_and_columns():
    with pytest.raises(ValueError):
        _check("raw_table", [])
    with pytest.raises(ValueError):
        _check("runs", ["status; DROP TABLE x"])
    with pytest.raises(ValueError):
        ControlStore(catalog="bad catalog", warehouse_id="w")


class FakeStore:
    """In-memory stand-in with the ControlStore interface used by Controller."""

    def __init__(self):
        self.rows = {t: {} for t in PRIMARY_KEYS}

    def get(self, table, key):
        return self.rows[table].get(key)

    def select(self, table, where=None, order_by=None, limit=None):
        out = [r for r in self.rows[table].values() if all(r.get(k) == v for k, v in (where or {}).items())]
        return out[:limit] if limit else out

    def insert(self, table, row):
        self.rows[table][row[PRIMARY_KEYS[table]]] = dict(row)

    def update(self, table, key, values):
        self.rows[table][key].update(values)


def _report(store, stage_run_id, status, rid):
    from datetime import datetime, timezone
    store.insert("validation_reports", {"report_id": rid, "stage_run_id": stage_run_id, "target": "draft",
                                        "status": status, "summary": status,
                                        "created_at": datetime.now(timezone.utc).isoformat() + rid})


def test_controller_flow():
    store = FakeStore()
    store.insert("sources", {"source_id": "src"})
    ctl = c.Controller(store)
    run_id = ctl.create_run("src", "me")
    with pytest.raises(c.TransitionError):
        ctl.start_stage(run_id, 2)  # stage 1 not done
    s1 = ctl.start_stage(run_id, 1)
    ctl.transition(s1["stage_run_id"], "drafting")
    ctl.transition(s1["stage_run_id"], "awaiting_review")
    store.insert("review_cards", {"card_id": "k1", "stage_run_id": s1["stage_run_id"], "title": "Keys?", "status": "open"})
    with pytest.raises(c.TransitionError):
        ctl.transition(s1["stage_run_id"], "approved")  # card still open
    store.update("review_cards", "k1", {"status": "decided"})
    with pytest.raises(c.TransitionError, match="Validator"):
        ctl.transition(s1["stage_run_id"], "approved")  # no Validator report yet
    _report(store, s1["stage_run_id"], "failed", "r1")
    with pytest.raises(c.TransitionError, match="failed"):
        ctl.transition(s1["stage_run_id"], "approved")  # Validator failed
    _report(store, s1["stage_run_id"], "warning", "r2")
    ctl.transition(s1["stage_run_id"], "approved")
    ctl.transition(s1["stage_run_id"], "executing")
    ctl.transition(s1["stage_run_id"], "done")
    s2 = ctl.start_stage(run_id, 2)
    assert s2["attempt"] == 1
    ctl.transition(s2["stage_run_id"], "drafting")
    with pytest.raises(c.TransitionError):
        ctl.transition(s2["stage_run_id"], "rejected")  # not awaiting review
    ctl.transition(s2["stage_run_id"], "awaiting_review")
    with pytest.raises(c.TransitionError):
        ctl.transition(s2["stage_run_id"], "rejected")  # no reason
    ctl.transition(s2["stage_run_id"], "rejected", error_message="wrong dedup rule")
    # re-running stage 1 marks nothing stale for the rejected stage 2, and creates attempt 2
    s1b = ctl.start_stage(run_id, 1)
    assert s1b["attempt"] == 2
    assert store.get("stage_runs", s2["stage_run_id"])["status"] == "rejected"


def test_revalidate_execute_only_after_newer_passing_check():
    store = FakeStore()
    store.insert("sources", {"source_id": "src"})
    ctl = c.Controller(store)
    run_id = ctl.create_run("src", "me")
    s1 = ctl.start_stage(run_id, 1)
    _report(store, s1["stage_run_id"], "passed", "r1")
    for st in ("drafting", "awaiting_review", "approved", "executing"):
        ctl.transition(s1["stage_run_id"], st)
    sid = s1["stage_run_id"]
    ctl.transition(sid, "failed", error_message="boom")
    with pytest.raises(c.TransitionError, match="only an attempt"):
        ctl.revalidate_execute(sid, "me")  # an ordinary failure never qualifies
    store.update("stage_runs", sid, {"error_message": c.EXECUTE_CHECK_FAILED + ": 1 failed", "updated_at": "2026-12-01T10"})
    with pytest.raises(c.TransitionError, match="no execute"):
        ctl.revalidate_execute(sid, "me")
    store.insert("validation_reports", {"report_id": "e1", "stage_run_id": sid, "target": "execute", "status": "failed",
                                        "summary": "1 failed", "created_at": "2026-12-01T09"})
    with pytest.raises(c.TransitionError, match="is failed"):
        ctl.revalidate_execute(sid, "me")
    store.insert("validation_reports", {"report_id": "e0", "stage_run_id": sid, "target": "execute", "status": "passed",
                                        "summary": "ok", "created_at": "2026-12-01T09:30"})
    with pytest.raises(c.TransitionError, match="newer"):
        ctl.revalidate_execute(sid, "me")  # passing report older than the failure
    store.insert("validation_reports", {"report_id": "e2", "stage_run_id": sid, "target": "execute", "status": "passed",
                                        "summary": "40 passed", "created_at": "2026-12-01T11"})
    out = ctl.revalidate_execute(sid, "me")
    assert out["status"] == "done" and out["error_message"].startswith("[revalidated] by me: e2 passed")
    assert ctl.start_stage(run_id, 2)["status"] == "pending"  # next stage unlocked


def test_rerun_marks_downstream_stale():
    store = FakeStore()
    store.insert("sources", {"source_id": "src"})
    ctl = c.Controller(store)
    run_id = ctl.create_run("src", "me")
    s1 = ctl.start_stage(run_id, 1)
    _report(store, s1["stage_run_id"], "passed", "r1")
    for st in ("drafting", "awaiting_review", "approved", "executing", "done"):
        ctl.transition(s1["stage_run_id"], st)
    s2 = ctl.start_stage(run_id, 2)
    ctl.transition(s2["stage_run_id"], "drafting")
    ctl.transition(s2["stage_run_id"], "awaiting_review")
    ctl.start_stage(run_id, 1)
    assert store.get("stage_runs", s2["stage_run_id"])["status"] == "stale"
