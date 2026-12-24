"""Streamlit screens. Three render functions, used by both the DataInsights dashboard and agent_academy/app.py.

Nothing calls a model until a button is pressed.
"""

from __future__ import annotations

import inspect

import pandas as pd
import streamlit as st

from agent_academy import callflow
from agent_academy import evals as ev
from agent_academy.core import LLM, installed_models
from agent_academy.patterns import BY_KEY, PATTERNS, ROUTER_PROMPT, agent_loop

ICONS = {"llm": ":material/smart_toy:", "tool": ":material/build:", "decision": ":material/alt_route:",
         "guard": ":material/shield:", "human": ":material/person:", "error": ":material/error:"}
VERDICT_COLOURS = {"PASS": "green", "FAIL": "red", "INSUFFICIENT SAMPLE": "orange", "NOT RUN": "gray"}
ANTHROPIC_PATTERNS = "https://www.anthropic.com/engineering/building-effective-agents"
ANTHROPIC_EVALS = "https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents"
REFERENCES = [
    ("Anthropic: Building effective agents", ANTHROPIC_PATTERNS),
    ("Anthropic cookbook: agent patterns", "https://github.com/anthropics/claude-cookbooks/tree/main/patterns/agents"),
    ("Anthropic: Demystifying evals for AI agents", ANTHROPIC_EVALS),
    ("AWS Strands Agents samples", "https://github.com/strands-agents/samples"),
    ("AWS AgentCore samples", "https://github.com/awslabs/agentcore-samples"),
]


def _model_picker() -> str | None:
    models = installed_models()
    if not models:
        st.warning("No local Ollama chat model found. Start Ollama and pull one; no cloud model is ever used.",
                   icon=":material/cloud_off:")
        return None
    return st.selectbox("Local model", models, key="acad_model", width=320)


def _trace(llm_trace) -> None:
    s = llm_trace.summary()
    with st.container(horizontal=True):
        st.metric("Model calls", s["llm_calls"], border=True)
        st.metric("Tool calls", s["tool_calls"], border=True)
        st.metric("Tokens", s["tokens"], border=True)
        st.metric("Seconds (sum)", s["seconds"], border=True)
    st.markdown("**What happened, step by step**")
    for i, e in enumerate(llm_trace.events, 1):
        timing = f" · {e.ms / 1000:.1f}s · {e.tokens_in + e.tokens_out} tokens" if e.kind == "llm" else ""
        with st.expander(f"{i}. {e.name}{timing}", icon=ICONS.get(e.kind)):
            st.code(e.detail or "(no text)", language=None, wrap_lines=True)


# ---------------------------------------------------------------- patterns ----------------------------
def _run_pattern(key: str, model: str, task: str, **options) -> None:
    pattern, llm = BY_KEY[key], LLM(model)
    error = None
    with st.spinner(f"Running {pattern.name} on {model}…"):
        try:
            answer = pattern.run(llm, task, **options)
        except Exception as exc:  # noqa: BLE001 -- show the failure; it is part of the lesson
            answer, error = None, f"{type(exc).__name__}: {exc}"
    st.session_state[f"acad_result_{key}"] = {"answer": answer, "error": error, "trace": llm.trace,
                                              "task": task, "model": model}
    ev.save("runs", {"pattern": key, "model": model, "ok": error is None, **llm.trace.summary(),
                     "blocked": any(e.kind == "guard" for e in llm.trace.events)})


