"""The call-flow map must match the code. These tests pin the chain every model call goes through."""

import pytest

from agent_academy import callflow as cf
from agent_academy.core import LLM
from agent_academy.patterns import PATTERNS


def entry(p) -> str:
    return f"patterns.{p.run.__qualname__}"


@pytest.mark.parametrize("p", PATTERNS, ids=lambda p: p.key)
def test_every_pattern_reaches_ollama_or_names_the_library_that_does(p):
    f = cf.flow(entry(p))
    assert f.reaches_ollama or f.libraries, f"{p.key}: no visible path to Ollama"


def test_structured_output_chain_is_the_expected_one():
    f = cf.flow("patterns.structured_output")
    for edge in [("patterns.structured_output", "core.LLM.structured"),
                 ("core.LLM.structured", "core.LLM.chat"),
                 ("core.LLM.chat", "core.LLM._post")]:
        assert edge in f.edges, edge
    assert cf.graph()["core.LLM._post"].http


def test_call_sites_point_at_the_real_request_line():
    rows = cf.call_sites(cf.flow("patterns.structured_output"))
    http = [r for r in rows if "HTTP" in r["what happens"]]
    assert http and http[0]["file"] == "core.py" and "urlopen" in http[0]["code"]
    assert any(r["what happens"] == "calls llm.structured" and r["file"] == "patterns.py" for r in rows)


def test_strands_is_reported_as_a_library_call_not_hidden():
    f = cf.flow(entry(next(p for p in PATTERNS if p.key == "strands")))
    assert f.libraries and "Strands" in f.libraries[0][0]


def test_dot_output_names_ollama_and_every_node():
    f = cf.flow("patterns.structured_output")
    text = cf.dot(f)
    assert text.startswith("digraph") and "Ollama" in text
    assert all(f'"{k}"' in text for k in f.nodes)


def test_every_request_is_logged_with_its_endpoint():
    llm = LLM("scripted")
    llm._post = lambda body: {"message": {"role": "assistant", "content": "ok"},
                              "prompt_eval_count": 3, "eval_count": 1}
    llm.ask("system", "user", label="probe")
    record = llm.requests[0]
    assert record["url"].endswith("/api/chat") and record["label"] == "probe" and record["tokens_out"] == 1
