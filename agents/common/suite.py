"""Suite: a group of source runs that go through Stages 4-8 together (one gold model, one set of
metric views, shared dimensions and a combined Genie agent where the reviewer approves it).

A suite is registered in control.sources like any source, with `kind: suite` in its config_yaml, so
the controller, store, app and stage runner need no schema change. Stage 1-3 run on each member's own
run; Stages 4-8 run on the suite's run. Nothing here is specific to any source or domain.

Also holds the shared-gold naming rules and the default thresholds used by Stages 4-5. They are
config (overridable in the suite YAML), not code constants buried in agents.
"""
from __future__ import annotations

import re

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from agents.common.config import SHARED_GOLD_SCHEMA, SHARED_METRIC_VIEW_SCHEMA

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def _ident(v: str) -> str:
    if not _IDENT.match(v):
        raise ValueError(f"invalid lower-case identifier: {v!r}")
    return v


class SuiteMember(BaseModel):
    source_id: str
    run_id: str


class SuiteTarget(BaseModel):
    catalog: str
    gold_schema: str = SHARED_GOLD_SCHEMA
    metric_view_schema: str = SHARED_METRIC_VIEW_SCHEMA

    @field_validator("catalog", "gold_schema", "metric_view_schema")
    @classmethod
    def _check(cls, v: str) -> str:
        return _ident(v)


class Thresholds(BaseModel):
    """Reviewer-visible defaults (plan open decisions). Percentages are 0-100."""
    max_orphan_pct_per_role: float = Field(1.0, ge=0, le=100)
    min_overlap_pct_shared_dim: float = Field(50.0, ge=0, le=100)
    min_overlap_pct_role_candidate: float = Field(50.0, ge=0, le=100)
    min_benchmark_pass_pct: float = Field(90.0, ge=0, le=100)


class SuiteConfig(BaseModel):
    kind: str = "suite"
    source_id: str = Field(..., description="The suite's own id in control.sources")
    description: str
    members: list[SuiteMember] = Field(..., min_length=1)
    target_location: SuiteTarget
    thresholds: Thresholds = Field(default_factory=Thresholds)
    role_storage_default: str = Field("role_views", pattern=r"^(role_views|joins_only|physical_copies)$")

    @field_validator("source_id")
    @classmethod
    def _sid(cls, v: str) -> str:
        return _ident(v)

    @model_validator(mode="after")
    def _check(self) -> "SuiteConfig":
        if self.kind != "suite":
            raise ValueError("kind must be 'suite'")
        ids = [m.source_id for m in self.members]
        if len(set(ids)) != len(ids):
            raise ValueError("each member source may appear once")
        if self.source_id in ids:
            raise ValueError("a suite cannot be its own member")
        if self.target_location.gold_schema == self.target_location.metric_view_schema:
            raise ValueError("gold and metric view schemas must differ")
        return self

    def member_ids(self) -> list[str]:
        return [m.source_id for m in self.members]

    def run_of(self, source_id: str) -> str:
        for m in self.members:
            if m.source_id == source_id:
                return m.run_id
        raise KeyError(source_id)


def is_suite_config(text: str | None) -> bool:
    try:
        d = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return False
    return isinstance(d, dict) and d.get("kind") == "suite"


def load_suite_config(text: str) -> SuiteConfig:
    return SuiteConfig.model_validate(yaml.safe_load(text))


def suite_source_row(cfg: SuiteConfig, raw_catalog: str, raw_schema: str, config_yaml: str, user: str, at) -> dict:
    """control.sources row for a suite. raw_* repeat the members' (read-only) raw location and
    silver_schema lists the members' silver schemas, so the NOT NULL columns stay meaningful."""
    return {"source_id": cfg.source_id, "raw_catalog": raw_catalog, "raw_schema": raw_schema,
            "target_catalog": cfg.target_location.catalog,
            "silver_schema": ",".join(f"{m}_silver" for m in cfg.member_ids()),
            "gold_schema": cfg.target_location.gold_schema, "description": cfg.description,
            "domain_label": None, "config_yaml": config_yaml, "registered_by": user, "registered_at": at}


# ---- shared-gold naming rules -------------------------------------------------------------------
# dim_<entity>                one dimension for an entity (shared across sources, or only one has it)
# dim_<source>_<entity>       a source's own version when the reviewer keeps two versions apart
# fact_<subject>              a fact combining several sources (rows carry source_system)
# fact_<source>_<subject>     a fact from one source only
# dim_<entity>_<role>         a role view over dim_<entity> (role-playing dimension)
NAME_RX = re.compile(r"^(dim|fact)_[a-z0-9]+(_[a-z0-9]+)*$")


def gold_name(kind: str, subject: str, source_id: str | None = None, role: str | None = None) -> str:
    if kind not in ("dim", "fact"):
        raise ValueError("kind is dim or fact")
    parts = [kind] + ([source_id] if source_id else []) + [subject] + ([role] if role else [])
    name = "_".join(_ident(p) for p in parts)
    if not NAME_RX.match(name):
        raise ValueError(f"invalid gold object name {name!r}")
    return name


def name_problems(planned: list[str], existing: list[str]) -> list[str]:
    """Clashes within the plan and with objects already in the gold schema (create-only)."""
    problems, seen = [], set()
    for n in planned:
        low = n.lower()
        if not NAME_RX.match(low):
            problems.append(f"{n}: does not follow dim_/fact_ naming")
        if low in seen:
            problems.append(f"{n}: planned twice")
        seen.add(low)
    exist = {e.lower() for e in existing}
    problems += [f"{n}: already exists in the gold schema" for n in planned if n.lower() in exist]
    return problems