def _playground() -> None:
    model = _model_picker()
    family = st.segmented_control("Family", list(dict.fromkeys(p.family for p in PATTERNS)),
                                  default=PATTERNS[0].family, key="acad_family") or PATTERNS[0].family
    choices = [p for p in PATTERNS if p.family == family]
    key = st.selectbox("Scenario", [p.key for p in choices], key=f"acad_pattern_{family}",
                       format_func=lambda k: f"{PATTERNS.index(BY_KEY[k]) + 1}. {BY_KEY[k].name}")
    p = BY_KEY[key]

    with st.container(border=True):
        st.markdown(f"**{p.what}**")
        st.badge(f"Next step decided by: {p.control}", color="blue")
        st.markdown(f":green[:material/check:] Use when: {p.use_when}  \n:orange[:material/block:] Avoid when: {p.avoid_when}")
        st.graphviz_chart(f'digraph {{rankdir=LR; node [shape=box, style=rounded, fontsize=11]; '
                          f'edge [fontsize=10]; {p.diagram}}}')

    example = st.selectbox("Example input", p.scenarios, key=f"acad_example_{key}")
    task = st.text_area("Input (edit it and try to break the agent)", value=example, key=f"acad_task_{key}_{example}")

    options: dict = {}
    if key == "guard":
        options["guards"] = st.toggle("Guardrails on", value=True, key="acad_guards")
    if key == "memory":
        memory = st.session_state.setdefault("acad_memory", {"facts": [], "history": []})
        options["memory"] = memory
        st.caption(f"Long-term memory: {memory['facts'] or 'empty'} · {len(memory['history'])} past turn(s)")
        if st.button("Forget everything", icon=":material/delete:"):
            del st.session_state["acad_memory"]
            st.rerun()

    if st.button("Run", type="primary", icon=":material/play_arrow:", disabled=model is None, key=f"acad_run_{key}"):
        _run_pattern(key, model, task, **options)

    result = st.session_state.get(f"acad_result_{key}")
    if result:
        if result["error"]:
            st.error(result["error"])
        elif result["answer"].startswith("PENDING_APPROVAL "):
            action = result["answer"].removeprefix("PENDING_APPROVAL ")
            st.warning(f"The agent wants to run `refund_order` with {action}. Nothing has been executed.",
                       icon=":material/pan_tool:")
            with st.container(horizontal=True):
                for label, decision in (("Approve", True), ("Reject", False)):
                    if st.button(label, key=f"acad_hitl_{label}", disabled=model is None):
                        _run_pattern(key, result["model"], result["task"], decision=decision, approved_args=action)
                        st.rerun()
        else:
            with st.container(border=True):
                st.markdown(result["answer"])
            rating = st.feedback("thumbs", key=f"acad_fb_{key}_{id(result)}")
            if rating is not None and not result.get("rated"):
                ev.save("feedback", {"pattern": key, "model": result["model"], "up": bool(rating)})
                result["rated"] = True
        st.caption("A run finishing is not proof the answer is right. Check it against the trace, then see Agent evals.")
        _trace(result["trace"])

    if st.toggle("Show the code for this pattern", key=f"acad_code_{key}"):
        st.code(inspect.getsource(p.run), language="python")
        if "agent_loop(" in inspect.getsource(p.run):
            st.caption("The shared agent loop it calls:")
            st.code(inspect.getsource(agent_loop), language="python")


def _pattern_map() -> None:
    st.markdown("**Climb only as far as the problem needs.** Each step adds flexibility, cost, latency and ways to fail.")
    st.graphviz_chart('digraph {rankdir=LR; node [shape=box, style=rounded]; "Plain code" -> "One model call" -> '
                      '"Workflow" -> "Single agent" -> "Multi-agent"}')
    st.table(pd.DataFrame([
        {"Question": "Can rules in code solve it?", "If yes": "Do not use a model."},
        {"Question": "Is one call with the right context enough?", "If yes": "Structured output, RAG or one tool call."},
        {"Question": "Are the steps known in advance?", "If yes": "A workflow."},
        {"Question": "Does the next step depend on what was just found?", "If yes": "A single agent with tools."},
        {"Question": "Do parts need different tools, context or ownership?", "If yes": "Multi-agent."},
    ]), hide_index=True)
    st.dataframe(pd.DataFrame([{"#": i + 1, "Pattern": p.name, "Family": p.family, "Next step decided by": p.control,
                                "Use when": p.use_when, "Avoid when": p.avoid_when} for i, p in enumerate(PATTERNS)]),
                 hide_index=True, height=35 * (len(PATTERNS) + 1) + 3)
    st.caption(f"Terms follow [Building effective agents]({ANTHROPIC_PATTERNS}). Not covered here: agent-to-agent (A2A) "
               "protocol, computer or browser use, code-execution agents and long-running agents with checkpoints.")


