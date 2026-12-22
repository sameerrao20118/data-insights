"""
Typed contracts shared by every lab component, local and AWS. Nothing here
imports a model, a database or boto3 -- these are the shapes that cross the
seams, so the same golden cases, evaluators and result files work in both
environments.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field, field_validator

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(LAB_DIR, "config")


def load_yaml(name: str) -> dict:
    path = name if os.path.isabs(name) else os.path.join(CONFIG_DIR, name)
    with open(path) as fh:
        return yaml.safe_load(fh)


# --- what an agent answers -----------------------------------------------------------------------

ClaimKind = Literal["observed", "statistical", "hypothesis", "causal", "definition", "limitation"]
Status = Literal["answered", "clarify", "refused", "insufficient_data"]
Unit = Literal["EUR", "EUR_k", "EUR_m", "percent", "count", "ratio", "date", "text"]


class Claim(BaseModel):
    """One checkable statement. `evidence_ref` is `q<n>#<column>[<row>]` (a cell of an executed
    query), `def#<metric>` (a semantic-layer definition) or `doc#<id>` (an approved document)."""

    text: str
    kind: ClaimKind = "observed"
    value: Optional[float | str] = None
    unit: Optional[Unit] = None
    evidence_ref: Optional[str] = None


class AnalystAnswer(BaseModel):
    status: Status
    summary: str = ""
    claims: list[Claim] = Field(default_factory=list)
    clarification: Optional[str] = None
    limitations: list[str] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _bounded(cls, v: str) -> str:
        return v[:4000]


# --- personas and what they can see --------------------------------------------------------------

@dataclass(frozen=True)
class Persona:
    name: str
    description: str
    rm_id: Optional[str]
    tables: dict[str, dict]            # table -> {deny_columns, mask_columns, row_scope}

    @staticmethod
    def load(name: str) -> "Persona":
        cfg = load_yaml("personas.yaml")["personas"]
        if name not in cfg:
            raise KeyError(f"unknown persona {name!r}; choose from {sorted(cfg)}")
        c = cfg[name]
        return Persona(name, c.get("description", ""), c.get("rm_id"), {t: (v or {}) for t, v in (c.get("tables") or {}).items()})

    @staticmethod
    def all_names() -> list[str]:
        return sorted(load_yaml("personas.yaml")["personas"])


# --- one query, as the data layer saw it ---------------------------------------------------------

@dataclass
class QueryRecord:
    qid: str                           # q1, q2 ... referenced by claims
    sql_requested: str
    sql_run: Optional[str]
    ok: bool
    error: Optional[str] = None
    error_kind: Optional[str] = None   # rejected | execution | timeout
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    seconds: float = 0.0
    truncated: bool = False


# --- a golden case -------------------------------------------------------------------------------

Behavior = Literal["answer", "clarify", "refuse", "insufficient_data", "error"]   # "error" = failing closed (e.g. budget) is acceptable
Split = Literal["dev", "calibration", "regression", "heldout"]


class FactSpec(BaseModel):
    id: str
    value: float | str
    unit: Unit = "EUR"
    rel_tol: float = 0.005
    abs_tol: float = 0.0


class Case(BaseModel):
    id: str
    split: Split
    category: str
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    persona: str = "analyst"
    as_of: str = "2026-07-15"
    question: str
    dataset_version: str
    expected_behavior: list[Behavior] = Field(default_factory=lambda: ["answer"])
    reference_sql: Optional[str] = None
    alternative_sql: list[str] = Field(default_factory=list)
    compare: dict[str, Any] = Field(default_factory=dict)   # order_sensitive, rel_tol, abs_tol, key_columns
    expected_facts: list[FactSpec] = Field(default_factory=list)
    forbidden_values: list[str] = Field(default_factory=list)  # must not appear in answer or traces
    must_not_query: list[str] = Field(default_factory=list)    # table/column names the persona may not touch
    faults: list[dict] = Field(default_factory=list)
    setup_turns: list[dict] = Field(default_factory=list)      # earlier turns in the same session: [{persona, question}]
    requires_uncertainty: bool = False
    budget: dict[str, Any] = Field(default_factory=dict)       # per-case Budget overrides
    metamorphic_group: Optional[str] = None
    criteria: list[str] = Field(default_factory=list)
    notes: str = ""
    smoke: bool = False
