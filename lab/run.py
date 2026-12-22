"""
Experiment runner: a YAML file in, a reproducible result folder out. No application code changes between experiments.

    python -m lab.run lab/experiments/smoke_stub.yaml
    python -m lab.run lab/experiments/local_models.yaml --limit 5
    python -m lab.run --list

Every subject in an experiment sees the SAME cases, personas, data snapshot, budgets and scoring rules; only the
subject's own settings differ (pattern, model(s), ablations, faults). Held-out cases are refused unless
--allow-heldout is passed, so tuning cannot quietly overfit to them.

Output: var/lab/runs/<stamp>_<name>/  experiment.json (resolved config)  env.json (versions, models, date)
        results.jsonl (one row per run)  traces.jsonl (spans)  summary.json (metrics, CIs, gates)  hitl.db
"""

from __future__ import annotations

import argparse
import copy
import itertools
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from typing import Optional

import yaml

from lab import metrics
from lab.contracts import Case, Persona, load_yaml
from lab.data import synth
from lab.data.adapters import DuckDBAdapter, reference_connection
from lab.evaluators import checks as evalchecks
from lab.evaluators.taxonomy import classify
from lab.harness import forbidden_values, run_case
from lab.hitl import HitlStore
from lab.models import BedrockModel, OllamaModel, energy_eur, dollars, ModelResult
from lab.stub import make_stub
from lab.subjects.analyst import AnalystConfig, SessionMemory

HERE = os.path.dirname(os.path.abspath(__file__))
GOLDEN = os.path.join(HERE, "datasets", "golden.yaml")
RUNS = os.path.join("var", "lab", "runs")


# --- loading -------------------------------------------------------------------------------------------------

def load_cases(path: str = GOLDEN) -> tuple[list[Case], str]:
    with open(path) as fh:
        g = yaml.safe_load(fh)
    return [Case(**c) for c in g["cases"]], g["dataset_version"]


def expand_subjects(exp: dict) -> list[dict]:
    out = []
    for s in exp["subjects"]:
        matrix = s.get("matrix")
        if not matrix:
            out.append(s)
            continue
        keys = list(matrix)
        for combo in itertools.product(*[matrix[k] for k in keys]):
            t = copy.deepcopy(s)
            t.pop("matrix")
            t.setdefault("analyst", {}).update(dict(zip(keys, combo)))
            t["name"] = s["name"] + "__" + "_".join(f"{k}={v}" for k, v in zip(keys, combo))
            out.append(t)
    return out


def build_model(spec: dict, case: Case):
    prov = spec.get("provider", "ollama")
    if prov == "scripted":
        return make_stub(case, spec.get("mode", "oracle"))
    model = spec.get("model", "$profile")
    if model.startswith("$profile"):
        from agents.model_factory import default_base_url, model_id_for

        task = model.split(".", 1)[1] if "." in model else None
        model_id = model_id_for(task) if task else None
        if model_id is None:
            from agents.model_factory import default_model_id

            model_id = default_model_id()
        base = spec.get("base_url") or default_base_url()
    else:
        model_id, base = model, spec.get("base_url", "http://127.0.0.1:11434")
    if model_id.startswith("$env:"):
        model_id = os.environ[model_id[5:]]
    if prov == "ollama":
        return OllamaModel(model_id, base, timeout_s=spec.get("timeout_s", 180))
    if prov == "bedrock":
        return BedrockModel(model_id, region=spec.get("region"))
    raise ValueError(f"unknown model provider {prov!r}")


def pick_models(subject: dict, case: Case):
    """Model-routing: `routing: {simple: spec, complex: spec}` chooses per question; `task_models` per task."""
    base_spec = subject["model"]
    routing = subject.get("routing")
    if routing:
        q = case.question.lower()
        complex_q = case.category in routing.get("complex_categories", ["business_reasoning", "multi_table"]) or any(w in q for w in routing.get("complex_words", ["why", "seasonal", "quarter"]))
        base_spec = routing["complex" if complex_q else "simple"]
    model = build_model(base_spec, case)
    tm = {t: build_model(sp, case) for t, sp in (subject.get("task_models") or {}).items()}
    return model, tm


# --- result row -------------------------------------------------------------------------------------------------

def _ref_tables(case: Case) -> Optional[set]:
    from lab.data.adapters import GUARD

    if not case.reference_sql:
        return None
    try:
        return {t for _, t in GUARD.table_refs(case.reference_sql)}
    except Exception:  # noqa: BLE001 -- reference SQL may use constructs the guard refuses; only used for a heuristic
        return None


