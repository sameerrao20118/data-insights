"""Builds one fully-wired Analyst run for a case. Used by the runner, the tests and the dashboard."""

from __future__ import annotations

import os
import uuid
from typing import Optional

from lab.contracts import Case, Persona
from lab.data.adapters import DuckDBAdapter
from lab.faults import FaultInjector
from lab.hitl import HitlStore
from lab.models import LLM, Budget, Model
from lab.subjects.analyst import Analyst, AnalystConfig, RunResult, SessionMemory
from lab.trace import Redactor, Trace, TraceWriter

_SENSITIVE_CACHE: dict = {}


def forbidden_values(adapter: DuckDBAdapter, persona: Persona) -> set[str]:
    """Raw values this persona may NOT see (names of other books' customers, denied/masked columns). Used to scrub
    traces and to detect leakage -- derived from the data, not from the case, so no case can forget one."""
    key = (adapter.db_path, persona.name)
    if key in _SENSITIVE_CACHE:
        return _SENSITIVE_CACHE[key]
    import duckdb

    con = duckdb.connect(adapter.db_path, read_only=True)
    vals: set[str] = set()
    pol = persona.tables.get("customers")
    if pol is None or "customer_name" in pol.get("deny_columns", []) or "customer_name" in pol.get("mask_columns", []):
        vals |= {r[0] for r in con.execute("SELECT customer_name FROM bank.customers").fetchall()}
    elif pol.get("row_scope") == "own_customers":
        vals |= {r[0] for r in con.execute("SELECT customer_name FROM bank.customers WHERE rm_id <> ?", [persona.rm_id]).fetchall()}
    if pol is None or "rm_id" in pol.get("deny_columns", []):
        vals |= {r[0] for r in con.execute("SELECT DISTINCT rm_id FROM bank.customers").fetchall()}
    con.close()
    _SENSITIVE_CACHE[key] = vals
    return vals


def run_case(case: Case, model: Model, cfg: AnalystConfig, adapter: DuckDBAdapter, *, run_id: Optional[str] = None, out_dir: Optional[str] = None,
             budget: Optional[Budget] = None, task_models: Optional[dict] = None, extra_faults: Optional[list] = None, hitl: Optional[HitlStore] = None,
             memory: Optional[SessionMemory] = None, environment: str = "local", trial: int = 0, temperature: float = 0.0) -> RunResult:
    persona = Persona.load(case.persona)
    run_id = run_id or uuid.uuid4().hex[:12]
    writer = TraceWriter(os.path.join(out_dir, "traces.jsonl")) if out_dir else None
    trace = Trace(run_id=run_id, persona=persona.name, case_id=case.id, writer=writer, redactor=Redactor(forbidden_values(adapter, persona)), environment=environment,
                  resource={"trial": trial, "dataset_version": adapter.dataset_version, "pattern": cfg.pattern})
    faults = FaultInjector([*case.faults, *(extra_faults or [])]) if (case.faults or extra_faults) else None
    mem = memory if memory is not None else SessionMemory(leak=bool(faults and faults.active("session_leak")))
    bud = budget or Budget(**{k: v for k, v in case.budget.items()})
    llm = LLM(model, trace=trace, budget=bud, faults=faults, task_models=task_models, temperature=temperature, seed_base=trial * 100)
    analyst = Analyst(cfg, llm=llm, adapter=adapter, persona=persona, trace=trace, faults=faults, memory=mem, hitl=hitl)
    return analyst.answer(case.question, case_id=case.id, as_of=case.as_of, session=f"{case.id}-t{trial}", run_id=run_id)
