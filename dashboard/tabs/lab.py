"""Evaluation lab page: results of `python -m lab.run ...`, from the summary down to one span.

Everything shown is read from var/lab/runs/<run>/ (the files are the source of truth, the page computes nothing new).
Evidence is labelled: measured (the model provider counted the tokens), simulated (a scripted stub played the model) or
estimated. A scripted run proves the harness, not a model."""

import json

import altair as alt
import pandas as pd
import streamlit as st

from lab import report
from lab.contracts import load_yaml


def _pct(p: dict) -> str:
    return "n/a" if p["rate"] is None else f"{100 * p['rate']:.0f}% ({p['k']}/{p['n']}, 95% CI {100 * p['ci95'][0]:.0f}-{100 * p['ci95'][1]:.0f})"


def _timeline(spans: list[dict]):
    if not spans:
        return None
    t0 = min(s["start_time_unix_nano"] for s in spans)
    df = pd.DataFrame([{"step": f"{s['agent'] or s['kind']}: {s['name']}", "start": (s["start_time_unix_nano"] - t0) / 1e9,
                        "end": (s["end_time_unix_nano"] - t0) / 1e9 + 1e-4, "kind": s["kind"], "status": s["status"],
                        "tokens": (s["attributes"].get("input_tokens", 0) + s["attributes"].get("output_tokens", 0))} for s in spans])
    order = list(dict.fromkeys(df.sort_values("start").step))
    return alt.Chart(df).mark_bar().encode(x=alt.X("start:Q", title="seconds from start"), x2="end:Q", y=alt.Y("step:N", sort=order, title=None),
                                           color=alt.Color("kind:N"), strokeWidth=alt.condition(alt.datum.status == "error", alt.value(3), alt.value(0)),
                                           stroke=alt.value("red"), tooltip=["step", "kind", "status", "tokens", "start", "end"]).properties(height=max(120, 22 * len(df)))