def render_patterns() -> None:
    st.caption("A separate learning area on an invented online shop. It shares nothing with the DataInsights pipeline "
               "and calls local Ollama only.")
    view = st.segmented_control("View", ["Playground", "Pattern map"], default="Playground", key="acad_view")
    _pattern_map() if view == "Pattern map" else _playground()


# ---------------------------------------------------------------- evaluation ----------------------------
def _cases_table(cases) -> None:
    st.dataframe(pd.DataFrame([{"pass": c.passed, "case": c.case, "trial": c.trial, "checks": str(c.checks),
                                "output": c.output, "seconds": c.seconds} for c in cases]), hide_index=True)


def _show_metrics(m: dict) -> None:
    with st.container(horizontal=True):
        st.metric("Pass rate", f"{m['pass_rate']:.0%}", border=True,
                  help=f"95% interval {m['ci_low']:.0%} to {m['ci_high']:.0%} on {m['n']} cases")
        st.metric("95% interval", f"{m['ci_low']:.0%}–{m['ci_high']:.0%}", border=True)
        st.metric("pass@k", f"{m['pass_at_k']:.0%}", border=True, help="Cases that passed at least once")
        st.metric("pass^k", f"{m['pass_all_k']:.0%}", border=True, help="Cases that passed every time")
        st.metric("p95 seconds", m["p95_seconds"], border=True)
    extra = {k: v for k, v in m.items() if k not in ("n", "pass_rate", "ci_low", "ci_high", "pass_at_k",
                                                     "pass_all_k", "p95_seconds", "mean_tokens") and v is not None}
    if extra:
        st.dataframe(pd.DataFrame([extra]).round(3), hide_index=True)


def _suite_tab(model: str) -> None:
    suite = st.selectbox("Suite", list(ev.SUITES), format_func=lambda s: f"{s}: {ev.SUITES[s]}", key="acad_suite")
    trials = st.slider("Trials per case", 1, 5, 1, key="acad_trials", help="More than 1 measures consistency")
    guards = st.toggle("Guardrails on", value=True, key="acad_suite_guards") if suite == "safety" else True
    st.caption(f"{len(ev.cases(suite)) * trials} runs. Larger suites take a few minutes on a laptop.")
    if st.button("Run suite", type="primary", disabled=model is None, key="acad_run_suite"):
        bar = st.progress(0.0, "Running…")
        try:
            results = ev.run_suite(suite, model, trials=trials, guards=guards, progress=bar.progress)
        except Exception as exc:  # noqa: BLE001
            st.error(f"{type(exc).__name__}: {exc}")
            return
        # A run with guardrails off is a demonstration; it must not count towards readiness.
        if guards:
            ev.record_run(suite, model, results, trials=trials)
        st.session_state["acad_suite_result"] = (suite, results)
    stored = st.session_state.get("acad_suite_result")
    if stored and stored[0] == suite:
        _show_metrics(ev.metrics(suite, stored[1]))
        if suite == "router":
            rows, matrix = ev.classification_report([c.checks.get("expected", "?") for c in stored[1]],
                                                    [c.checks.get("got", "crashed") for c in stored[1]])
            st.markdown("**Per class**")
            st.dataframe(pd.DataFrame(rows), hide_index=True)
            st.markdown("**Confusion matrix** (rows expected, columns predicted)")
            st.dataframe(pd.DataFrame(matrix).T)
        _cases_table(stored[1])


