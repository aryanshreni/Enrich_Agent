"""Documenter tests: the documents must match the control-table contents exactly."""
import hashlib
import json

from agents.docs.documenter import Documenter, collect_run, render_data_dictionary, render_process_doc, render_run_doc
from tests.test_controller import FakeStore


def _store():
    s = FakeStore()
    s.insert("sources", {"source_id": "src", "raw_catalog": "raw", "raw_schema": "r", "target_catalog": "t",
                         "silver_schema": "src_silver"})
    s.insert("runs", {"run_id": "run1", "source_id": "src", "status": "in_progress", "current_stage": 1,
                      "started_by": "ann", "started_at": "2026-12-01T10:00:00"})
    s.insert("stage_runs", {"stage_run_id": "run1-s1-a1", "run_id": "run1", "stage": 1, "attempt": 1, "status": "rejected",
                            "error_message": "[validator] The Validator found these problems\n- x", "updated_at": "2026-12-01T10:05"})
    s.insert("stage_runs", {"stage_run_id": "run1-s1-a2", "run_id": "run1", "stage": 1, "attempt": 2,
                            "status": "awaiting_review", "artifact_path": "/Volumes/p.json", "updated_at": "2026-12-01T10:09"})
    for cid, tier, title, status in (("c1", "high", "Keep one row per customer id?", "decided"),
                                     ("c2", "medium", "Treat 0 as unknown?", "deferred")):
        s.insert("review_cards", {"card_id": cid, "stage_run_id": "run1-s1-a2", "run_id": "run1", "risk_tier": tier,
                                  "title": title, "status": status, "packet_json": "{}"})
    s.insert("review_decisions", {"decision_id": "d1", "card_id": "c1", "reviewer": "bob@x", "action": "choose",
                                  "option_id": "B", "reason": None, "decided_at": "2026-12-01T11:00:00"})
    s.insert("review_decisions", {"decision_id": "d2", "card_id": "c2", "reviewer": "bob@x", "action": "defer",
                                  "option_id": None, "reason": "ask finance", "decided_at": "2026-12-01T11:01:00"})
    checks = [{"check_id": "a", "category": "coverage", "name": "Finding f covered once", "status": "passed", "detail": ""},
              {"check_id": "b", "category": "grounding", "name": "c1 numbers", "status": "warning", "detail": "[4321]"},
              {"check_id": "c", "category": "stress", "name": "Stress dmy detected", "status": "failed", "detail": "NOT detected"}]
    s.insert("validation_reports", {"report_id": "r1", "stage_run_id": "run1-s1-a2", "run_id": "run1", "stage": 1,
                                    "target": "draft", "status": "failed", "summary": "1 passed, 1 warnings, 1 failed",
                                    "checks_json": json.dumps(checks), "created_at": "2026-12-01T10:10"})
    return s


def test_run_doc_matches_control_tables():
    s = _store()
    doc = render_run_doc(collect_run(s, "run1"))
    for text in ("run1", "raw.r", "t.src_silver", "ann", "rejected", "[validator] The Validator found these problems",
                 "Keep one row per customer id?", "choose B", "bob@x", "2026-12-01 11:00:00", "defer", "ask finance",
                 "1 passed, 1 warnings, 1 failed", "Stress dmy detected", "NOT detected", "c1 numbers", "/Volumes/p.json"):
        assert text in doc, text
    open_part = doc.split("## Open issues")[1]
    assert "Treat 0 as unknown? is deferred" in open_part.replace("'", "") and "Stress dmy detected" in open_part
    # high-risk cards first; the rejected attempt has no cards so it has no section
    assert doc.index("Keep one row") < doc.index("Treat 0") and "attempt 1:" not in doc


def test_process_doc_tracks_code_constants():
    from agents.common.controller import MAX_AUTO_REDRAFTS
    from agents.validation.stress import FAULTS
    doc = render_process_doc()
    assert all(f in doc for f in FAULTS) and f"at most {MAX_AUTO_REDRAFTS} times" in doc


def test_data_dictionary():
    m = {"target_catalog": "t", "target_schema": "src_silver", "run_id": "run1", "approved_at": "2026-12-01",
         "tables": [{"source_table": "cust", "target_table": "customer", "comment": "One row per customer.",
                     "row_rule": {"action": "dedupe_keep_one", "key": ["customer_id"]},
                     "columns": [{"source_column": "cid", "target_column": "customer_id", "target_type": "BIGINT",
                                  "comment": "Customer | key", "transform": {"action": "copy"}},
                                 {"source_column": "junk", "target_column": "junk", "drop": True}]}]}
    doc = render_data_dictionary("src", m)
    assert "## customer" in doc and "customer_id" in doc and "Customer \\| key" in doc and "Dropped source columns: `junk`" in doc
    assert "No approved Stage 2 mapping yet" in render_data_dictionary("src", None)


def test_publish_writes_volume_git_and_index():
    class Files:
        def __init__(self):
            self.up = {}

        def upload(self, path, data, overwrite):
            assert overwrite is False
            self.up[path] = data.read().decode()

    class Client:
        files = Files()

    class Git:
        def commit_files(self, files, message):
            self.files = files
            return "abc123"

    s, client, git = _store(), Client(), Git()
    out = Documenter(s, "cat", git_repo="o/r", client=client, committer=git).publish("run1", "run1-s1-a2")
    assert out["git_sha"] == "abc123" and set(git.files) == {"docs/runs/run1.md", "docs/process.md",
                                                             "docs/data_dictionary/src.md"}
    rows = s.select("doc_artifacts")
    assert len(rows) == 3 and all(r["git_sha"] == "abc123" for r in rows)
    for r in rows:  # index hash = content actually uploaded
        assert hashlib.sha256(client.files.up[r["volume_path"]].encode()).hexdigest() == r["content_sha256"]
        assert r["volume_path"].startswith("/Volumes/cat/artifacts/files/src/docs/")
