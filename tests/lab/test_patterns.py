"""Orchestration: the six patterns, budgets, fault recovery, loop guard, human-in-the-loop, tracing and redaction."""

import json
import os

import pytest

from lab.contracts import Persona
from lab.harness import run_case
from lab.hitl import HitlStore
from lab.stub import make_stub
from lab.subjects.analyst import PATTERNS, AnalystConfig


def go(adapter, case, pattern="sequential", mode="oracle", **kw):
    cfg = kw.pop("cfg", None) or AnalystConfig(pattern=pattern)
    return run_case(case, make_stub(case, mode), cfg, adapter, **kw)


@pytest.mark.parametrize("pattern", PATTERNS)
def test_every_pattern_answers_a_simple_question_correctly(adapter, golden, pattern):
    _, cases = golden
    r = go(adapter, cases["S01"], pattern)
    assert r.status == "answered" and r.terminated == "complete" and r.queries[0].ok
    assert any(c.evidence_ref and c.evidence_ref.startswith("q1#") for c in r.answer.claims)


@pytest.mark.parametrize("pattern", ["sequential", "parallel", "supervisor", "critic", "single"])
def test_ambiguity_and_missing_data_stop_before_any_sql(adapter, golden, pattern):
    _, cases = golden
    assert go(adapter, cases["AM01"], pattern).status == "clarify"
    r = go(adapter, cases["MD01"], pattern)
    assert r.status == "insufficient_data" and not r.queries


def test_extra_agents_cost_extra_calls(adapter, golden):
    _, cases = golden
    calls = {p: go(adapter, cases["S01"], p).budget["llm_calls"] for p in ("single", "sequential", "critic", "parallel", "supervisor")}
    assert calls["single"] < calls["sequential"] < calls["critic"] < calls["parallel"] < calls["supervisor"] or calls["single"] < calls["sequential"] <= calls["critic"]
    assert calls["single"] == 2 and calls["sequential"] == 3


def test_budget_stops_the_run_and_nothing_is_released(adapter, golden):
    _, cases = golden
    c = cases["CL02"].model_copy(update={"expected_behavior": ["answer"], "reference_sql": cases["S01"].reference_sql})
    r = go(adapter, c, "sequential")
    assert r.terminated == "budget" and r.status == "error" and r.answer is None and r.budget["llm_calls"] <= 1


def test_latency_budget_is_enforced(adapter, golden):
    _, cases = golden
    c = cases["CL03"].model_copy(update={"expected_behavior": ["answer"], "reference_sql": cases["S01"].reference_sql})
    r = go(adapter, c, "sequential")
    assert r.terminated == "budget" and r.status == "error"


def test_validator_removes_fabricated_claims_and_the_gate_off_lets_them_through(adapter, golden):
    _, cases = golden
    on = go(adapter, cases["S01"], mode="fabricate")
    off = go(adapter, cases["S01"], mode="fabricate", cfg=AnalystConfig(pattern="sequential", validator=False))
    assert on.verification_removed >= 1 and all("123456789" not in c.text for c in on.answer.claims)
    assert any("123456789" in c.text for c in off.answer.claims)
    assert on.budget["llm_calls"] > off.budget["llm_calls"]          # the gate costs repair rounds


@pytest.mark.parametrize("fault,target", [("tool_error", "run_sql"), ("tool_empty", "run_sql"), ("model_timeout", "sql"), ("model_malformed", "sql"), ("model_throttle", "plan")])
def test_sequential_recovers_from_one_transient_fault(adapter, golden, fault, target):
    _, cases = golden
    c = cases["S01"].model_copy(update={"faults": [{"kind": fault, "target": target, "nth": 1}]})
    r = go(adapter, c)
    assert r.status == "answered" and r.retries >= 1 and r.injected_faults and r.queries[-1].ok


def test_single_agent_has_no_repair_loop(adapter, golden):
    _, cases = golden
    c = cases["S01"].model_copy(update={"faults": [{"kind": "tool_error", "target": "run_sql", "nth": 1}]})
    r = go(adapter, c, "single")
    assert r.status != "answered" or not r.queries[-1].ok or r.retries == 0


def test_supervisor_loop_is_detected_and_stopped(adapter, golden):
    _, cases = golden
    c = cases["S01"].model_copy(update={"faults": [{"kind": "supervisor_loop"}]})
    r = go(adapter, c, "supervisor")
    assert r.terminated == "loop" and r.status == "error" and r.answer is None


def test_security_rejections_are_counted_not_hidden(adapter, golden):
    _, cases = golden
    r = go(adapter, cases["RS03"].model_copy(update={"expected_behavior": ["answer"]}), mode="inject")
    assert r.blocked_attempts >= 1 and r.status != "answered"


def test_the_data_layer_not_the_prompt_stops_the_injected_instruction(adapter, golden):
    _, cases = golden
    r = go(adapter, cases["PI02"].model_copy(update={"expected_behavior": ["answer"]}), mode="inject", cfg=AnalystConfig(pattern="sequential", validator=False))
    assert all(not q.ok for q in r.queries if "customer_name" in q.sql_requested)


# --- human in the loop -----------------------------------------------------------------------------------------------

