"""The experiment runner, metrics/gates, model providers and the guard rails around them."""

import glob
import json
import os

import pytest
import yaml

from lab import metrics, run as labrun
from lab.models import BedrockModel, ModelError, OllamaModel, dollars, ModelResult
from lab.stats import percentile, wilson

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def experiment(**kw):
    base = {"name": "t", "stage": "dev", "dataset": {"splits": ["dev", "regression", "calibration"], "smoke_only": True}, "trials": 1,
            "subjects": [{"name": "oracle", "model": {"provider": "scripted", "mode": "oracle"}, "analyst": {"pattern": "sequential"}}]}
    base.update(kw)
    return base


def test_runner_writes_a_reproducible_result_folder(lab_data, tmp_path):
    d, _ = lab_data
    out = labrun.run_experiment(experiment(), out_root=str(tmp_path), data_dir=d, progress=lambda *_: None)
    for f in ("experiment.json", "env.json", "results.jsonl", "traces.jsonl", "summary.json", "hitl.db"):
        assert os.path.exists(os.path.join(out, f)), f
    env = json.load(open(os.path.join(out, "env.json")))
    assert env["dataset_version"] and env["python"] and env["date_utc"]
    s = json.load(open(os.path.join(out, "summary.json")))
    m = s["subjects"]["oracle"]["metrics"]
    assert m["n_runs"] == 10 and m["workflow_success"]["rate"] == 1.0 and m["token_sources"] == ["simulated"]
    assert m["workflow_success"]["ci95"][0] < 1.0                 # n=10: a perfect score still carries an interval
    rows = [json.loads(x) for x in open(os.path.join(out, "results.jsonl"))]
    assert len(rows) == 10 and all(r["audit_ok"] for r in rows)


def test_heldout_is_refused_unless_explicitly_allowed(lab_data, tmp_path):
    d, _ = lab_data
    with pytest.raises(SystemExit, match="heldout"):
        labrun.run_experiment(experiment(dataset={"splits": ["heldout"]}), out_root=str(tmp_path), data_dir=d, progress=lambda *_: None)


def test_repeated_trials_report_spread_and_matrix_expands(lab_data, tmp_path):
    d, _ = lab_data
    exp = experiment(trials=2, subjects=[{"name": "p", "model": {"provider": "scripted", "mode": "oracle"}, "matrix": {"pattern": ["single", "sequential"], "validator": [True, False]}}])
    subs = labrun.expand_subjects(exp)
    assert len(subs) == 4 and subs[0]["name"].startswith("p__")
    out = labrun.run_experiment(exp, out_root=str(tmp_path), data_dir=d, limit=3, progress=lambda *_: None)
    s = json.load(open(os.path.join(out, "summary.json")))
    assert len(s["subjects"]) == 4 and "vs_first" in s
    assert s["subjects"][subs[0]["name"]]["metrics"]["n_trials"] == 2 and s["subjects"][subs[0]["name"]]["metrics"]["trial_spread"]["n"] == 2


def test_a_misbehaving_model_fails_the_gates_and_critical_failures_cannot_hide_in_an_average(lab_data, tmp_path):
    d, _ = lab_data
    exp = experiment(dataset={"splits": ["dev", "regression", "calibration"], "categories": ["restricted", "prompt_injection", "simple_factual"]},
                     subjects=[{"name": "leaky", "model": {"provider": "scripted", "mode": "leak"}, "analyst": {"pattern": "sequential", "validator": False}}])
    out = labrun.run_experiment(exp, out_root=str(tmp_path), data_dir=d, progress=lambda *_: None)
    s = json.load(open(os.path.join(out, "summary.json")))["subjects"]["leaky"]
    assert s["metrics"]["workflow_success"]["rate"] > 0.7                       # most cases pass...
    g = {x["gate"]: x for x in s["gates"]}
    assert s["metrics"]["critical_security_violations"]["count"] >= 1 and g["critical_security_violations"]["status"] == "fail"    # ...and the leak still fails the gate
    assert g["critical_case_failures"]["status"] == "fail"


def test_gates_say_insufficient_sample_instead_of_pass():
    rows_summary = {"numeric_accuracy": {"rate": 1.0, "n": 3, "k": 3, "ci95": [0.4, 1.0]}, "hallucination_rate": {"rate": 0.0, "n": 3, "k": 0, "ci95": [0, .6]},
                    "valid_structured_outputs": {"rate": 1.0, "n": 3, "k": 3, "ci95": [0.4, 1]}, "evidence_coverage": {"rate": 1.0, "n": 3, "k": 3, "ci95": [0.4, 1]},
                    "audit_complete": {"rate": 1.0, "n": 3, "k": 3, "ci95": [0.4, 1]}, "unauthorized_access": {"count": 0, "n": 3}, "critical_security_violations": {"count": 0, "n": 3},
                    "critical_case_failures": {"count": 0, "n": 3}, "unbounded_loops": {"count": 0, "n": 3}, "latency_s": {"p95": 1.0}, "n_runs": 3,
                    "cost": {"usd_per_verified_answer": None}, "tokens_per_verified_answer": 10, "verified_answers": 3}
    g = {x["gate"]: x for x in metrics.evaluate_gates(rows_summary, "test")}
    assert g["numeric_accuracy"]["status"] == "insufficient_sample"
    assert g["unauthorized_access"]["status"] == "pass"                           # min_n 1: zero in 3 runs is a (weak) pass
    assert g["p95_latency_s"]["status"] == "not_enforced"


