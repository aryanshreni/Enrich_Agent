"""Stage controller: one state machine per stage run, plus gate rules across stages.

Stage-run states (design doc section 3):
    pending -> drafting -> awaiting_review -> approved -> executing -> done
                        +-> rejected (terminal for this attempt; a redraft is a new attempt)
    drafting / executing -> failed (terminal for this attempt; a retry is a new attempt)
    awaiting_review / approved / done -> stale (an upstream stage was re-run; downstream must redo)

Gate rules:
  - stage N can start only when the latest attempt of stage N-1 is done (stage 1 has no prerequisite)
  - a gate can be approved only when every card is decided (none open or deferred)
  - for validated stages, a gate can be approved only when the latest Validator report on that
    attempt passed (or has warnings only); a failed or missing report keeps the gate closed
  - rejecting a gate needs a reason; it is recorded and fed to the redraft
  - re-running stage N marks the latest attempt of every later stage stale

The pure functions (can_transition, next_stage_allowed, gate_blockers) are unit-tested without a
workspace; the Controller class persists through ControlStore.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from agents.common.store import ControlStore, now

STAGES = {1: "Profile", 2: "Enrich", 3: "Business glossary", 4: "Facts and dimensions", 5: "Metric views",
          6: "Genie assignment", 7: "Genie build", 8: "Benchmarks"}
LAST_STAGE = 8

TRANSITIONS: dict[str, set[str]] = {
    "pending": {"drafting"},
    "drafting": {"awaiting_review", "failed"},
    "awaiting_review": {"approved", "rejected", "stale"},
    "approved": {"executing", "stale"},
    "executing": {"done", "failed"},
    "done": {"stale"},
    "rejected": set(),
    "failed": set(),
    "stale": set(),
}
OPEN_CARD_STATES = {"open", "deferred"}
# Stages whose gate needs a Validator report (stage outputs the Validator knows how to check).
VALIDATED_STAGES = {1, 2}
MAX_AUTO_REDRAFTS = 2
VALIDATOR_PREFIX = "[validator]"
EXECUTE_CHECK_FAILED = "[validator] execute output failed reconciliation"
# A new attempt cannot start while the latest one is in one of these states.
IN_FLIGHT = {"pending", "drafting", "awaiting_review", "approved", "executing"}


class TransitionError(ValueError):
    pass


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, set())


def latest_by_stage(stage_runs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Latest attempt per stage (highest attempt, then latest update)."""
    latest: dict[int, dict[str, Any]] = {}
    for r in stage_runs:
        cur = latest.get(r["stage"])
        if cur is None or (r["attempt"], r["updated_at"]) > (cur["attempt"], cur["updated_at"]):
            latest[r["stage"]] = r
    return latest


def next_stage_allowed(stage: int, stage_runs: list[dict[str, Any]]) -> tuple[bool, str]:
    if stage not in STAGES:
        return False, f"unknown stage {stage}"
    latest = latest_by_stage(stage_runs)
    cur = latest.get(stage)
    if cur is not None and cur["status"] in IN_FLIGHT:
        return False, f"stage {stage} is already {cur['status']} (reject or finish it first)"
    if stage == 1:
        return True, ""
    prev = latest.get(stage - 1)
    if prev is None or prev["status"] != "done":
        return False, f"stage {stage - 1} ({STAGES[stage - 1]}) must be done first"
    return True, ""


def gate_blockers(cards: list[dict[str, Any]]) -> list[str]:
    """Reasons the gate cannot be approved yet (empty list means it can)."""
    return [f"{c['title']} ({c['status']})" for c in cards if c["status"] in OPEN_CARD_STATES]


def validation_blocker(reports: list[dict[str, Any]]) -> str | None:
    """Reason the gate is closed by validation (None means the Validator allows it)."""
    drafts = [r for r in reports if r.get("target") == "draft"]
    if not drafts:
        return "the Validator has not checked this attempt yet"
    latest = max(drafts, key=lambda r: str(r["created_at"]))
    if latest["status"] == "failed":
        return f"the Validator report failed: {latest['summary']}"
    return None


def auto_redrafts_used(stage_runs: list[dict[str, Any]], stage: int) -> int:
    return sum(1 for r in stage_runs if r["stage"] == stage and r["status"] == "rejected"
               and (r.get("error_message") or "").startswith(VALIDATOR_PREFIX))


