"""Validation report: what the Validator subagent checked, and whether the gate may open.

Status rules:
  - any failed check in a blocking category -> report failed (the gate stays closed)
  - answer_key checks are informational: they compare with the held-out manual build and can only
    warn, so the agents are never tuned to the answer key through the gate
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from agents.common.store import now

Status = Literal["passed", "warning", "failed"]
NON_BLOCKING = {"answer_key"}


class VCheck(BaseModel):
    check_id: str
    category: str = Field(..., description="coverage | evidence | recompute | objects | grounding | stress | critic | "
                                           "mapping | reconciliation | answer_key")
    name: str
    status: Status
    expected: Any = None
    actual: Any = None
    detail: str = ""


class ValidationReport(BaseModel):
    report_id: str
    stage_run_id: str
    run_id: str
    stage: int
    target: Literal["draft", "execute", "promote"]
    status: Status
    summary: str
    checks: list[VCheck]
    created_at: str

    def counts(self) -> dict[str, int]:
        out = {"passed": 0, "warning": 0, "failed": 0}
        for c in self.checks:
            out[c.status] += 1
        return out

    def failures(self) -> list[VCheck]:
        return [c for c in self.checks if c.status == "failed" and c.category not in NON_BLOCKING]


def overall(checks: list[VCheck]) -> Status:
    blocking = [c for c in checks if c.category not in NON_BLOCKING]
    if any(c.status == "failed" for c in blocking):
        return "failed"
    if any(c.status != "passed" for c in checks):
        return "warning"
    return "passed"


def make_report(stage_run_id: str, run_id: str, stage: int, target: str, checks: list[VCheck]) -> ValidationReport:
    for c in checks:  # answer-key checks never block
        if c.category in NON_BLOCKING and c.status == "failed":
            c.status = "warning"
    status = overall(checks)
    n = {s: sum(1 for c in checks if c.status == s) for s in ("passed", "warning", "failed")}
    by_cat: dict[str, int] = {}
    for c in checks:
        if c.status == "failed":
            by_cat[c.category] = by_cat.get(c.category, 0) + 1
    summary = (f"{n['passed']} passed, {n['warning']} warnings, {n['failed']} failed"
               + (f" (failed: {', '.join(f'{k} {v}' for k, v in sorted(by_cat.items()))})" if by_cat else ""))
    return ValidationReport(report_id=f"{stage_run_id}:{target}:{uuid.uuid4().hex[:8]}", stage_run_id=stage_run_id,
                            run_id=run_id, stage=stage, target=target, status=status, summary=summary, checks=checks,
                            created_at=now().isoformat())


def save_report(store, report: ValidationReport) -> None:
    store.insert("validation_reports", {
        "report_id": report.report_id, "stage_run_id": report.stage_run_id, "run_id": report.run_id,
        "stage": report.stage, "target": report.target, "status": report.status, "summary": report.summary,
        "checks_json": json.dumps([c.model_dump() for c in report.checks], default=str), "created_at": now()})


def latest_report(store, stage_run_id: str, target: str = "draft") -> dict[str, Any] | None:
    rows = [r for r in store.select("validation_reports", {"stage_run_id": stage_run_id}) if r["target"] == target]
    return max(rows, key=lambda r: str(r["created_at"])) if rows else None


def redraft_reason(report: ValidationReport, limit: int = 25) -> str:
    """Rejection text fed to the producing agent on an automatic redraft (no answer-key content)."""
    lines = [f"- [{c.category}] {c.name}: {c.detail}"[:400] for c in report.failures()[:limit]]
    return "[validator] The Validator found these problems; fix every one:\n" + "\n".join(lines)
