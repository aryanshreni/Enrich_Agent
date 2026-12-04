"""Control-table store: the only code path that writes to Delta, and only to <catalog>.control.*.

Safe by construction: callers never pass SQL. Table and column names are checked against the
known control schema, and every value is a bound parameter. Agents use ReadOnlySql for reads
of source data; this store is for run state, cards, decisions, glossary and library rows.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

CONTROL_TABLES: dict[str, tuple[str, ...]] = {
    "sources": ("source_id", "raw_catalog", "raw_schema", "target_catalog", "silver_schema", "gold_schema",
                "description", "domain_label", "config_yaml", "registered_by", "registered_at"),
    "runs": ("run_id", "source_id", "status", "current_stage", "started_by", "started_at", "updated_at", "finished_at"),
    "stage_runs": ("stage_run_id", "run_id", "stage", "attempt", "status", "artifact_path", "artifact_version",
                   "job_run_id", "trace_id", "error_message", "started_at", "updated_at"),
    "review_cards": ("card_id", "stage_run_id", "run_id", "stage", "risk_tier", "title", "packet_json",
                     "depends_on", "status", "created_at", "updated_at"),
    "review_decisions": ("decision_id", "card_id", "reviewer", "reviewer_role", "view_used", "action", "option_id",
                         "edits_json", "reason", "clarity_rating", "clarity_comment", "artifact_version",
                         "trace_id", "decided_at"),
    "decision_library": ("entry_id", "entry_type", "outcome", "source_id", "domain_label", "summary",
                         "payload_json", "match_metadata", "reason", "decision_id", "created_at"),
    "glossary": ("term_id", "source_id", "term", "definition", "synonyms", "column_mappings", "is_conceptual",
                 "origin", "approval_status", "run_id", "updated_at"),
    "genie_assignments": ("assignment_id", "source_id", "genie_space_id", "genie_agent_name", "mode",
                          "overlap_score", "overlap_rationale", "included_assets", "audience", "run_id", "approved_at"),
    "benchmark_results": ("result_id", "run_id", "genie_space_id", "eval_run_id", "question", "expected_sql",
                          "generated_sql", "passed", "source_ids", "failure_diagnosis", "executed_at"),
    "validation_reports": ("report_id", "stage_run_id", "run_id", "stage", "target", "status", "summary", "checks_json",
                           "created_at"),
    "doc_artifacts": ("doc_id", "run_id", "stage_run_id", "source_id", "kind", "volume_path", "git_path", "git_sha",
                      "content_sha256", "created_at"),
}
PRIMARY_KEYS = {"sources": "source_id", "runs": "run_id", "stage_runs": "stage_run_id", "review_cards": "card_id",
                "review_decisions": "decision_id", "decision_library": "entry_id", "glossary": "term_id",
                "genie_assignments": "assignment_id", "benchmark_results": "result_id",
                "validation_reports": "report_id", "doc_artifacts": "doc_id"}
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def now() -> datetime:
    return datetime.now(timezone.utc)


# Array columns whose elements are not strings (everything else array-typed is array<string>).
ARRAY_TYPES: dict[str, str] = {
    "column_mappings": "array<struct<table_name:string,column_name:string>>",
}


def _ph(col: str, value: Any) -> str:
    """Placeholder for a bound value. The SQL connector binds Python lists as an empty array, so
    lists travel as JSON text and are parsed on the warehouse."""
    if isinstance(value, (list, tuple)):
        return f"from_json(:{col}, '{ARRAY_TYPES.get(col, 'array<string>')}')"
    return f":{col}"


def _list_json(col: str, v: Any) -> str:
    if col in ARRAY_TYPES:  # struct elements stay objects
        return json.dumps([dict(x) for x in v])
    return json.dumps([str(x) for x in v])


def _params(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (_list_json(k, v) if isinstance(v, (list, tuple)) else v) for k, v in row.items()}


def _check(table: str, columns: list[str]) -> None:
    if table not in CONTROL_TABLES:
        raise ValueError(f"not a control table: {table}")
    unknown = [c for c in columns if c not in CONTROL_TABLES[table]]
    if unknown:
        raise ValueError(f"unknown columns for {table}: {unknown}")


@dataclass
class ControlStore:
    catalog: str
    warehouse_id: str
    connect: Callable[[], Any] | None = None  # injectable for tests
    _conn: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not _IDENT.match(self.catalog):
            raise ValueError(f"invalid catalog {self.catalog!r}")

    def _connection(self):
        if self._conn is None:
            if self.connect is not None:
                self._conn = self.connect()
            else:
                from databricks import sql as dbsql
                from databricks.sdk.core import Config

                cfg = Config()
                self._conn = dbsql.connect(
                    server_hostname=cfg.host.replace("https://", ""),
                    http_path=f"/sql/1.0/warehouses/{self.warehouse_id}",
                    credentials_provider=lambda: cfg.authenticate,
                )
        return self._conn

    def fqn(self, table: str) -> str:
        _check(table, [])
        return f"{self.catalog}.control.{table}"

    def _run(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._connection().cursor() as cur:
            cur.execute(sql, params)
            if cur.description is None:
                return []
            cols = [d[0] for d in cur.description]
            # array columns arrive as numpy arrays; return plain lists
            return [{c: (v.tolist() if hasattr(v, "tolist") else v) for c, v in zip(cols, r)} for r in cur.fetchall()]

    # ---- reads -------------------------------------------------------------------------------
    def select(self, table: str, where: dict[str, Any] | None = None, order_by: str | None = None,
               limit: int | None = None) -> list[dict[str, Any]]:
        where = where or {}
        _check(table, list(where) + ([order_by.split()[0]] if order_by else []))
        clauses = [f"{c} = :w_{c}" for c in where]
        sql = f"SELECT * FROM {self.fqn(table)}"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if order_by:
            col, *direction = order_by.split()
            if direction and direction[0].upper() not in ("ASC", "DESC"):
                raise ValueError("order direction must be ASC or DESC")
            sql += f" ORDER BY {col} {direction[0].upper() if direction else 'ASC'}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return self._run(sql, {f"w_{c}": v for c, v in where.items()})

    def get(self, table: str, key: str) -> dict[str, Any] | None:
        rows = self.select(table, {PRIMARY_KEYS[table]: key}, limit=1)
        return rows[0] if rows else None

    # ---- writes (control tables only) ----------------------------------------------------------
    def insert(self, table: str, row: dict[str, Any]) -> None:
        _check(table, list(row))
        cols = list(row)
        self._run(f"INSERT INTO {self.fqn(table)} ({', '.join(cols)}) VALUES ({', '.join(_ph(c, row[c]) for c in cols)})",
                  _params(row))

    def upsert(self, table: str, row: dict[str, Any]) -> None:
        """Insert, or update the non-key columns given, matched on the primary key."""
        _check(table, list(row))
        pk = PRIMARY_KEYS[table]
        if pk not in row:
            raise ValueError(f"upsert into {table} needs {pk}")
        cols = list(row)
        sets = ", ".join(f"t.{c} = {_ph(c, row[c])}" for c in cols if c != pk)
        sql = (f"MERGE INTO {self.fqn(table)} t USING (SELECT :{pk} AS {pk}) s ON t.{pk} = s.{pk} "
               + (f"WHEN MATCHED THEN UPDATE SET {sets} " if sets else "")
               + f"WHEN NOT MATCHED THEN INSERT ({', '.join(cols)}) VALUES ({', '.join(_ph(c, row[c]) for c in cols)})")
        self._run(sql, _params(row))

    def update(self, table: str, key: str, values: dict[str, Any]) -> None:
        _check(table, list(values))
        pk = PRIMARY_KEYS[table]
        sets = ", ".join(f"{c} = {_ph(c, v)}" for c, v in values.items())
        self._run(f"UPDATE {self.fqn(table)} SET {sets} WHERE {pk} = :_key", {**_params(values), "_key": key})
