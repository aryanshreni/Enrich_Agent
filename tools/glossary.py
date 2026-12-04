"""Business glossary model and control.glossary access (design doc sections 5 Stage 3 and 10).

A term maps to real silver columns, or is marked conceptual. Role terms (one business role a column
plays, e.g. a date or a person in a given role) carry `role_of` = the entity term they play.
Terms are written only on approval (Stage 3 execute); drafts live in the Volume artifact.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

TermKind = Literal["entity", "attribute", "measure", "role", "status", "concept"]


class ColumnRef(BaseModel):
    table_name: str
    column_name: str

    @field_validator("table_name", "column_name")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", v):
            raise ValueError(f"invalid identifier {v!r}")
        return v


class GlossaryTerm(BaseModel):
    term: str = Field(..., min_length=2, max_length=80)
    kind: TermKind
    definition: str = Field(..., min_length=20, description="Plain language, 1-3 sentences, no SQL")
    synonyms: list[str] = Field(default_factory=list, max_length=10)
    column_mappings: list[ColumnRef] = Field(default_factory=list)
    is_conceptual: bool = False
    role_of: str | None = Field(None, description="For kind=role: the entity term this role plays")
    caveats: str | None = Field(None, description="Known data caveats a reader must know")
    decision_ids: list[str] = Field(default_factory=list, description="Approved decisions this term relies on")

    @model_validator(mode="after")
    def _check(self) -> "GlossaryTerm":
        if self.is_conceptual and self.column_mappings:
            raise ValueError(f"{self.term}: a conceptual term has no column mappings")
        if not self.is_conceptual and not self.column_mappings:
            raise ValueError(f"{self.term}: map at least one column or set is_conceptual")
        if self.kind == "role" and not self.role_of:
            raise ValueError(f"{self.term}: a role term needs role_of")
        if self.kind != "role" and self.role_of:
            raise ValueError(f"{self.term}: role_of is only for role terms")
        low = self.term.strip().lower()
        if any(s.strip().lower() == low for s in self.synonyms):
            raise ValueError(f"{self.term}: a synonym repeats the term")
        return self

    def norm(self) -> str:
        return norm_term(self.term)


def norm_term(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def term_id(source_id: str, term: str) -> str:
    return f"{source_id}:" + hashlib.md5(norm_term(term).encode()).hexdigest()[:12]


def to_row(t: GlossaryTerm, *, source_id: str, run_id: str, origin: str, status: str, at) -> dict[str, Any]:
    return {"term_id": term_id(source_id, t.term), "source_id": source_id, "term": t.term,
            "definition": t.definition + (f" Caveat: {t.caveats}" if t.caveats else ""),
            "synonyms": list(t.synonyms), "column_mappings": [c.model_dump() for c in t.column_mappings],
            "is_conceptual": t.is_conceptual, "origin": origin, "approval_status": status, "run_id": run_id,
            "updated_at": at}


def approved_terms(store, source_ids: list[str] | None = None) -> list[dict[str, Any]]:
    rows = store.select("glossary", {"approval_status": "approved"})
    return [r for r in rows if not source_ids or r["source_id"] in source_ids]
