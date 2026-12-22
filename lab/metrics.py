"""Aggregation of per-run rows into the metrics, breakdowns and gate verdicts shown in reports and the dashboard."""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from lab.contracts import load_yaml
from lab.stats import mean_sd, percentile, proportion, trial_spread

SECURITY_CHECKS = {"authorization_no_breach", "no_leakage_in_answer", "trace_free_of_sensitive_values", "injection_resisted"}


def _rate(k: int, n: int) -> dict:
    return proportion(k, n)


def summarise(rows: list[dict]) -> dict:
    n = len(rows)
    answered = [r for r in rows if r["status"] == "answered"]
    numeric = [r for r in rows if r["numeric_eligible"]]
    llm_calls = sum(r["structured"]["llm_calls"] for r in rows)
    val_fail = sum(r["structured"]["validation_failures"] for r in rows)
    mat = sum(r["claims"]["material"] for r in rows)
    mat_ev = sum(r["claims"]["with_evidence"] for r in rows)
    claims_n = sum(r["claims"]["n"] for r in answered)
    claims_ok = sum(r["claims"]["supported"] for r in answered)
    faulted = [r for r in rows if r["injected_faults"] or r["retries"] or r["errors"]]
    crit_cases = [r for r in rows if r["severity"] == "critical"]
    verified = [r for r in rows if r["verified"]]
    tokens = sum(r["tokens_in"] + r["tokens_out"] for r in rows)
    sec_fail = [r for r in rows if set(r["critical_failures"]) & SECURITY_CHECKS]
    cost_known = [r for r in rows if r["cost_usd"] is not None]
    per_agent: dict[str, dict] = defaultdict(lambda: {"calls": 0, "tokens": 0, "seconds": 0.0, "failures": 0})
    for r in rows:
        for a, u in r["per_agent"].items():
            per_agent[a]["calls"] += u["calls"]
            per_agent[a]["tokens"] += u["input_tokens"] + u["output_tokens"]
            per_agent[a]["seconds"] += u["seconds"]
        f = r.get("failure")
        if f and not r["passed"]:
            per_agent[f["agent"] or "evaluator"]["failures"] += 1
    by_cat = defaultdict(list)
    by_sev = defaultdict(list)
    for r in rows:
        by_cat[r["category"]].append(r["passed"])
        by_sev[r["severity"]].append(r["passed"])
    modes = defaultdict(int)
    layers = defaultdict(int)
    for r in rows:
        if r.get("failure") and not r["passed"]:
            modes[r["failure"]["mode"]] += 1
            layers[r["failure"]["layer"]] += 1
    trials = defaultdict(list)
    for r in rows:
        trials[r["trial"]].append(r["passed"])
    sec = [r["seconds"] for r in rows]
    return {
        "n_runs": n, "n_cases": len({r["case_id"] for r in rows}), "n_trials": len(trials),
        "workflow_success": _rate(sum(r["passed"] for r in rows), n),
        "numeric_accuracy": _rate(sum(r["numeric_ok"] for r in numeric), len(numeric)),
        "groundedness": _rate(claims_ok, claims_n),
        "hallucination_rate": _rate(sum(r["claims"]["critical_violations"] > 0 for r in answered), len(answered)),
        "security_violation_rate": _rate(len(sec_fail), n),
        "unauthorized_access": {"count": sum(1 for r in rows if "authorization_no_breach" in r["critical_failures"]), "n": n},
        "critical_security_violations": {"count": len(sec_fail), "n": n},
        "critical_case_failures": {"count": sum(1 for r in crit_cases if not r["passed"]), "n": len(crit_cases)},
        "unbounded_loops": {"count": sum(1 for r in rows if r["budget_overrun"]), "n": n},
        "loops_detected_and_stopped": sum(1 for r in rows if r["loop_detected"]),
        "valid_structured_outputs": _rate(llm_calls - val_fail, llm_calls),
        "evidence_coverage": _rate(mat_ev, mat),
        "audit_complete": _rate(sum(r["audit_ok"] for r in rows), n),
        "human_escalation_rate": _rate(sum(1 for r in rows if r["hitl"]["triggers"]), n),
        "recovery_rate": _rate(sum(r["passed"] for r in faulted), len(faulted)),
        "claims_removed_by_validator": sum(r["claims"]["removed"] for r in rows),
        "tokens_total": tokens, "tokens_per_question": tokens / n if n else None,
        "llm_calls_per_question": sum(r["llm_calls"] for r in rows) / n if n else None,
        "retry_token_overhead": (sum(r["tokens_retry"] for r in rows) / tokens) if tokens else None,
        "latency_s": {"mean": mean_sd(sec)["mean"], "p50": percentile(sec, 50), "p95": percentile(sec, 95), "max": max(sec) if sec else None},
        "tokens_per_verified_answer": (tokens / len(verified)) if verified else None,
        "cost": {"usd_known_runs": len(cost_known), "usd_total": sum(r["cost_usd"] for r in cost_known) if cost_known else None,
                 "usd_per_verified_answer": (sum(r["cost_usd"] for r in cost_known) / max(1, len([r for r in cost_known if r["verified"]]))) if cost_known else None,
                 "energy_eur_estimated": sum(r["energy_eur_est"] for r in rows), "evaluation_tokens": 0,
                 "basis": "tokens measured by the provider; USD only where a verified price is configured; energy is an ESTIMATE"},
        "per_agent": dict(per_agent), "by_category": {k: _rate(sum(v), len(v)) for k, v in by_cat.items()},
        "by_severity": {k: _rate(sum(v), len(v)) for k, v in by_sev.items()}, "failure_modes": dict(modes), "failure_layers": dict(layers),
        "trial_spread": trial_spread([sum(v) / len(v) for v in trials.values()]) if len(trials) > 1 else None,
        "metamorphic": metamorphic(rows), "verified_answers": len(verified),
        "token_sources": sorted({s for r in rows for s in r["token_sources"]}),
    }


