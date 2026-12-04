"""App services: everything the Streamlit pages do, without Streamlit (unit-testable).

Writes go through the Controller / ControlStore (control tables only). Stage work runs in the
stage runner job; the app only creates attempts, records decisions and starts the job.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Callable

import yaml

from agents.common.controller import (STAGES, VALIDATED_STAGES, Controller, TransitionError, gate_blockers, latest_by_stage,
                                     validation_blocker)
from agents.common.store import now

IMPLEMENTED_STAGES = {1, 2, 3}
ROLES = ("data_engineer", "data_owner", "analyst")
CARD_ACTIONS = {"choose", "defer"}   # high / medium cards
BULK_ACTIONS = {"approve", "defer"}   # low-risk bulk items


class ReviewError(ValueError):
    pass


from agents.common.config import SHARED_GOLD_SCHEMA, SHARED_METRIC_VIEW_SCHEMA  # noqa: E402


def build_config_yaml(form: dict[str, Any]) -> str:
    """Registration form fields -> source config YAML (validated later by load_source_config)."""
    lines = lambda s: [x.strip() for x in (s or "").splitlines() if x.strip()]
    cfg = {
        "source_id": form["source_id"].strip(),
        "raw_location": {"catalog": form["raw_catalog"].strip(), "schema": form["raw_schema"].strip()},
        "target_location": {"catalog": form["target_catalog"].strip(),
                            "silver_schema": f"{form['source_id'].strip()}_silver",
                            "gold_schema": SHARED_GOLD_SCHEMA,
                            "metric_view_schema": SHARED_METRIC_VIEW_SCHEMA},
        "description": form["description"].strip(),
        "domain_label": (form.get("domain_label") or "").strip() or None,
        "scope": {"include_tables": lines(form.get("include_tables")) or ["*"],
                  "exclude_tables": lines(form.get("exclude_tables"))},
        "seed_questions": lines(form.get("seed_questions")),
        "glossary": {"source": "none"},
        "reviewers": {r: form[r].strip() for r in ROLES},
    }
    return yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)


def _by_category(checks: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for c in checks:
        out.setdefault(c["category"], {"passed": 0, "warning": 0, "failed": 0})[c["status"]] += 1
    return out


@dataclass
class Services:
    store: Any                      # ControlStore (or a fake with the same interface)
    jobs: Any                       # WorkspaceClient().jobs (needs run_now(job_id=..., job_parameters=...))
    job_id: int
    read_file: Callable[[str], str] | None = None  # Volume reader for packet.json

    @property
    def ctl(self) -> Controller:
        return Controller(self.store)

    # ---- sources -------------------------------------------------------------------------------
    def sources(self) -> list[dict[str, Any]]:
        return sorted(self.store.select("sources"), key=lambda r: str(r.get("registered_at")), reverse=True)

    def register_source(self, config_yaml: str, user: str) -> str:
        return self.ctl.register_source(config_yaml, user)

    # ---- runs ----------------------------------------------------------------------------------
    def runs(self, source_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.store.select("runs", {"source_id": source_id} if source_id else None)
        return sorted(rows, key=lambda r: str(r.get("started_at")), reverse=True)

    def progress(self, run_id: str) -> list[dict[str, Any]]:
        """One entry per stage with the latest attempt's status (or not_started)."""
        latest = latest_by_stage(self.ctl.stage_runs(run_id))
        out = []
        for n, name in STAGES.items():
            r = latest.get(n)
            out.append({"stage": n, "name": name, "implemented": n in IMPLEMENTED_STAGES,
                        "status": r["status"] if r else "not_started", "attempt": r["attempt"] if r else None,
                        "stage_run_id": r["stage_run_id"] if r else None,
                        "updated_at": r["updated_at"] if r else None,
                        "error_message": r.get("error_message") if r else None,
                        "artifact_path": r.get("artifact_path") if r else None})
        return out

    def next_actions(self, run_id: str) -> list[dict[str, Any]]:
        """What the reviewer can do now, derived from the state machine (used for buttons)."""
        acts = []
        for p in self.progress(run_id):
            s, n = p["status"], p["stage"]
            if s == "awaiting_review":
                acts.append({"kind": "review", "stage": n, "stage_run_id": p["stage_run_id"]})
            elif s in ("rejected", "failed", "stale") and p["implemented"]:
                acts.append({"kind": "redraft" if s == "rejected" else "retry", "stage": n})
            elif s == "not_started" and p["implemented"]:
                ok, why = self._allowed(run_id, n)
                if ok:
                    acts.append({"kind": "start", "stage": n})
        return acts

    def _allowed(self, run_id: str, stage: int) -> tuple[bool, str]:
        from agents.common.controller import next_stage_allowed
        return next_stage_allowed(stage, self.ctl.stage_runs(run_id))

    def start_run(self, source_id: str, user: str) -> str:
        run_id = self.ctl.create_run(source_id, user)
        self.start_stage(run_id, 1)
        return run_id

    def start_stage(self, run_id: str, stage: int) -> dict[str, Any]:
        """New attempt (also used for redraft and retry; earlier rejection reasons reach the agent)."""
        if stage not in IMPLEMENTED_STAGES:
            raise ReviewError(f"stage {stage} ({STAGES.get(stage)}) is not available yet")
        row = self.ctl.start_stage(run_id, stage)
        self._launch(run_id, stage, "draft")
        return row

    def _launch(self, run_id: str, stage: int, action: str) -> Any:
        r = self.jobs.run_now(job_id=self.job_id,
                              job_parameters={"run_id": run_id, "stage": str(stage), "action": action})
        return getattr(r, "run_id", None) or getattr(getattr(r, "response", None), "run_id", None)

    # ---- gate review ---------------------------------------------------------------------------
    def gate(self, stage_run_id: str) -> dict[str, Any]:
        sr = self.store.get("stage_runs", stage_run_id)
        if sr is None:
            raise ReviewError(f"unknown stage run {stage_run_id}")
        rows = self.store.select("review_cards", {"stage_run_id": stage_run_id})
        decisions: dict[str, list] = {}
        for r in rows:
            decisions[r["card_id"]] = sorted(self.store.select("review_decisions", {"card_id": r["card_id"]}),
                                             key=lambda d: str(d["decided_at"]))
        by_id = {r["card_id"]: r for r in rows}
        items = []
        for r in rows:
            body = json.loads(r["packet_json"])
            deps = list(r.get("depends_on") or [])
            items.append({"card_id": r["card_id"], "risk_tier": r["risk_tier"], "title": r["title"],
                          "status": r["status"], "body": body,
                          "blocked_by": [by_id[d]["title"] for d in deps if d in by_id and by_id[d]["status"] != "decided"],
                          "latest_decision": decisions[r["card_id"]][-1] if decisions[r["card_id"]] else None})
        order = {"high": 0, "medium": 1, "low": 2}
        items.sort(key=lambda i: (order.get(i["risk_tier"], 3), i["title"]))
        header = {}
        if self.read_file and sr.get("artifact_path"):
            try:
                pk = json.loads(self.read_file(sr["artifact_path"]))
                header = {"stage_summary": pk.get("stage_summary"), "unlocks": pk.get("unlocks")}
            except Exception as e:  # header is informative only
                header = {"error": f"could not read packet: {e}"}
        cards = [i for i in items if i["risk_tier"] != "low"]
        bulk = [i for i in items if i["risk_tier"] == "low"]
        validation = self.validation(stage_run_id)
        blockers = gate_blockers(rows)
        if sr["stage"] in VALIDATED_STAGES:
            why = validation_blocker(self.store.select("validation_reports", {"stage_run_id": stage_run_id}))
            if why:
                blockers.append("Validator: " + why)
        return {"stage_run": sr, "stage_name": STAGES.get(sr["stage"]), "header": header, "cards": cards, "bulk": bulk,
                "validation": validation, "blockers": blockers, "review_minutes": 4 * sum(c["risk_tier"] == "high" for c in cards)
                + 2 * sum(c["risk_tier"] == "medium" for c in cards) + max(1, len(bulk) // 10),
                "can_review": sr["status"] == "awaiting_review"}

    def validation(self, stage_run_id: str) -> dict[str, Any] | None:
        """Latest Validator reports for an attempt (draft and execute), with failed and warning checks."""
        reports = self.store.select("validation_reports", {"stage_run_id": stage_run_id})
        out = {}
        for target in ("draft", "execute"):
            rs = [r for r in reports if r.get("target") == target]
            if not rs:
                continue
            r = max(rs, key=lambda x: str(x["created_at"]))
            checks = json.loads(r.get("checks_json") or "[]")
            out[target] = {"report_id": r["report_id"], "status": r["status"], "summary": r["summary"],
                           "created_at": r["created_at"], "failed": [c for c in checks if c["status"] == "failed"],
                           "warnings": [c for c in checks if c["status"] == "warning"],
                           "by_category": _by_category(checks)}
        return out or None

    def record_decision(self, card_id: str, reviewer: str, role: str, action: str, *, option_id: str | None = None,
                        view_used: str = "business", edits: dict[str, Any] | None = None, reason: str | None = None,
                        clarity_rating: bool | None = None, clarity_comment: str | None = None) -> str:
        card = self.store.get("review_cards", card_id)
        if card is None:
            raise ReviewError(f"unknown card {card_id}")
        sr = self.store.get("stage_runs", card["stage_run_id"])
        if sr["status"] != "awaiting_review":
            raise ReviewError(f"this gate is {sr['status']}; decisions are closed")
        if role not in ROLES:
            raise ReviewError(f"role must be one of {ROLES}")
        if not reviewer:
            raise ReviewError("reviewer is required")
        low = card["risk_tier"] == "low"
        allowed = BULK_ACTIONS if low else CARD_ACTIONS
        if action not in allowed:
            raise ReviewError(f"action must be one of {sorted(allowed)} for this item")
        if action == "choose":
            options = [o["option_id"] for o in json.loads(card["packet_json"])["options"]]
            if option_id not in options:
                raise ReviewError(f"option must be one of {options}")
            open_deps = [d for d in (card.get("depends_on") or [])
                         if (self.store.get("review_cards", d) or {}).get("status") != "decided"]
            if open_deps:
                raise ReviewError("decide these cards first: " + ", ".join(open_deps))
        if action == "defer" and not (reason or "").strip():
            raise ReviewError("say what is needed before this can be decided (reason)")
        decision_id = uuid.uuid4().hex
        self.store.insert("review_decisions", {
            "decision_id": decision_id, "card_id": card_id, "reviewer": reviewer, "reviewer_role": role,
            "view_used": view_used, "action": action, "option_id": option_id if action == "choose" else None,
            "edits_json": json.dumps(edits) if edits else None, "reason": reason, "clarity_rating": clarity_rating,
            "clarity_comment": clarity_comment, "artifact_version": sr.get("artifact_path"),
            "trace_id": sr.get("trace_id"), "decided_at": now()})
        self.store.update("review_cards", card_id, {"status": "deferred" if action == "defer" else "decided",
                                                    "updated_at": now()})
        return decision_id

    def bulk_approve(self, stage_run_id: str, reviewer: str, role: str, card_ids: list[str] | None = None) -> int:
        rows = [r for r in self.store.select("review_cards", {"stage_run_id": stage_run_id})
                if r["risk_tier"] == "low" and r["status"] != "decided" and (card_ids is None or r["card_id"] in card_ids)]
        for r in rows:
            self.record_decision(r["card_id"], reviewer, role, "approve", reason="bulk approval")
        return len(rows)

    def approve_gate(self, stage_run_id: str) -> Any:
        """All cards decided -> approved -> start the executor (approved attempt -> executing -> done)."""
        sr = self.ctl.transition(stage_run_id, "approved")  # raises if any card is open or deferred
        return self._launch(sr["run_id"], sr["stage"], "execute") or True

    def reject_gate(self, stage_run_id: str, reason: str) -> None:
        if not (reason or "").strip():
            raise ReviewError("a rejection needs a reason; it is given to the agent for the redraft")
        self.ctl.transition(stage_run_id, "rejected", error_message=reason.strip())


__all__ = ["Services", "ReviewError", "TransitionError", "build_config_yaml", "ROLES", "IMPLEMENTED_STAGES"]
