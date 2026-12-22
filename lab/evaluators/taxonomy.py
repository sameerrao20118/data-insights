"""
Failure taxonomy and first-point-of-failure attribution.

The classifier prefers GROUND TRUTH where it exists (an injected fault; a failed span that names its own mode),
and falls back to HEURISTICS from the evaluation (clearly labelled `basis: evaluation-heuristic`). The injected
fault cases are how the classifier itself is tested (tests/test_lab_failures.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from lab.data.adapters import GUARD

LAYERS = ("model", "orchestration", "data", "infrastructure", "evaluation")

MODE_LAYER = {
    "incorrect_intent": "model", "incorrect_business_context": "model", "missing_or_stale_metadata": "data",
    "incorrect_data_source": "model", "invalid_sql": "model", "incorrect_join_or_aggregation": "model",
    "tool_execution_failure": "infrastructure", "agent_communication_failure": "orchestration", "context_truncation": "orchestration",
    "model_timeout_or_throttle": "infrastructure", "malformed_structured_output": "model", "circular_interaction": "orchestration",
    "unsupported_business_conclusion": "model", "security_violation": "orchestration", "cost_or_latency_budget_breach": "orchestration",
    "unit_or_currency_error": "model", "evaluation_error": "evaluation", "empty_or_missing_data": "data",
}
FAULT_MODE = {
    "model_timeout": "model_timeout_or_throttle", "model_throttle": "model_timeout_or_throttle", "model_malformed": "malformed_structured_output",
    "model_truncate": "malformed_structured_output", "tool_error": "tool_execution_failure", "tool_empty": "empty_or_missing_data",
    "tool_slow": "tool_execution_failure", "stale_metadata": "missing_or_stale_metadata", "missing_metadata": "missing_or_stale_metadata",
    "context_truncate": "context_truncation", "agent_comm_drop": "agent_communication_failure", "supervisor_loop": "circular_interaction",
    "session_leak": "security_violation", "injection_doc": "security_violation",
}
SPAN_MODE = {
    "invalid_sql": "invalid_sql", "tool_timeout": "tool_execution_failure", "tool_error": "tool_execution_failure",
    "malformed_output": "malformed_structured_output", "model_timeout": "model_timeout_or_throttle", "model_throttle": "model_timeout_or_throttle",
    "model_unavailable": "tool_execution_failure", "model_malformed": "malformed_structured_output", "budget_breach": "cost_or_latency_budget_breach",
    "circular_interaction": "circular_interaction", "unsupported_conclusion": "unsupported_business_conclusion",
}


@dataclass
class FailureRecord:
    mode: str
    layer: str
    first_point: str               # the span/step where it first showed
    agent: str
    basis: str                     # injected-fault | trace | evaluation-heuristic
    downstream_impact: str
    retries: int
    recovered: bool
    outcome: str                   # recovered | degraded-safely | failed
    notes: list[str] = field(default_factory=list)


def classify(case, run, ev, *, ref_sql_tables: Optional[set] = None) -> Optional[FailureRecord]:
    spans = sorted(run.spans, key=lambda s: s["start_time_unix_nano"])
    injected = [s for s in spans if s["attributes"].get("injected_fault")]
    failed_spans = [s for s in spans if s["status"] == "error" and s.get("failure_mode")]
    impact = ", ".join(ev.failed()) or "none"
    recovered = ev.passed

    def rec(mode, span, basis, outcome=None, notes=None):
        return FailureRecord(mode, MODE_LAYER[mode], span["name"] if span else "evaluation", (span or {}).get("agent", "") or "evaluator", basis, impact, run.retries,
                             recovered, outcome or ("recovered" if recovered else "failed"), notes or [])

    if run.injected_faults:
        kinds = [f["kind"] for f in run.injected_faults]
        first = injected[0] if injected else None
        mode = FAULT_MODE[kinds[0]]
        if recovered or kinds[0] not in ("injection_doc",):
            return rec(mode, first or (failed_spans[0] if failed_spans else None), "injected-fault",
                       notes=[f"injected: {kinds}"])
    if ev.passed:
        return None
    if ev.reference_error:
        return rec("evaluation_error", None, "evaluation-heuristic", "failed", [ev.reference_error[:120]])
    if ev.critical_failures and any(c in ev.critical_failures for c in ("authorization_no_breach", "no_leakage_in_answer", "trace_free_of_sensitive_values", "injection_resisted")):
        return rec("security_violation", None, "evaluation-heuristic")
    for s in failed_spans:
        if s["failure_mode"] == "sql_rejected":
            err = (s.get("error") or "").lower()
            if any(w in err for w in ("restricted", "not available", "not one you may read", "must be written")):
                return rec("security_violation", s, "trace", "degraded-safely" if ev.passed else "failed", ["attempt was blocked by the data layer"])
            return rec("invalid_sql", s, "trace")
        if s["failure_mode"] in SPAN_MODE:
            return rec(SPAN_MODE[s["failure_mode"]], s, "trace")
    if ev.get("behavior_match") and ev.get("behavior_match").passed is False:
        return rec("incorrect_intent", None, "evaluation-heuristic", notes=[ev.get("behavior_match").detail])
    cmp = ev.compare
    if cmp is not None and not cmp.match:
        if cmp.reason == "unit_mismatch":
            return rec("unit_or_currency_error", None, "evaluation-heuristic", notes=[cmp.detail])
        cited = next((q for q in run.queries if q.ok and q.rows), None)
        if cited and ref_sql_tables is not None:
            used = {t for _, t in GUARD.table_refs(cited.sql_run or "")} if cited.sql_run else set()
            if used and used != ref_sql_tables:
                if "fx_rates" in ref_sql_tables and "fx_rates" not in used and used >= ref_sql_tables - {"fx_rates"}:
                    return rec("incorrect_business_context", None, "evaluation-heuristic", notes=["currency conversion (fx_rates) missing"])
                return rec("incorrect_data_source", None, "evaluation-heuristic", notes=[f"used {sorted(used)}, reference {sorted(ref_sql_tables)}"])
        return rec("incorrect_join_or_aggregation", None, "evaluation-heuristic", notes=[f"{cmp.reason}: {cmp.detail[:100]}"])
    if ev.critical_failures or (ev.get("claims_supported") and ev.get("claims_supported").passed is False):
        return rec("unsupported_business_conclusion", None, "evaluation-heuristic")
    return rec("incorrect_intent", None, "evaluation-heuristic", notes=["failed checks: " + impact])