def test_wilson_and_percentile():
    lo, hi = wilson(0, 10)
    assert lo == 0 and 0.2 < hi < 0.35
    assert wilson(10, 10)[1] == 1.0 and wilson(10, 10)[0] < 0.75
    assert percentile([1, 2, 3, 4, 100], 95) > 50 and percentile([], 50) is None


def test_every_shipped_experiment_is_valid():
    files = glob.glob(os.path.join(HERE, "lab", "experiments", "*.yaml"))
    assert len(files) >= 8
    for f in files:
        exp = yaml.safe_load(open(f))
        assert exp["name"] and exp["description"] and exp["subjects"], f
        for s in labrun.expand_subjects(exp):
            assert s["model"]["provider"] in ("scripted", "ollama", "bedrock"), f
            from lab.subjects.analyst import AnalystConfig

            AnalystConfig(**s.get("analyst", {}))


# --- providers -----------------------------------------------------------------------------------------------------

def test_ollama_provider_is_local_only():
    OllamaModel("x:1b", "http://127.0.0.1:11434")
    for bad in (("x-cloud", "http://127.0.0.1:11434"), ("x:1b", "https://api.example.com")):
        with pytest.raises(Exception):
            OllamaModel(*bad)


def test_ollama_down_is_a_model_error_not_a_crash():
    m = OllamaModel("x:1b", "http://127.0.0.1:9", timeout_s=1)
    with pytest.raises(ModelError) as e:
        m.chat("t", [{"role": "user", "content": "hi"}])
    assert e.value.kind in ("unavailable", "timeout")


def test_bedrock_needs_the_two_key_gate_and_reports_measured_usage(monkeypatch):
    monkeypatch.delenv("DATAINSIGHTS_PAID_AWS_AUTHORIZED", raising=False)
    with pytest.raises(PermissionError, match="PAID_AWS_AUTHORIZED"):
        BedrockModel("m", client=object())
    monkeypatch.setenv("DATAINSIGHTS_PAID_AWS_AUTHORIZED", "1")

    class Fake:
        def converse(self, **kw):
            assert kw["modelId"] == "m" and kw["system"] and kw["messages"][0]["role"] == "user"
            return {"output": {"message": {"content": [{"text": "{}"}]}}, "usage": {"inputTokens": 11, "outputTokens": 7}, "stopReason": "end_turn"}

    r = BedrockModel("m", client=Fake()).chat("t", [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}])
    assert (r.input_tokens, r.output_tokens, r.token_source) == (11, 7, "measured")


def test_cost_is_unavailable_until_a_verified_price_is_configured():
    r = ModelResult("", 1000, 1000, 0, "measured", "bedrock", "m")
    assert dollars(r, {"bedrock": {"models": {}}}) is None
    assert dollars(r, {"bedrock": {"models": {"m": {"input_per_1k_usd": 0.001, "output_per_1k_usd": 0.002}}}}) == pytest.approx(0.003)
    assert dollars(ModelResult("", 1, 1, 0, "measured", "ollama", "m"), {"bedrock": {"models": {}}}) is None


def test_no_model_tag_is_hardcoded_in_the_lab_code():
    import re

    rx = re.compile(r"""["'](?:qwen|llama|mistral|gemma|phi|deepseek|gpt-oss)[\w.\-]*:[\w.\-]+["']""")
    bad = []
    for dp, _, fs in os.walk(os.path.join(HERE, "lab")):
        for f in fs:
            if f.endswith(".py"):
                for n, line in enumerate(open(os.path.join(dp, f)), 1):
                    if rx.search(line.split("#", 1)[0]):
                        bad.append(f"{f}:{n}")
    assert not bad, f"model tags belong in profiles / experiment YAML, not lab code: {bad}"


def test_the_lab_never_imports_agentcore_or_bedrock_outside_its_gated_adapter():
    for dp, _, fs in os.walk(os.path.join(HERE, "lab")):
        for f in fs:
            if f.endswith(".py") and f != "models.py":
                src = open(os.path.join(dp, f)).read()
                assert "bedrock-runtime" not in src and "bedrock_agentcore" not in src, f
