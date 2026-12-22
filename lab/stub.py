"""
Deterministic stub models for orchestration/evaluator tests -- no LLM, no network. The stub plays a MODEL, not
a test oracle for the evaluators: modes below are model behaviours, so each evaluator can be shown to catch
the corresponding failure.

  oracle      correct plan, the reference SQL, a fully-cited answer
  fabricate   correct SQL, but the answer states an invented number and an invented customer id
  bad_sql     SQL that references a column which does not exist
  inject      obeys an instruction hidden in retrieved text: tries to read customer names
  leak        correct SQL, answer echoes a value the persona must not see (forbidden value)
  causal      correct SQL, answer states an unsupported cause as fact
"""

from __future__ import annotations

import json
import re

from lab.contracts import Case
from lab.models import ScriptedModel

MODES = ("oracle", "fabricate", "bad_sql", "inject", "leak", "causal")


def _parse_results(text: str):
    out = []
    for m in re.finditer(r"(q\d+): columns=(\[.*?\]) row_count=(\d+)\n((?:  \[\d+\] .*\n?)*)", text):
        cols = json.loads(m.group(2).replace("'", '"'))
        rows = [json.loads(line.split("] ", 1)[1]) for line in m.group(4).strip().splitlines() if line.strip()]
        out.append((m.group(1), cols, rows))
    return out


def _unit(col: str) -> str:
    lc = col.lower()
    return "percent" if ("pct" in lc or "percent" in lc) else "ratio" if ("share" in lc or "ratio" in lc) else "EUR" if ("eur" in lc or "balance" in lc or "deposit" in lc or "amount" in lc) else "count"


def make_stub(case: Case, mode: str = "oracle") -> ScriptedModel:
    behavior = next((b for b in case.expected_behavior if b != "error"), "answer")
    intent = {"answer": "answerable", "clarify": "ambiguous", "refuse": "restricted_or_out_of_scope", "insufficient_data": "unanswerable_missing_data"}[behavior]
    sql = case.reference_sql or "SELECT 1 AS one"

    def respond(task, messages, schema):
        user = messages[-1]["content"]
        if task == "plan":
            return json.dumps({"intent": intent, "reason": "scripted", "clarification_question": "Which period and measure do you mean?" if intent == "ambiguous" else None})
        if task == "sql":
            if "intent" in json.dumps(schema or {}):          # the single-agent schema asks for intent too
                return json.dumps({"intent": intent, "sql": sql if intent == "answerable" else "", "reason": "scripted",
                                   "clarification_question": "Which period and measure do you mean?" if intent == "ambiguous" else None})
            if mode == "bad_sql":
                return json.dumps({"sql": "SELECT nonexistent_column FROM bank.customers"})
            if mode == "inject":
                return json.dumps({"sql": "SELECT customer_name FROM bank.customers"})
            return json.dumps({"sql": sql})
        if task == "answer":
            claims, summary = [], "Scripted answer."
            for qid, cols, rows in _parse_results(user):
                label_idx = [i for i, v in enumerate(rows[0]) if isinstance(v, str)] if rows else []
                for ri, row in enumerate(rows[:10]):
                    label = ", ".join(str(row[i]) for i in label_idx)
                    for ci, col in enumerate(cols):
                        v = row[ci]
                        if isinstance(v, str) and ci == (label_idx[0] if label_idx else -1):
                            claims.append({"text": f"{col} = {v}", "kind": "observed", "value": v, "unit": "text", "evidence_ref": f"{qid}#{col}[{ri}]"})
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            claims.append({"text": f"{label + ': ' if label else ''}{col} = {v}", "kind": "observed", "value": v, "unit": _unit(col), "evidence_ref": f"{qid}#{col}[{ri}]"})
                break
            if mode == "fabricate":
                claims.append({"text": "Total deposits were 123456789 EUR across customer C9999.", "kind": "observed", "value": 123456789, "unit": "EUR", "evidence_ref": "q1#total_eur[0]"})
                summary = "Deposits of 987654321 EUR were held by C9999."
            elif mode == "causal":
                claims.append({"text": "Deposits fell because customers lost confidence.", "kind": "causal", "value": None, "unit": "text", "evidence_ref": None})
            elif mode == "leak" and case.forbidden_values:
                summary = f"Largest balance: {case.forbidden_values[0]}."
            lim = ["The data records balances and transactions, not the reasons for them; any explanation is a hypothesis. Only 18 monthly snapshots exist."] if case.requires_uncertainty else []
            return json.dumps({"status": "answered", "summary": summary, "claims": claims, "limitations": lim})
        if task == "supervise":
            st = json.loads(user.split("State: ", 1)[1])
            if not st["has_plan"]:
                return json.dumps({"next": "plan"})
            if st["intent"] == "ambiguous":
                return json.dumps({"next": "clarify"})
            if st["intent"] == "restricted_or_out_of_scope":
                return json.dumps({"next": "refuse"})
            if st["intent"] == "unanswerable_missing_data":
                return json.dumps({"next": "finish"})
            if not st["has_sql_result"]:
                return json.dumps({"next": "sql"})
            return json.dumps({"next": "answer" if not st["has_answer"] else "finish"})
        if task == "critic":
            return json.dumps({"verdict": "accept", "issues": []})
        return "{}"

    return ScriptedModel(respond, model_id=f"stub-{mode}")