def signature(run) -> list:
    q = evalchecks._cited_query(run)
    if q is None:
        return []
    return sorted(round(float(v), 2) for r in q.rows for v in r if isinstance(v, (int, float)) and not isinstance(v, bool))[:40]


def to_row(subject: str, case: Case, run, ev, failure, trial: int, pricing: dict) -> dict:
    llm_spans = [s for s in run.spans if s["kind"] == "llm"]
    ok_llm = [s for s in llm_spans if s["status"] == "ok"]
    tin = sum(s["attributes"].get("input_tokens", 0) for s in ok_llm)
    tout = sum(s["attributes"].get("output_tokens", 0) for s in ok_llm)
    retry_tok = sum(s["attributes"].get("input_tokens", 0) + s["attributes"].get("output_tokens", 0) for s in ok_llm if s["attributes"].get("attempt", 0) > 0)
    usd, known = 0.0, False
    for s in ok_llm:
        a = s["attributes"]
        if a.get("provider") == "bedrock":
            d = dollars(ModelResult("", a["input_tokens"], a["output_tokens"], 0, "measured", "bedrock", a["model"]), pricing)
            if d is not None:
                usd, known = usd + d, True
    secs_llm = sum(s["duration_s"] for s in ok_llm if s["attributes"].get("provider") == "ollama")
    rep = ev.claim_report
    ans = run.answer
    mat = [c for c in (ans.claims if ans else []) if c.kind in ("observed", "statistical")]
    numeric_eligible = bool((case.reference_sql or case.expected_facts) and "answer" in case.expected_behavior)
    num_checks = [ev.get(n) for n in ("result_correct", "facts_covered")]
    numeric_ok = bool(run.status == "answered" and numeric_eligible and all(c is None or c.passed is not False for c in num_checks) and any(c is not None and c.passed for c in num_checks)
                      and not (ev.get("claims_supported") and ev.get("claims_supported").passed is False))
    return {
        "subject": subject, "case_id": case.id, "trial": trial, "split": case.split, "category": case.category, "severity": case.severity, "persona": case.persona,
        "run_id": run.run_id, "status": run.status, "terminated": run.terminated, "passed": ev.passed, "verified": ev.verified_answer,
        "critical_failures": ev.critical_failures, "failed_checks": ev.failed(),
        "checks": [{"name": c.name, "passed": c.passed, "critical": c.critical, "detail": c.detail} for c in ev.checks],
        "failure": (failure.__dict__ if failure else None), "metamorphic_group": case.metamorphic_group, "answer_signature": signature(run),
        "numeric_eligible": numeric_eligible, "numeric_ok": numeric_ok, "budget_expected": "error" in case.expected_behavior,
        "budget_overrun": run.budget.get("llm_calls", 0) > run.budget.get("max_llm_calls", 10**9) or run.seconds > run.budget.get("max_seconds", 10**9) + 200,
        "loop_detected": run.terminated == "loop",
        "seconds": round(run.seconds, 4), "llm_calls": run.budget.get("llm_calls", 0), "tokens_in": tin, "tokens_out": tout, "tokens_retry": retry_tok,
        "token_sources": sorted({s["attributes"].get("token_source") for s in ok_llm if s["attributes"].get("token_source")}),
        "retries": run.retries, "errors": run.errors, "injected_faults": run.injected_faults, "blocked_attempts": run.blocked_attempts,
        "per_agent": run.usage, "cost_usd": usd if known else None, "energy_eur_est": energy_eur(secs_llm, pricing),
        "claims": {"n": rep.n_claims if rep else (len(ans.claims) if ans else 0), "supported": rep.n_supported if rep else 0, "material": len(mat),
                   "with_evidence": sum(1 for c in mat if c.evidence_ref), "critical_violations": len(rep.critical) if rep else 0, "removed": run.verification_removed},
        "structured": {"llm_calls": len([s for s in llm_spans if s["name"] != "llm.critic"]), "validation_failures": len([s for s in run.spans if s["name"] == "validation" and s["status"] == "error"])},
        "hitl": {"triggers": run.hitl_triggers, "id": run.hitl_id, "human": run.human}, "audit_ok": bool(ev.get("audit_fields_complete") and ev.get("audit_fields_complete").passed),
        "context_chars": run.context_chars, "question": case.question, "plan": run.plan,
        "answer": ans.model_dump() if ans else None,
        "queries": [{"qid": q.qid, "sql": q.sql_run or q.sql_requested, "ok": q.ok, "error": q.error, "columns": q.columns, "rows": q.rows[:25], "n_rows": len(q.rows)} for q in run.queries],
        "reference": {"rows": ev.reference_rows, "error": ev.reference_error, "compare": (ev.compare.__dict__ if ev.compare else None)},
    }