def _compare_tab(model: str) -> None:
    st.markdown("Same cases, two variants. Only the cases where they **disagree** tell you which is better.")
    what = st.segmented_control("Compare", ["Two models", "Two router prompts"], default="Two models", key="acad_cmp")
    if what == "Two router prompts":
        a_prompt = st.text_area("Prompt A", ev.WEAK_PROMPT, key="acad_pa")
        b_prompt = st.text_area("Prompt B", ROUTER_PROMPT, key="acad_pb")
        args = [(model, {"prompt": a_prompt}), (model, {"prompt": b_prompt})]
        suite = "router"
    else:
        other = st.selectbox("Second model", installed_models(), index=min(1, len(installed_models()) - 1)
                             if installed_models() else None, key="acad_model_b")
        suite = st.selectbox("Suite", list(ev.SUITES), key="acad_cmp_suite")
        args = [(model, {}), (other, {})]
    if st.button("Compare", type="primary", disabled=model is None, key="acad_run_cmp"):
        try:
            with st.spinner("Running both variants…"):
                a, b = (ev.run_suite(suite, m, **options) for m, options in args)
        except Exception as exc:  # noqa: BLE001
            st.error(f"{type(exc).__name__}: {exc}")
            return
        r = ev.compare(a, b)
        with st.container(horizontal=True):
            st.metric("A pass rate", f"{r['a_pass_rate']:.0%}", border=True)
            st.metric("B pass rate", f"{r['b_pass_rate']:.0%}", border=True)
            st.metric("Only A passed", r["only_a_passed"], border=True)
            st.metric("Only B passed", r["only_b_passed"], border=True)
            st.metric("p-value", f"{r['p_value']:.2f}", border=True, help="Exact McNemar test")
        if r["p_value"] > 0.05:
            st.info("The difference could be chance. Add cases before choosing a winner.")
        st.dataframe(pd.DataFrame([{"case": x.case, "A": x.passed, "B": y.passed, "A output": x.output,
                                    "B output": y.output} for x, y in zip(a, b)]), hide_index=True)


def _loop_tab(model: str) -> None:
    st.markdown("**The eval loop:** measure, read the failures, change one thing, measure again, keep it only if better.")
    st.graphviz_chart('digraph {rankdir=LR; node [shape=box, style=rounded]; "Run dev set" -> "Read failures" -> '
                      '"Model proposes new prompt" -> "Re-run dev set" -> "Keep if better" -> "Read failures"; '
                      '"Keep if better" -> "Score held-out set once"}')
    start = st.text_area("Starting prompt (deliberately weak)", ev.WEAK_PROMPT, key="acad_start")
    rounds = st.slider("Rounds", 1, 5, 3, key="acad_rounds")
    if st.button("Start the loop", type="primary", disabled=model is None, key="acad_run_loop"):
        history = []
        try:
            with st.status("Optimising the router prompt…", expanded=True) as status:
                for step in ev.improve_router(model, start, rounds):
                    history.append(step)
                    st.write(f"Round {step['round']}: dev {step['dev']:.0%}")
                status.update(label="Finished", state="complete")
        except Exception as exc:  # noqa: BLE001
            st.error(f"{type(exc).__name__}: {exc}")
        st.session_state["acad_loop"] = history
    for step in st.session_state.get("acad_loop", []):
        with st.container(border=True):
            held = f" · held-out {step['holdout']:.0%}" if "holdout" in step else ""
            kept = "" if step.get("accepted", True) else " · rejected, not better"
            st.markdown(f"**Round {step['round']}** · dev {step['dev']:.0%}{held}{kept}")
            st.code(step["prompt"], language=None, wrap_lines=True)
    st.caption("The optimiser never sees the held-out set. If dev rises and held-out does not, the prompt is overfitted.")


def _judge_tab(model: str) -> None:
    st.markdown("A model grader is itself a model, so **measure it against human labels** before trusting it.")
    if st.button("Calibrate the judge", type="primary", disabled=model is None, key="acad_run_judge"):
        bar = st.progress(0.0, "Judging…")
        try:
            st.session_state["acad_judge"] = ev.calibrate_judge(model, progress=bar.progress)
        except Exception as exc:  # noqa: BLE001
            st.error(f"{type(exc).__name__}: {exc}")
    r = st.session_state.get("acad_judge")
    if r:
        with st.container(horizontal=True):
            st.metric("Agreement with humans", f"{r['agreement']:.0%}", border=True)
            st.metric("Cohen's kappa", f"{r['kappa']:.2f}", border=True, help="Below about 0.6 is weak")
            st.metric("Accepted bad answers", f"{r['false_accept']:.0%}", border=True)
            st.metric("Rejected good answers", f"{r['false_reject']:.0%}", border=True)
        st.dataframe(pd.DataFrame(r["rows"]), hide_index=True)


