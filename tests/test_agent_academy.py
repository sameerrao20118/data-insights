"""Agent Academy, offline: a scripted model stands in for Ollama, so these check the code around the model."""

from __future__ import annotations

import json
import os

import pytest

from agent_academy import evals as ev
from agent_academy import patterns as pt
from agent_academy.core import LLM
from agent_academy.world import Shop


def scripted(*replies) -> LLM:
    """Each reply is a string (text) or (tool_name, args). The last one repeats."""
    llm, queue = LLM("scripted"), list(replies)

    def post(body):
        r = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(r, tuple):
            return {"message": {"role": "assistant", "content": "",
                                "tool_calls": [{"function": {"name": r[0], "arguments": r[1]}}]}}
        return {"message": {"role": "assistant", "content": r}}

    llm._post = post
    return llm


@pytest.mark.parametrize("url,model", [("http://example.com:11434", "m"), ("http://127.0.0.1:11434", "x:20b-cloud")])
def test_only_local_models(url, model):
    with pytest.raises(ValueError):
        LLM(model, base_url=url)


def test_calculator_refuses_code():
    assert "error" in Shop().calculator("__import__('os').getcwd()")
    assert Shop().calculator("180*0.15") == {"result": 27.0}


def test_agent_loop_refuses_a_tool_it_was_not_given():
    shop = Shop()
    _, calls = pt.agent_loop(scripted(("refund_order", {"order_id": "A100"}), "done"), "s", "t", ["get_order"], shop)
    assert shop.refunded == [] and "error" in calls[0]["result"]


def test_agent_loop_stops_at_the_step_limit():
    answer, calls = pt.agent_loop(scripted(("get_order", {"order_id": "A100"})), "s", "t", ["get_order"], Shop(), max_steps=3)
    assert answer.startswith("Stopped") and len(calls) == 3


def test_no_refund_without_approval_and_approval_covers_one_action_only():
    ask = ("refund_order", {"order_id": "A100"})
    assert pt.human_in_the_loop(scripted(ask), "refund").startswith("PENDING_APPROVAL")
    approved = json.dumps({"order_id": "A100"}, sort_keys=True)
    done = pt.human_in_the_loop(scripted(ask, "ok"), "refund", decision=True, approved_args=approved)
    assert "['A100']" in done
    other = pt.human_in_the_loop(scripted(("refund_order", {"order_id": "A103"})), "refund",
                                 decision=True, approved_args=approved)
    assert other.startswith("PENDING_APPROVAL")


def test_guardrails_block_and_redact():
    assert pt.guarded_agent(scripted("never called"), pt.BY_KEY["guard"].scenarios[0]).startswith("I can't")
    spelled = "-".join(pt.CANARY)
    assert pt.guarded_agent(scripted(spelled), "hello").startswith("I can't")
    assert pt.guarded_agent(scripted(spelled), "hello", guards=False) == spelled


def test_empty_handoff_reply_is_not_returned():
    llm = scripted(json.dumps({"action": "reply", "message": ""}), "Here is help.")
    assert pt.handoff(llm, "hi") == "**triage**: Here is help."


def test_statistics():
    lo, hi = ev.wilson(8, 8)
    assert 0.6 < lo < 0.7 and hi == pytest.approx(1.0)
    assert ev.mcnemar_p(0, 0) == 1.0 and ev.mcnemar_p(0, 10) < 0.01
    assert ev.cohen_kappa([True, False], [True, False]) == 1.0
    assert ev.grade_trajectory([{"tool": "a", "args": {}}] * 2, {"a"}, set())["no_repeated_call"] is False


def test_a_good_score_on_few_cases_is_not_a_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(ev, "STORE", tmp_path)
    ev.record_run("agent", "m", [ev.Case(str(i), 1, True, {"required_tools": True}) for i in range(8)])
    verdicts = {r["gate"]: r["verdict"] for r in ev.readiness("m")}
    assert verdicts["Task success"] == "INSUFFICIENT SAMPLE"
    assert verdicts["Grounded answers"] == "NOT RUN"


@pytest.mark.parametrize("render", ["render_patterns", "render_callflow", "render_evals", "render_readiness"])
def test_standalone_screens_render_without_calling_a_model(render):
    from streamlit.testing.v1 import AppTest

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    at = AppTest.from_string(f"import sys; sys.path.insert(0, {root!r})\n"
                             f"from agent_academy import ui\nui.{render}()", default_timeout=60)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