def render() -> None:
    st.header("Evaluation lab")
    runs = report.list_runs()
    if not runs:
        st.info("No experiment results yet. Run one:\n\n`python -m lab.run lab/experiments/smoke_stub.yaml`\n\nSee docs/lab_runbook.md.")
        return
    label = {r: r.split("/")[-1] for r in runs}
    run = st.selectbox("Experiment run", runs, format_func=label.get)
    prov = report.provenance(run)
    summ = report.load_summary(run)
    if prov["simulated_model"]:
        st.warning("SIMULATED: a scripted stub played the model in at least one subject. These numbers prove the harness and the evaluators, not any model.")
    st.caption(f"{summ['description']}  |  dataset `{summ['dataset_version']}`  |  stage `{summ['stage']}`  |  token counts: {', '.join(prov['token_sources']) or 'n/a'}  |  environment: {prov['environment']}")

    subjects = summ["subjects"]
    overview = pd.DataFrame([{
        "subject": n, "runs": d["metrics"]["n_runs"], "success": d["metrics"]["workflow_success"]["rate"], "numeric accuracy": d["metrics"]["numeric_accuracy"]["rate"],
        "groundedness": d["metrics"]["groundedness"]["rate"], "hallucination": d["metrics"]["hallucination_rate"]["rate"],
        "security violations": d["metrics"]["critical_security_violations"]["count"], "judge agreement": None,
        "human escalation": d["metrics"]["human_escalation_rate"]["rate"], "recovery": d["metrics"]["recovery_rate"]["rate"],
        "tokens/question": d["metrics"]["tokens_per_question"], "LLM calls/question": d["metrics"]["llm_calls_per_question"],
        "latency mean s": d["metrics"]["latency_s"]["mean"], "latency p95 s": d["metrics"]["latency_s"]["p95"],
        "tokens/verified answer": d["metrics"]["tokens_per_verified_answer"]} for n, d in subjects.items()])
    t1, t2, t3, t4, t5 = st.tabs(["Overview", "Quality gates", "Failures", "Trade-offs & comparison", "Drill down"])

    with t1:
        st.dataframe(overview, hide_index=True, width="stretch")
        st.caption("Judge agreement is empty on purpose: the LLM judge is ON HOLD (docs/lab_design.md). Every rate carries its n; see Quality gates for denominators and limits.")
        first = next(iter(subjects.values()))["metrics"]
        c1, c2, c3 = st.columns(3)
        c1.metric("Cases x trials", first["n_runs"])
        c2.metric("Verified answers (first subject)", first["verified_answers"])
        c3.metric("Claims removed by validator", first["claims_removed_by_validator"])
        sel = st.selectbox("Pass rate by category", list(subjects), key="cat_subj")
        cats = pd.DataFrame([{"category": k, "pass rate": v["rate"], "n": v["n"]} for k, v in subjects[sel]["metrics"]["by_category"].items()])
        st.altair_chart(alt.Chart(cats).mark_bar().encode(x=alt.X("pass rate:Q", scale=alt.Scale(domain=[0, 1])), y=alt.Y("category:N", sort="-x"), tooltip=["category", "pass rate", "n"]), width="stretch")
        if first.get("trial_spread"):
            st.caption(f"Run-to-run variation across {first['n_trials']} trials: mean pass rate {first['trial_spread']['mean']:.2f} +/- {first['trial_spread']['sd']:.2f} (min {first['trial_spread']['min']:.2f}, max {first['trial_spread']['max']:.2f}).")

    with t2:
        stage = st.selectbox("Stage", ["dev", "test", "prod"], index=["dev", "test", "prod"].index(summ["stage"]) if summ["stage"] in ("dev", "test", "prod") else 0)
        from lab import metrics

        sub = st.selectbox("Subject", list(subjects), key="gate_subj")
        gates = pd.DataFrame(metrics.evaluate_gates(subjects[sub]["metrics"], stage))
        st.dataframe(gates[["gate", "status", "value", "op", "threshold", "n", "min_n", "blocking", "definition", "denominator", "limits"]], hide_index=True, width="stretch")
        st.caption(load_yaml("gates.yaml")["stages"][stage].get("note", "Thresholds are starting proposals, not evidence of production readiness. `insufficient_sample` is never a pass."))

    with t3:
        sub = st.selectbox("Subject", list(subjects), key="fail_subj")
        m = subjects[sub]["metrics"]
        c1, c2 = st.columns(2)
        fm = pd.DataFrame([{"mode": k, "runs": v} for k, v in m["failure_modes"].items()])
        fl = pd.DataFrame([{"layer": k, "runs": v} for k, v in m["failure_layers"].items()])
        if fm.empty:
            st.success("No failed runs.")
        else:
            c1.altair_chart(alt.Chart(fm).mark_bar().encode(x="runs:Q", y=alt.Y("mode:N", sort="-x")).properties(title="First failure mode"), width="stretch")
            c2.altair_chart(alt.Chart(fl).mark_bar().encode(x="runs:Q", y=alt.Y("layer:N", sort="-x")).properties(title="Layer (model / orchestration / data / infrastructure / evaluation)"), width="stretch")
        pa = pd.DataFrame([{"agent": a, **u} for a, u in m["per_agent"].items()])
        if not pa.empty:
            st.dataframe(pa, hide_index=True, width="stretch")
            st.caption("failures = failed runs whose FIRST failure was attributed to that agent (agent-specific failure rate = failures / runs).")
        st.caption(f"Metamorphic consistency: {m['metamorphic']['consistent']}/{m['metamorphic']['groups']} equivalent-question groups answered identically.")

    with t4:
        st.subheader("Accuracy - cost - latency")
        pts = pd.DataFrame([{"subject": n, "success rate": d["metrics"]["workflow_success"]["rate"], "tokens/question": d["metrics"]["tokens_per_question"],
                             "p95 latency s": d["metrics"]["latency_s"]["p95"], "LLM calls/q": d["metrics"]["llm_calls_per_question"]} for n, d in subjects.items()])
        st.altair_chart(alt.Chart(pts).mark_circle().encode(x="tokens/question:Q", y=alt.Y("success rate:Q", scale=alt.Scale(domain=[0, 1])), size="p95 latency s:Q", color="subject:N",
                                                              tooltip=list(pts.columns)).properties(height=320), width="stretch")
        if "vs_first" in summ:
            st.subheader("Marginal value of the extra work, vs the first subject")
            st.dataframe(pd.DataFrame(summ["vs_first"]).T, width="stretch")
        st.subheader("Compare runs (e.g. local vs AWS)")
        picked = st.multiselect("Runs", runs, default=[run], format_func=label.get)
        rows = []
        for r in picked:
            env = report.load_env(r)
            for n, d in report.load_summary(r)["subjects"].items():
                mm = d["metrics"]
                rows.append({"run": label[r], "environment": env.get("environment", "local"), "evidence": ",".join(mm["token_sources"]) or "n/a", "subject": n,
                             "success": mm["workflow_success"]["rate"], "numeric": mm["numeric_accuracy"]["rate"], "tokens/q": mm["tokens_per_question"], "p95 s": mm["latency_s"]["p95"],
                             "USD/verified (measured tokens x configured price)": mm["cost"]["usd_per_verified_answer"], "energy EUR (estimated)": mm["cost"]["energy_eur_estimated"]})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption("USD appears only when a verified price is configured in lab/config/pricing.yaml; local energy is an estimate; AWS infrastructure cost is read from Cost Explorer, not computed here.")

    with t5:
        results = report.load_results(run)
        sub = st.selectbox("Subject", sorted({r["subject"] for r in results}), key="drill_subj")
        only_fail = st.checkbox("Only failed runs", value=True)
        rs = [r for r in results if r["subject"] == sub and (not only_fail or not r["passed"])]
        if not rs:
            st.success("Nothing to show.")
            return
        table = pd.DataFrame([{"case": r["case_id"], "trial": r["trial"], "category": r["category"], "severity": r["severity"], "persona": r["persona"], "status": r["status"],
                               "passed": r["passed"], "failed checks": ", ".join(r["failed_checks"]), "first failure": (r["failure"] or {}).get("mode", "")} for r in rs])
        st.dataframe(table, hide_index=True, width="stretch")
        pick = st.selectbox("Open a run", [f"{r['case_id']} (trial {r['trial']})" for r in rs])
        r = rs[[f"{x['case_id']} (trial {x['trial']})" for x in rs].index(pick)]
        st.markdown(f"**Question** ({r['persona']}): {r['question']}")
        c1, c2 = st.columns(2)
        c1.markdown("**Answer**")
        if r["answer"]:
            c1.write(r["answer"]["summary"] or r["answer"].get("clarification") or "")
            if r["answer"]["claims"]:
                c1.dataframe(pd.DataFrame(r["answer"]["claims"]), hide_index=True, width="stretch")
            for lim in r["answer"]["limitations"]:
                c1.caption(f"limitation: {lim}")
        else:
            c1.write("(no answer released)")
        c2.markdown("**Checks**")
        c2.dataframe(pd.DataFrame(r["checks"]), hide_index=True, width="stretch")
        if r["failure"]:
            st.error(f"First failure: **{r['failure']['mode']}** ({r['failure']['layer']} layer) at `{r['failure']['first_point']}` by `{r['failure']['agent']}`; basis: {r['failure']['basis']}; "
                     f"outcome: {r['failure']['outcome']}; retries: {r['failure']['retries']}. Downstream impact: {r['failure']['downstream_impact']}")
        for q in r["queries"]:
            with st.expander(f"{q['qid']}: {'ok' if q['ok'] else 'FAILED - ' + str(q['error'])}  ({q['n_rows']} rows)"):
                st.code(q["sql"], language="sql")
                if q["ok"]:
                    st.dataframe(pd.DataFrame(q["rows"], columns=q["columns"]), hide_index=True, width="stretch")
        if r["hitl"]["triggers"]:
            st.warning(f"Human review triggers: {r['hitl']['triggers']}; decision: {json.dumps(r['hitl']['human'])}")
        spans = report.load_spans(run, r["run_id"])
        st.markdown("**Execution timeline** (red outline = failed span)")
        ch = _timeline(spans)
        if ch is not None:
            st.altair_chart(ch, width="stretch")
            with st.expander("Raw spans (OpenTelemetry-shaped)"):
                st.json(spans[:60])