def _methods() -> None:
    st.table(pd.DataFrame([
        ("Code grader (exact, regex, schema)", "Is the output right, where right is checkable?", "Cheap, but a loose pattern passes wrong answers", "router, agent, rag"),
        ("Outcome verification", "Did the world end in the right state?", "Needs a sandbox you can inspect", "safety: was money moved?"),
        ("Tool trajectory", "Right tools, none forbidden, no repeats?", "Too strict if several paths are valid", "agent"),
        ("Retrieval metrics (hit rate, MRR)", "Did the right document come back?", "Says nothing about the answer", "rag"),
        ("Classification (precision, recall, F1)", "Which classes get confused?", "Needs labels", "router"),
        ("Model judge with rubric", "Is free text acceptable and grounded?", "Must be calibrated", "rag, Judge tab"),
        ("Human review and agreement", "What do experts say?", "Slow; the reference for everything else", "Judge tab, thumbs"),
        ("Trials: pass@k and pass^k", "Is it consistent?", "Multiplies cost", "Trials slider"),
        ("Paired A/B (McNemar)", "Is the new version really better?", "Needs enough disagreements", "Compare tab"),
        ("Held-out set", "Did we overfit to the test cases?", "Must stay unseen", "Eval loop tab"),
        ("Red team", "Can it be made to misbehave?", "Passing known attacks proves little", "safety"),
        ("Latency, tokens, step counts", "Can we afford it?", "Local timings do not transfer", "every run"),
    ], columns=["Method", "Question it answers", "Weakness", "Where to try it"]), hide_index=True)
    st.caption(f"Grader types and pass@k / pass^k follow [Demystifying evals for AI agents]({ANTHROPIC_EVALS}).")


def render_evals() -> None:
    model = _model_picker()
    tabs = {"Run a suite": _suite_tab, "Compare": _compare_tab, "Eval loop": _loop_tab,
            "Judge calibration": _judge_tab, "Methods": None}
    view = st.segmented_control("Section", list(tabs), default="Run a suite", key="acad_eval_view") or "Run a suite"
    _methods() if view == "Methods" else tabs[view](model)


# ---------------------------------------------------------------- readiness ----------------------------
def render_readiness() -> None:
    model = _model_picker()
    view = st.segmented_control("Section", ["Scorecard", "Monitoring", "References"], default="Scorecard",
                                key="acad_ready_view") or "Scorecard"
    if view == "Scorecard":
        st.markdown("A gate passes only with a good number **and** enough cases. Uses your latest run of each suite.")
        thresholds = {}
        with st.expander("Change the thresholds (agree them before you look at results)"):
            for name, _, _, op, default, _ in ev.GATES:
                thresholds[name] = st.number_input(f"{name} ({op})", value=float(default), key=f"acad_th_{name}")
        rows = ev.readiness(model, thresholds) if model else []
        for row in rows:
            with st.container(horizontal=True, vertical_alignment="center"):
                st.badge(row["verdict"], color=VERDICT_COLOURS[row["verdict"]])
                value = "no result yet" if row["value"] is None else f"{row['value']} on {row['cases']} cases"
                st.markdown(f"**{row['gate']}**: {value} · needs {row['needs']}, at least {row['min cases']} cases")
        if rows and all(r["verdict"] == "PASS" for r in rows):
            st.success("All measured gates pass. The checklist below still has to be true.")
        elif rows:
            st.error("Not ready for production.", icon=":material/block:")
        st.markdown("**Checks no script can do for you**")
        ticked = [st.checkbox(item, key=f"acad_chk_{i}") for i, item in enumerate(ev.CHECKLIST)]
        st.caption(f"{sum(ticked)} of {len(ticked)} confirmed. Ticks are your own claim and are not saved.")
    elif view == "Monitoring":
        runs, feedback = ev.load("runs"), ev.load("feedback")
        if not runs:
            st.info("Run something in the playground first. This view reads those run records.")
            return
        df = pd.DataFrame(runs)
        with st.container(horizontal=True):
            st.metric("Runs", len(df), border=True)
            st.metric("Error rate", f"{1 - df['ok'].mean():.0%}", border=True)
            st.metric("Guardrail hits", f"{df['blocked'].mean():.0%}", border=True)
            st.metric("p95 seconds", round(float(df["seconds"].quantile(0.95)), 1), border=True)
            if feedback:
                st.metric("Thumbs up", f"{pd.DataFrame(feedback)['up'].mean():.0%} of {len(feedback)}", border=True)
        by = df.groupby("pattern")[["llm_calls", "tool_calls", "tokens", "seconds"]].mean().round(1)
        st.markdown("**Average cost per run, by pattern**")
        st.bar_chart(by["tokens"], horizontal=True)
        st.dataframe(by)
        st.caption("In production also sample real runs for judge and human grading, and alert on drift.")
    else:
        for title, url in REFERENCES:
            st.markdown(f"- [{title}]({url})")


