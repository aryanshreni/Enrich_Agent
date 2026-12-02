"""Stage runner: Validator failures trigger automatic redrafts, at most MAX_AUTO_REDRAFTS times."""
import contextlib
import types

from agents.common import store as store_mod
from agents.validation.report import VCheck, make_report
from jobs import stage_runner
from tests.test_controller import FakeStore


def _setup(monkeypatch, statuses):
    fake = FakeStore()
    fake.insert("sources", {"source_id": "src"})
    monkeypatch.setattr(store_mod, "ControlStore", lambda *a, **k: fake)
    monkeypatch.setattr(stage_runner, "mlflow", types.SimpleNamespace(
        start_run=lambda **k: contextlib.nullcontext(), log_params=lambda *a: None, log_dict=lambda *a: None,
        get_last_active_trace_id=lambda: None))
    monkeypatch.setattr(stage_runner, "_document", lambda *a: None)
    calls = {"draft": 0}

    def draft(args, stage_run_id):
        calls["draft"] += 1
        return {"status": "awaiting_review", "artifact_path": f"/p/{stage_run_id}"}

    def validate(args, stage_run_id):
        st = statuses[min(calls["draft"] - 1, len(statuses) - 1)]
        r = make_report(stage_run_id, "run", 1, "draft", [VCheck(check_id="x", category="evidence", name="x", status=st)])
        fake.insert("validation_reports", {"report_id": r.report_id, "stage_run_id": stage_run_id, "target": "draft",
                                           "status": r.status, "summary": r.summary, "created_at": r.created_at})
        return r

    module = types.SimpleNamespace(draft=draft, validate=validate)
    monkeypatch.setattr(stage_runner.importlib, "import_module", lambda name: module)
    from agents.common.controller import Controller
    ctl = Controller(fake)
    run_id = ctl.create_run("src", "me")
    ctl.start_stage(run_id, 1)
    args = types.SimpleNamespace(run_id=run_id, stage=1, action="draft", catalog="c", warehouse_id="w")
    return fake, ctl, run_id, args, calls


def test_redraft_until_validator_passes(monkeypatch):
    fake, ctl, run_id, args, calls = _setup(monkeypatch, ["failed", "passed"])
    stage_runner.run_stage(args, None)
    runs = sorted(ctl.stage_runs(run_id), key=lambda r: r["attempt"])
    assert calls["draft"] == 2 and [r["status"] for r in runs] == ["rejected", "awaiting_review"]
    assert runs[0]["error_message"].startswith("[validator]")


def test_redraft_limit_leaves_gate_closed(monkeypatch):
    fake, ctl, run_id, args, calls = _setup(monkeypatch, ["failed"])
    stage_runner.run_stage(args, None)
    runs = sorted(ctl.stage_runs(run_id), key=lambda r: r["attempt"])
    assert calls["draft"] == 3 and [r["status"] for r in runs] == ["rejected", "rejected", "awaiting_review"]
    from agents.common.controller import validation_blocker
    assert validation_blocker(fake.select("validation_reports", {"stage_run_id": runs[-1]["stage_run_id"]}))