@dataclass
class Controller:
    store: ControlStore
    require_validation: bool = True

    # ---- sources -------------------------------------------------------------------------------
    def register_source(self, config_yaml: str, user: str) -> str:
        """Validate and store a source registration. Create-only: an existing source is never replaced."""
        from agents.common.config import load_source_config

        cfg = load_source_config(config_yaml)
        if self.store.get("sources", cfg.source_id) is not None:
            raise ValueError(f"source {cfg.source_id} is already registered")
        self.store.insert("sources", {
            "source_id": cfg.source_id, "raw_catalog": cfg.raw_location.catalog, "raw_schema": cfg.raw_location.schema_,
            "target_catalog": cfg.target_location.catalog, "silver_schema": cfg.target_location.silver_schema,
            "gold_schema": cfg.target_location.gold_schema, "description": cfg.description,
            "domain_label": cfg.domain_label, "config_yaml": config_yaml, "registered_by": user,
            "registered_at": now()})
        return cfg.source_id

    # ---- runs ----------------------------------------------------------------------------------
    def create_run(self, source_id: str, user: str) -> str:
        if self.store.get("sources", source_id) is None:
            raise ValueError(f"source {source_id} is not registered")
        run_id = f"{source_id}-{now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
        t = now()
        self.store.insert("runs", {"run_id": run_id, "source_id": source_id, "status": "pending",
                                   "current_stage": 1, "started_by": user, "started_at": t, "updated_at": t})
        return run_id

    def stage_runs(self, run_id: str) -> list[dict[str, Any]]:
        return self.store.select("stage_runs", {"run_id": run_id})

    # ---- stage runs ----------------------------------------------------------------------------
    def start_stage(self, run_id: str, stage: int) -> dict[str, Any]:
        """Create a new pending attempt (the stage runner job moves it to drafting)."""
        runs = self.stage_runs(run_id)
        ok, why = next_stage_allowed(stage, runs)
        if not ok:
            raise TransitionError(why)
        attempt = 1 + max((r["attempt"] for r in runs if r["stage"] == stage), default=0)
        # Re-running a stage invalidates everything downstream that is not already terminal.
        for later, r in latest_by_stage(runs).items():
            if later > stage and can_transition(r["status"], "stale"):
                self._set(r, "stale")
        t = now()
        row = {"stage_run_id": f"{run_id}-s{stage}-a{attempt}", "run_id": run_id, "stage": stage,
               "attempt": attempt, "status": "pending", "started_at": t, "updated_at": t}
        self.store.insert("stage_runs", row)
        self.store.update("runs", run_id, {"current_stage": stage, "status": "in_progress", "updated_at": t})
        return row

    def transition(self, stage_run_id: str, target: str, **fields: Any) -> dict[str, Any]:
        row = self.store.get("stage_runs", stage_run_id)
        if row is None:
            raise TransitionError(f"unknown stage run {stage_run_id}")
        if not can_transition(row["status"], target):
            raise TransitionError(f"cannot go from {row['status']} to {target}")
        if target == "approved":
            blockers = gate_blockers(self.store.select("review_cards", {"stage_run_id": stage_run_id}))
            if blockers:
                raise TransitionError("undecided cards: " + "; ".join(blockers))
            if self.require_validation and row["stage"] in VALIDATED_STAGES:
                why = validation_blocker(self.store.select("validation_reports", {"stage_run_id": stage_run_id}))
                if why:
                    raise TransitionError(f"gate closed: {why}")
        if target == "rejected" and not fields.get("error_message"):
            raise TransitionError("a rejection needs a reason (pass error_message)")
        return self._set(row, target, **fields)

    def revalidate_execute(self, stage_run_id: str, user: str) -> dict[str, Any]:
        """The one way out of `failed`: an attempt whose build finished but whose post-build check failed
        can be marked done when a NEWER execute Validator report on the same attempt passed (e.g. after a
        bug in the check was fixed). The build itself is never rerun and nothing else qualifies."""
        row = self.store.get("stage_runs", stage_run_id)
        if row is None:
            raise TransitionError(f"unknown stage run {stage_run_id}")
        if row["status"] != "failed" or not (row.get("error_message") or "").startswith(EXECUTE_CHECK_FAILED):
            raise TransitionError("only an attempt that failed its post-build Validator check can be revalidated")
        reports = [r for r in self.store.select("validation_reports", {"stage_run_id": stage_run_id})
                   if r.get("target") == "execute"]
        if not reports:
            raise TransitionError("no execute Validator report on this attempt")
        latest = max(reports, key=lambda r: str(r["created_at"]))
        if latest["status"] != "passed":
            raise TransitionError(f"the latest execute Validator report is {latest['status']}: {latest['summary']}")
        if str(latest["created_at"]) <= str(row["updated_at"]):
            raise TransitionError("the passing report must be newer than the failure")
        return self._set(row, "done", error_message=f"[revalidated] by {user}: {latest['report_id']} passed "
                                                      f"({latest['summary']}); earlier failure: {row['error_message'][:300]}")

    def _set(self, row: dict[str, Any], status: str, **fields: Any) -> dict[str, Any]:
        values = {"status": status, "updated_at": now(), **fields}
        self.store.update("stage_runs", row["stage_run_id"], values)
        if status == "done" and row["stage"] == LAST_STAGE:
            self.store.update("runs", row["run_id"], {"status": "done", "finished_at": now(), "updated_at": now()})
        return {**row, **values}