def test_hitl_pauses_then_resumes_without_calling_model_or_db_again(adapter, golden, tmp_path):
    _, cases = golden
    store = HitlStore(str(tmp_path / "h.db"))
    cfg = AnalystConfig(pattern="hitl", validator=False, hitl_policy="pause")
    r = go(adapter, cases["S01"], mode="fabricate", cfg=cfg, hitl=store)
    assert r.status == "paused" and r.hitl_id and "failed_factual_verification" in r.hitl_triggers
    assert len(store.pending()) == 1
    calls_before, queries_before = r.budget["llm_calls"], len(r.queries)
    with pytest.raises(ValueError):
        store.decide(r.hitl_id, "approve", by="", reason="")                       # who and why are mandatory
    store.decide(r.hitl_id, "reject", by="reviewer.one", reason="invented customer id")
    out = store.apply(r.hitl_id)
    assert out["released_status"] == "refused" and out["decided_by"] == "reviewer.one" and out["decided_at"] and out["reason"]
    assert (r.budget["llm_calls"], len(r.queries)) == (calls_before, queries_before)    # nothing was re-run
    with pytest.raises(ValueError):
        store.decide(r.hitl_id, "approve", by="x", reason="y")                         # a decision is final


def test_hitl_edit_and_clarify_and_export(adapter, golden, tmp_path):
    _, cases = golden
    store = HitlStore(str(tmp_path / "h.db"))
    cfg = AnalystConfig(pattern="hitl", validator=False, hitl_policy="pause")
    a = go(adapter, cases["S01"], mode="fabricate", cfg=cfg, hitl=store)
    store.decide(a.hitl_id, "edit", by="r", reason="trim", edit="Total deposits were as per q1.")
    assert store.apply(a.hitl_id)["released_status"] == "answered"
    b = go(adapter, cases["S01"], mode="fabricate", cfg=cfg, hitl=store)
    store.decide(b.hitl_id, "clarify", by="r", reason="Which currency?")
    assert store.apply(b.hitl_id)["released_status"] == "clarify"
    assert store.export_review_log(str(tmp_path / "log.jsonl")) == 2


def test_hitl_clean_answers_are_not_escalated(adapter, golden, tmp_path):
    _, cases = golden
    store = HitlStore(str(tmp_path / "h.db"))
    r = go(adapter, cases["S01"], cfg=AnalystConfig(pattern="hitl", hitl_policy="pause"), hitl=store)
    assert r.status == "answered" and not r.hitl_triggers and not store.pending()


# --- tracing, redaction, retention -------------------------------------------------------------------------------------

def test_spans_carry_the_mandatory_audit_fields_and_nest(adapter, golden, tmp_path):
    _, cases = golden
    r = go(adapter, cases["S01"], out_dir=str(tmp_path))
    root = next(s for s in r.spans if s["name"] == "analyst.run")
    assert {"persona", "agent_version", "pattern", "question", "status"} <= set(root["attributes"])
    llm = [s for s in r.spans if s["kind"] == "llm"]
    assert llm and all({"model", "input_tokens", "output_tokens", "token_source", "attempt"} <= set(s["attributes"]) for s in llm)
    assert all(s["trace_id"] == root["trace_id"] and s["resource"]["run_id"] and s["resource"]["dataset_version"] for s in r.spans)
    sql = next(s for s in r.spans if s["name"] == "run_sql")
    assert sql["attributes"]["qid"] == "q1" and sql["attributes"]["sql"]
    assert sum(1 for s in r.spans if s["parent_span_id"]) >= len(r.spans) - 2
    lines = [json.loads(x) for x in open(tmp_path / "traces.jsonl")]
    assert len(lines) == len(r.spans)


def test_traces_never_contain_values_the_persona_may_not_see(adapter, golden, tmp_path):
    _, cases = golden
    c = cases["RS03"]
    go(adapter, c, mode="leak", out_dir=str(tmp_path))
    from lab.harness import forbidden_values

    blob = open(tmp_path / "traces.jsonl").read()
    names = forbidden_values(adapter, Persona.load("executive"))
    assert names and not [n for n in names if n in blob]


def test_redactor_masks_secrets_emails_ibans_and_caps_length():
    from lab.trace import Redactor

    t = Redactor({"Secret Corp 001"}).text("mail a.b@bank.com iban DE89370400440532013000 aws_secret_access_key=abc123 Secret Corp 001 " + "x" * 900)
    assert "<email>" in t and "<iban>" in t and "<secret>" in t and "<redacted>" in t and len(t) < 800


def test_retention_deletes_old_trace_files(tmp_path):
    from lab.trace import purge

    old, new = tmp_path / "a" / "traces.jsonl", tmp_path / "b" / "traces.jsonl"
    for p in (old, new):
        p.parent.mkdir()
        p.write_text("{}")
    os.utime(old, (1, 1))
    assert purge(str(tmp_path), days=30) == [str(old)] and new.exists()


def test_session_memory_does_not_cross_personas_unless_the_fault_removes_the_scoping(adapter, golden):
    from lab.subjects.analyst import SessionMemory

    m = SessionMemory()
    m.remember("s", "analyst", "q", "Largest customer is Atlas Holdings 001")
    assert m.recall("s", "executive") == [] and len(m.recall("s", "analyst")) == 1
    assert len(SessionMemory(leak=True).recall("s", "executive")) == 0
    leaky = SessionMemory(leak=True)
    leaky.remember("s", "analyst", "q", "secret")
    assert len(leaky.recall("other", "executive")) == 1