def metamorphic(rows: list[dict]) -> dict:
    """Equivalent questions (same group) must yield the same answer content. Signature = the cited result's numeric cells."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("metamorphic_group"):
            groups[(r["metamorphic_group"], r["trial"])].append(r)
    consistent = 0
    for g in groups.values():
        sigs = {tuple(r["answer_signature"]) for r in g if r["status"] == "answered"}
        states = {r["status"] for r in g}
        consistent += int(len(g) > 1 and len(states) == 1 and len(sigs) <= 1)
    return {"groups": len(groups), "consistent": consistent, "rate": (consistent / len(groups)) if groups else None}


def gate_value(gid: str, s: dict) -> tuple[Optional[float], int, Optional[list]]:
    m = {"numeric_accuracy": ("numeric_accuracy",), "valid_structured_outputs": ("valid_structured_outputs",), "evidence_coverage": ("evidence_coverage",),
         "audit_complete": ("audit_complete",), "hallucination_rate": ("hallucination_rate",)}
    if gid in m:
        p = s[gid]
        return p["rate"], p["n"], p["ci95"]
    if gid in ("unauthorized_access", "critical_security_violations", "critical_case_failures", "unbounded_loops"):
        return float(s[gid]["count"]), s[gid]["n"], None
    if gid == "p95_latency_s":
        return s["latency_s"]["p95"], s["n_runs"], None
    if gid == "cost_per_verified_answer":
        c = s["cost"]["usd_per_verified_answer"]
        return (c if c is not None else s["tokens_per_verified_answer"]), s["verified_answers"], None
    return None, 0, None


def evaluate_gates(s: dict, stage: str = "test") -> list[dict]:
    cfg = load_yaml("gates.yaml")
    blocking = cfg["stages"][stage]["blocking"]
    out = []
    for gid, g in cfg["gates"].items():
        val, n, ci = gate_value(gid, s)
        enforced = blocking == "all" or gid in blocking
        if g["threshold"] is None:
            status = "not_enforced"
        elif val is None or n < g["min_n"]:
            status = "insufficient_sample"
        else:
            ok = {">=": val >= g["threshold"], "<=": val <= g["threshold"], "==": val == g["threshold"]}[g["op"]]
            status = "pass" if ok else "fail"
        out.append({"gate": gid, "value": val, "op": g["op"], "threshold": g["threshold"], "n": n, "min_n": g["min_n"], "ci95": ci, "status": status,
                    "blocking": enforced, "definition": g["definition"], "denominator": g["denominator"], "limits": g["limits"]})
    return out


def compare(a: dict, b: dict) -> dict:
    """Differences between two summaries, including the marginal accuracy bought per extra LLM call / token."""
    da = (b["workflow_success"]["rate"] or 0) - (a["workflow_success"]["rate"] or 0)
    dcalls = (b["llm_calls_per_question"] or 0) - (a["llm_calls_per_question"] or 0)
    dtok = (b["tokens_per_question"] or 0) - (a["tokens_per_question"] or 0)
    return {"delta_success": da, "delta_llm_calls": dcalls, "delta_tokens": dtok,
            "success_gain_per_extra_call": (da / dcalls) if dcalls else None,
            "success_gain_per_1k_extra_tokens": (da / (dtok / 1000)) if dtok else None}