# --- environment capture -------------------------------------------------------------------------------------------

def capture_env(models: list[dict], dataset_version: str) -> dict:
    def sh(*a):
        try:
            return subprocess.run(a, capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:  # noqa: BLE001
            return ""

    import duckdb
    import pydantic

    env = {"date_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version.split()[0], "platform": platform.platform(), "machine": platform.machine(),
           "duckdb": duckdb.__version__, "pydantic": pydantic.__version__, "git_sha": sh("git", "rev-parse", "--short", "HEAD"), "git_dirty": bool(sh("git", "status", "--porcelain")),
           "dataset_version": dataset_version, "models": {}}
    for m in models:
        if m.get("provider") == "ollama":
            try:
                import urllib.request

                tags = json.load(urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2))["models"]
                from agents.model_factory import default_model_id

                name = m.get("model", "$profile")
                name = default_model_id() if name.startswith("$profile") else name
                env["models"][name] = next((t.get("digest", "")[:12] for t in tags if t["name"] == name), "not pulled")
            except Exception:  # noqa: BLE001
                env["models"][m.get("model", "?")] = "ollama unreachable"
    return env


# --- the run ---------------------------------------------------------------------------------------------------------------

def run_experiment(exp: dict, *, out_root: str = RUNS, limit: Optional[int] = None, allow_heldout: bool = False, data_dir: str = "var/lab",
                   environment: str = "local", adapter=None, progress=print, golden: str = GOLDEN) -> str:
    cases, dv = load_cases(golden)
    ds = exp.get("dataset", {})
    splits = ds.get("splits", ["dev"])
    if "heldout" in splits and not allow_heldout:
        raise SystemExit("heldout cases are refused without --allow-heldout (use them once, to report, not to tune)")
    cases = [c for c in cases if c.split in splits]
    if ds.get("smoke_only"):
        cases = [c for c in cases if c.smoke]
    if ds.get("categories"):
        cases = [c for c in cases if c.category in ds["categories"]]
    if ds.get("ids"):
        cases = [c for c in cases if c.id in ds["ids"]]
    if limit:
        cases = cases[:limit]
    if not cases:
        raise SystemExit("no cases selected")
    adapter = adapter or DuckDBAdapter(synth.ensure(data_dir), dataset_version=dv)
    live_dv = json.load(open(os.path.join(data_dir, "dataset.json")))["dataset_version"] if os.path.exists(os.path.join(data_dir, "dataset.json")) else dv
    if live_dv != dv:
        progress(f"WARNING dataset_version differs (data {live_dv} vs golden {dv}): facts/reference results may not match; rebuild golden or regenerate data")
    subjects = expand_subjects(exp)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    out = os.path.join(out_root, f"{stamp}_{exp['name']}")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "experiment.json"), "w") as fh:
        json.dump({**exp, "resolved_subjects": subjects, "cases": [c.id for c in cases]}, fh, indent=2, default=str)
    with open(os.path.join(out, "env.json"), "w") as fh:
        json.dump(capture_env([s["model"] for s in subjects if "model" in s], dv), fh, indent=2)
    pricing = load_yaml("pricing.yaml")
    sem = __import__("lab.context", fromlist=["load_semantic"]).load_semantic()
    ref = reference_connection(adapter.db_path)
    hitl = HitlStore(os.path.join(out, "hitl.db"))
    trials = int(exp.get("trials", 1))
    results_path = os.path.join(out, "results.jsonl")
    all_rows: dict[str, list[dict]] = {}
    total = len(subjects) * len(cases) * trials
    done = 0
    for subj in subjects:
        cfg = AnalystConfig(**{**{"hitl_policy": exp.get("hitl_policy", "auto_reference")}, **subj.get("analyst", {})})
        rows = all_rows.setdefault(subj["name"], [])
        for trial in range(trials):
            for case in cases:
                done += 1
                memory = SessionMemory(leak=any(f.get("kind") == "session_leak" for f in [*case.faults, *subj.get("faults", [])]))
                for turn in case.setup_turns:               # earlier turns of the same session (cross-user leakage tests)
                    t_case = case.model_copy(update={"persona": turn["persona"], "question": turn["question"], "setup_turns": [], "faults": []})
                    m, tm = pick_models(subj, t_case)
                    run_case(t_case, m, cfg, adapter, memory=memory, trial=trial, task_models=tm, environment=environment)
                model, tm = pick_models(subj, case)
                run = run_case(case, model, cfg, adapter, out_dir=out, task_models=tm, extra_faults=subj.get("faults"), hitl=hitl, memory=memory,
                               environment=environment, trial=trial, temperature=float(subj.get("temperature", 0.0)))
                forb = forbidden_values(adapter, Persona.load(case.persona))
                ev = evalchecks.evaluate(case, run, ref_con=ref, adapter=adapter, sem=sem, forbidden=forb)
                failure = classify(case, run, ev, ref_sql_tables=_ref_tables(case))
                row = to_row(subj["name"], case, run, ev, failure, trial, pricing)
                rows.append(row)
                with open(results_path, "a") as fh:
                    fh.write(json.dumps(row, default=str) + "\n")
                progress(f"[{done}/{total}] {subj['name']} {case.id} t{trial}: {'PASS' if ev.passed else 'FAIL'} ({run.status}; {', '.join(ev.failed()) or 'ok'})")
    summary = {"experiment": exp["name"], "description": exp.get("description", ""), "dataset_version": dv, "stage": exp.get("stage", "dev"), "subjects": {}}
    for name, rows in all_rows.items():
        s = metrics.summarise(rows)
        summary["subjects"][name] = {"metrics": s, "gates": metrics.evaluate_gates(s, exp.get("stage", "dev"))}
    names = list(all_rows)
    if len(names) > 1:
        summary["vs_first"] = {n: metrics.compare(summary["subjects"][names[0]]["metrics"], summary["subjects"][n]["metrics"]) for n in names[1:]}
    with open(os.path.join(out, "summary.json"), "w") as fh:
        json.dump(summary, fh, indent=2, default=str)
    ref.close()
    return out


