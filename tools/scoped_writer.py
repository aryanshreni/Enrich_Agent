"""Scoped writer: the only code path that creates data objects, limited to approved schemas.

Create-only by construction. One statement per call, and it must be one of:
  CREATE SCHEMA IF NOT EXISTS <catalog>.<schema> [COMMENT '...']
  CREATE TABLE <catalog>.<schema>.<name> [(...)] [COMMENT '...'] AS <read-only query>
  CREATE VIEW  <catalog>.<schema>.<name> [(col [COMMENT '...'], ...)] [COMMENT '...'] AS <read-only query>
  COMMENT ON TABLE|VIEW <catalog>.<schema>.<name> IS '...'
  COMMENT ON COLUMN <catalog>.<schema>.<name>.<column> IS '...'
Never OR REPLACE, IF NOT EXISTS on tables or views (an existing object makes the call fail),
DROP, INSERT, UPDATE, DELETE, MERGE or ALTER. The catalog must be the writer's catalog and the
schema must match one of allowed_schemas (fnmatch patterns, e.g. "stress_*" or "netsuite_silver").
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from tools.readonly_sql import ReadOnlyViolation, assert_read_only

_ID = r"`?([A-Za-z_][A-Za-z0-9_]*)`?"
_STR = r"'(?:[^'\\]|\\.)*'"
_CREATE_SCHEMA = re.compile(rf"^CREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\s+{_ID}\.{_ID}(\s+COMMENT\s+{_STR})?$", re.I | re.S)
_CREATE_OBJ = re.compile(rf"^CREATE\s+(TABLE|VIEW)\s+{_ID}\.{_ID}\.{_ID}(\s.*)$", re.I | re.S)
_COMMENT_OBJ = re.compile(rf"^COMMENT\s+ON\s+(TABLE|VIEW)\s+{_ID}\.{_ID}\.{_ID}\s+IS\s+({_STR}|NULL)$", re.I | re.S)
_COMMENT_COL = re.compile(rf"^COMMENT\s+ON\s+COLUMN\s+{_ID}\.{_ID}\.{_ID}\.{_ID}\s+IS\s+({_STR}|NULL)$", re.I | re.S)
_MIDDLE = re.compile(rf"^\s*(\((?:[^'()]|{_STR}|\([^()]*\))*\))?\s*(COMMENT\s+{_STR})?\s*$", re.I | re.S)


class WriteViolation(ValueError):
    pass


def sql_string(text: str | None) -> str:
    """Databricks SQL string literal (backslash escapes)."""
    if text is None:
        return "NULL"
    return "'" + str(text).replace("\\", "\\\\").replace("'", "\\'") + "'"


def q(ident: str) -> str:
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", ident):
        raise WriteViolation(f"invalid identifier {ident!r}")
    return f"`{ident}`"


def _outside_quotes(text: str):
    """Yield (index, char, depth) for characters outside string literals and backticks."""
    depth, i, quote = 0, 0, None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == "'":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", "`", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        yield i, ch, depth
        i += 1


def _split_as(rest: str) -> tuple[str, str]:
    """Split '<middle> AS <query>' at the first top-level AS keyword."""
    for i, ch, depth in _outside_quotes(rest):
        if depth == 0 and ch in "aA" and rest[i:i + 2].upper() == "AS" and (i == 0 or not rest[i - 1].isalnum() and rest[i - 1] != "_") \
                and (i + 2 < len(rest) and rest[i + 2].isspace()):
            return rest[:i], rest[i + 2:]
    raise WriteViolation("CREATE TABLE/VIEW must be '... AS <query>'")


def check_statement(statement: str, catalog: str, allowed_schemas: list[str]) -> dict[str, str]:
    """Validate one statement; returns {kind, schema, name}. Raises WriteViolation."""
    text = statement.strip().rstrip(";").strip()
    if not text:
        raise WriteViolation("empty statement")
    if any(ch == ";" for _, ch, _ in _outside_quotes(text)):
        raise WriteViolation("only one statement is allowed")

    def scope(cat: str, sch: str) -> None:
        if cat.lower() != catalog.lower():
            raise WriteViolation(f"catalog {cat!r} is not the writer catalog {catalog!r}")
        if not any(fnmatch.fnmatch(sch.lower(), p.lower()) for p in allowed_schemas):
            raise WriteViolation(f"schema {sch!r} is not in the allowed schemas {allowed_schemas}")

    m = _CREATE_SCHEMA.match(text)
    if m:
        scope(m.group(1), m.group(2))
        return {"kind": "create_schema", "schema": m.group(2), "name": ""}
    m = _CREATE_OBJ.match(text)
    if m:
        kind, cat, sch, name, rest = m.groups()
        scope(cat, sch)
        middle, query = _split_as(rest)
        if not _MIDDLE.match(middle):
            raise WriteViolation(f"unsupported clause before AS: {middle.strip()[:80]!r}")
        try:
            assert_read_only(query)
        except ReadOnlyViolation as e:
            raise WriteViolation(f"the query part must be read-only: {e}") from e
        return {"kind": f"create_{kind.lower()}", "schema": sch, "name": name}
    for rx, kind in ((_COMMENT_OBJ, "comment_object"), (_COMMENT_COL, "comment_column")):
        m = rx.match(text)
        if m:
            groups = m.groups()
            cat, sch, name = (groups[1], groups[2], groups[3]) if kind == "comment_object" else groups[:3]
            scope(cat, sch)
            return {"kind": kind, "schema": sch, "name": name}
    raise WriteViolation("statement type is not allowed (create-only writer)")


@dataclass
class ScopedWriter:
    warehouse_id: str
    catalog: str
    allowed_schemas: list[str]
    connect: Callable[[], Any] | None = None  # injectable for tests
    log: list[dict[str, Any]] = field(default_factory=list)
    _conn: Any = field(default=None, init=False, repr=False)

    def _connection(self):
        if self._conn is None:
            if self.connect is not None:
                self._conn = self.connect()
            else:
                from databricks import sql as dbsql
                from databricks.sdk.core import Config

                cfg = Config()
                self._conn = dbsql.connect(server_hostname=cfg.host.replace("https://", ""),
                                           http_path=f"/sql/1.0/warehouses/{self.warehouse_id}",
                                           credentials_provider=lambda: cfg.authenticate)
        return self._conn

    def execute(self, statement: str) -> dict[str, str]:
        info = check_statement(statement, self.catalog, self.allowed_schemas)
        text = statement.strip().rstrip(";").strip()
        with self._connection().cursor() as cur:
            cur.execute(text)
        self.log.append({**info, "sql": text})
        return info