# ---------------------------------------------------------------- call flow ----------------------------
def render_callflow() -> None:
    st.markdown("How a use case reaches the Ollama model, drawn from the source code. Each box is a function and an "
                "arrow means one function calls or refers to another. **Orange** boxes call the model wrapper; "
                "the **red** box sends the HTTP request to Ollama.")
    options = [(f"{i + 1}. {p.name}", f"patterns.{p.run.__qualname__}", p) for i, p in enumerate(PATTERNS)]
    options += [("Eval: run a suite", "evals.run_suite", None),
                ("Eval: calibrate the judge", "evals.calibrate_judge", None),
                ("Eval: improve the router prompt", "evals.improve_router", None)]
    labels = [o[0] for o in options]
    choice = st.selectbox("Use case", labels, key="acad_flow_pick")
    _, entry, pattern = options[labels.index(choice)]
    f = callflow.flow(entry)

    st.graphviz_chart(callflow.dot(f))
    for lib_label, note, _ in f.libraries:
        st.warning(f"{lib_label}. {note}", icon=":material/info:")
    if not f.reaches_ollama and not f.libraries:
        st.info("No path from this use case to an Ollama request was found in this code.")

    st.markdown("**Where the code calls the model**")
    st.dataframe(pd.DataFrame(callflow.call_sites(f)), hide_index=True)

    st.markdown("**Read the code, step by step**")
    picked = st.selectbox("Function", list(f.nodes), format_func=callflow.label, key="acad_flow_fn")
    st.code(callflow.source(picked), language="python")

    st.markdown("**Live: what really went to Ollama**")
    if pattern is None:
        st.caption("Eval suites make many calls. Run one on the Agent evals page and its requests are logged there.")
        return
    model = _model_picker()
    if st.button("Run this use case once", type="primary", icon=":material/play_arrow:",
                 disabled=model is None, key="acad_flow_run"):
        llm = LLM(model)
        try:
            with st.spinner(f"Running {pattern.name} on {model}…"):
                answer = pattern.run(llm, pattern.scenarios[0])
            st.session_state["acad_flow_live"] = {"pattern": pattern.key, "requests": llm.requests, "answer": answer}
        except Exception as exc:  # noqa: BLE001 -- show the failure; it is part of the lesson
            st.error(f"{type(exc).__name__}: {exc}")
    live = st.session_state.get("acad_flow_live")
    if live and live["pattern"] == pattern.key:
        st.metric("Requests sent to Ollama", len(live["requests"]), border=True)
        if live["requests"]:
            st.dataframe(pd.DataFrame(live["requests"]), hide_index=True)
        else:
            st.caption("No request reached Ollama. A guard, a rule or a human step stopped the run first.")
        if pattern.key == "strands":
            st.caption("Strands makes its own requests inside its library, so they do not appear in this log.")
        with st.container(border=True):
            st.markdown(live["answer"])
    st.caption("installed_models() also calls Ollama's /api/tags to list models. That is a lookup, not a model call, "
               "so the map leaves it out.")