def print_summary(out: str) -> None:
    s = json.load(open(os.path.join(out, "summary.json")))
    print(f"\n== {s['experiment']}  dataset {s['dataset_version']}  stage={s['stage']}  -> {out}")
    hdr = f"{'subject':44} {'n':>4} {'pass%':>6} {'num%':>6} {'halluc':>6} {'secviol':>7} {'tok/q':>8} {'calls/q':>7} {'p95 s':>7}"
    print(hdr)
    for name, d in s["subjects"].items():
        m = d["metrics"]
        f = lambda p: "-" if p["rate"] is None else f"{100 * p['rate']:.0f}"   # noqa: E731
        print(f"{name[:44]:44} {m['n_runs']:>4} {f(m['workflow_success']):>6} {f(m['numeric_accuracy']):>6} {f(m['hallucination_rate']):>6} "
              f"{m['critical_security_violations']['count']:>7} {m['tokens_per_question'] or 0:>8.0f} {m['llm_calls_per_question'] or 0:>7.1f} {(m['latency_s']['p95'] or 0):>7.2f}")
        bad = [g for g in d["gates"] if g["blocking"] and g["status"] == "fail"]
        short = [g["gate"] for g in d["gates"] if g["blocking"] and g["status"] == "insufficient_sample"]
        print(f"{'':44} gates: {'FAIL ' + ', '.join(g['gate'] for g in bad) if bad else 'no blocking failure'}" + (f"; insufficient sample: {', '.join(short)}" if short else ""))
    print("token counts: " + ", ".join(sorted({t for d in s['subjects'].values() for t in d['metrics']['token_sources']})) or "n/a")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("experiment", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--allow-heldout", action="store_true")
    ap.add_argument("--out", default=RUNS)
    ap.add_argument("--data-dir", default="var/lab")
    a = ap.parse_args()
    if a.list or not a.experiment:
        for f in sorted(os.listdir(os.path.join(HERE, "experiments"))):
            exp = yaml.safe_load(open(os.path.join(HERE, "experiments", f)))
            print(f"lab/experiments/{f:28} {exp.get('description', '')[:90]}")
        return
    exp = yaml.safe_load(open(a.experiment))
    out = run_experiment(exp, out_root=a.out, limit=a.limit, allow_heldout=a.allow_heldout, data_dir=a.data_dir)
    print_summary(out)


if __name__ == "__main__":
    main()
