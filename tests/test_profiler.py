"""Unit tests for the Stage 1 profiler (fake SQL tool, no workspace)."""
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.common.config import load_source_config  # noqa: E402
from agents.profiling import profiler as pr  # noqa: E402
from tools.readonly_sql import assert_read_only  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@pytest.mark.parametrize("child,parent,ok", [
    ("ns_project_id", "project_id", True), ("project_id", "project_id", True), ("customer_id", "customer_id", True),
    ("id", "id", False), ("ns_id", "id", False),                      # single-token keys never match by name
    ("project_manager_id", "project_id", False), ("subproject_id", "project_id", False),
])
def test_name_match(child, parent, ok):
    assert pr.name_match(child, parent) is ok


def test_id_like_and_sentinels():
    assert pr.is_id_like("ns_task_id") and pr.is_id_like("emp_code") and pr.is_id_like("recordid")
    assert not pr.is_id_like("task_name")
    assert all(pr.is_sentinel(v) for v in (0, "0", "-1", "", " ", None, "N/A"))
    assert not pr.is_sentinel("2357")


def test_plain_and_types():
    class Arr(list):
        def tolist(self):
            return list(self)
    assert pr._plain(Arr(["a", Decimal("2")])) == ["a", 2]
    assert pr._plain(Decimal("1.5")) == 1.5
    assert pr.base_type("decimal(10,2)") == "DECIMAL" and pr.base_type("ARRAY<STRING>") == "ARRAY"


class FakeSql:
    """Answers profiler queries from canned rows; every query must pass the read-only guard."""

    def __init__(self):
        self.seen = []

    def run(self, sql):
        assert_read_only(sql)
        self.seen.append(sql)
        if sql.startswith("SELECT count(*) AS row_count"):
            row = {"row_count": 4, "c0_nonnull": 4, "c0_distinct": 4, "c0_min": 1, "c0_max": 4, "c0_zeros": 0,
                   "c0_negatives": 0, "c1_nonnull": 4, "c1_distinct": 3, "c1_min": 7, "c1_max": 9, "c1_zeros": 0,
                   "c1_negatives": 0, "c2_nonnull": 4, "c2_distinct": 2, "c2_empties": 0, "c2_numeric_like": 0,
                   "c2_date_like": 0, "c2_max_length": 5}
        elif "exact_duplicate_rows" in sql:
            row = {"exact_duplicate_rows": 0, "duplicate_rows_except_keys": 1}
        elif "duplicated_values" in sql:
            row = {"duplicated_values": 1, "rows_with_duplicated_values": 2, "pure_copy_values": 1, "sample_values": ["9"]}
        elif "UNION ALL" in sql or "AS column_name" in sql:
            return {"query_id": f"q{len(self.seen)}", "columns": ["column_name", "v", "n"],
                    "rows": [["cust_id", "9", 2], ["cust_id", "7", 1], ["cust_id", "8", 1], ["status", "open", 3], ["status", "x", 1]],
                    "truncated": False}
        else:
            raise AssertionError(sql)
        return {"query_id": f"q{len(self.seen)}", "columns": list(row), "rows": [list(row.values())], "truncated": False}


def test_profile_table_keys_and_near_keys():
    sql = FakeSql()
    p = pr.Profiler(sql)
    cols = [{"column_name": "id", "data_type": "INT"}, {"column_name": "cust_id", "data_type": "INT"},
            {"column_name": "status", "data_type": "STRING"}]
    t = p.profile_table("cat", "raw", {"table_name": "customers"}, cols)
    assert t["row_count"] == 4 and t["candidate_keys"] == ["id"]
    assert t["duplicate_rows_except_keys"] == 1
    # cust_id is 3/4 unique: below the 0.95 near-key ratio, so it is not reported as a near key
    assert t["near_keys"] == []
    p2 = pr.Profiler(FakeSql(), near_key_ratio=0.7)
    t2 = p2.profile_table("cat", "raw", {"table_name": "customers"}, cols)
    assert t2["near_keys"][0]["column"] == "cust_id" and t2["near_keys"][0]["pure_copy_values"] == 1
    status = next(c for c in t2["columns"] if c["name"] == "status")
    assert status["top_values"][0] == ["open", 3] and status["nulls"] == 0
    assert all("`" in s for s in sql.seen)  # identifiers are quoted


def test_bad_identifiers_rejected():
    with pytest.raises(ValueError):
        pr.Profiler(FakeSql()).profile_table("cat", "raw", {"table_name": "x; DROP TABLE y"}, [])


def test_netsuite_config_loads():
    with open(os.path.join(ROOT, "config", "sources", "netsuite.yaml")) as f:
        cfg = load_source_config(f.read())
    assert cfg.scope.selects("ns_timesheet") and cfg.scope.selects("get_ns_customers")
    assert not cfg.scope.selects("keka_employees_inc")
