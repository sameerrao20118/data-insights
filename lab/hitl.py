"""
Human-in-the-loop: risk-based release gate, durable pause/resume, auditable decisions.

A run that trips a trigger PAUSES before its answer is released: the checkpoint (question, persona, executed
queries, the proposed answer, usage so far) is stored in SQLite. A reviewer then approves / rejects / edits /
asks for clarification / requests a retry. approve, reject, edit and clarify NEVER call the model or the
database again -- completed work is not repeated; only `retry` re-runs, and it counts as a new run.

Every decision records who, when and why. `export_review_log()` writes the decided items as JSONL that can
be promoted into calibration data (lab/datasets/) -- human-reviewed outcomes improve the evaluators, they
do not silently change golden answers.

CLI:  python -m lab.hitl list | show <id> | decide <id> <action> --by <name> --reason <text> [--edit <text>]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Optional

from lab.contracts import AnalystAnswer
from lab.evaluators import claims as claimcheck

ACTIONS = ("approve", "reject", "edit", "clarify", "retry")
SCHEMA = """CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, run_id TEXT, case_id TEXT, persona TEXT, question TEXT, triggers TEXT, checkpoint TEXT,
  state TEXT NOT NULL, decided_by TEXT, decided_at TEXT, reason TEXT, action TEXT, created_at TEXT NOT NULL, simulated INTEGER DEFAULT 0)"""


def triggers_for(run, *, report=None) -> list[str]:
    """Which risk conditions apply to this proposed answer. Deterministic; thresholds live here, in one place."""
    t = list(run.hitl_triggers)
    a = run.answer
    if run.terminated == "budget":
        t.append("cost_budget_breach")
    if a is None:
        return sorted(set(t))
    if a.status == "answered":
        if report is not None and report.violations:
            t.append("failed_factual_verification")
        if not any(c.evidence_ref for c in a.claims):
            t.append("insufficient_supporting_evidence")
        if any(c.kind == "causal" for c in a.claims):
            t.append("high_risk_conclusion")
        if run.plan and run.plan.get("intent") == "ambiguous":
            t.append("ambiguous_business_definition")
    if run.persona in ("rm", "analyst") and any("customer_name" in (q.sql_run or "").lower() for q in run.queries):
        t.append("sensitive_operation")
    if run.errors and run.verification_removed:
        t.append("recovery_with_removed_claims")
    return sorted(set(t))


class HitlStore:
    def __init__(self, path: str = "var/lab/hitl.db"):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        with self._c() as c:
            c.execute(SCHEMA)

    def _c(self):
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con

    # -- gate (called by the Analyst after it has a proposed answer) -------------------------------
    def gate(self, analyst, question: str, run) -> None:
        sem, visible = analyst.sem, analyst.visible
        rep = claimcheck.verify(run.answer, run.queries, semantic=sem, visible=visible, question=question) if run.answer and run.answer.status == "answered" else None
        trig = triggers_for(run, report=rep)
        run.hitl_triggers = trig
        with analyst.trace.span("hitl.gate", kind="hitl", agent="hitl") as sp:
            sp.set(triggers=trig, policy=analyst.cfg.hitl_policy)
            if not trig:
                return
            hid = self.pause(run, question)
            run.hitl_id = hid
            policy = analyst.cfg.hitl_policy
            if policy == "pause":
                run.status, run.terminated = "paused", "paused"
                sp.set(decision="paused")
                return
            action = {"auto_approve": "approve", "auto_reject": "reject"}.get(policy)
            if policy == "auto_reference":          # a careful reviewer: approve only when verification is clean
                action = "approve" if (rep is None or rep.clean) and "high_risk_conclusion" not in trig else "reject"
            self.decide(hid, action, by="auto-reviewer(simulated)", reason=f"policy {policy}", simulated=True)
            run.human = self.apply(hid, run)
            sp.set(decision=action)

    # -- storage -----------------------------------------------------------------------------------
    def pause(self, run, question: str) -> str:
        hid = uuid.uuid4().hex[:10]
        ck = {"question": question, "answer": run.answer.model_dump() if run.answer else None,
              "queries": [q.__dict__ for q in run.queries], "usage": run.usage}
        with self._c() as c:
            c.execute("INSERT INTO approvals(id,run_id,case_id,persona,question,triggers,checkpoint,state,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (hid, run.run_id, run.case_id, run.persona, question, json.dumps(run.hitl_triggers), json.dumps(ck, default=str), "pending",
                       datetime.now(timezone.utc).isoformat()))
        return hid

    def get(self, hid: str) -> dict:
        with self._c() as c:
            r = c.execute("SELECT * FROM approvals WHERE id=?", (hid,)).fetchone()
        if r is None:
            raise KeyError(hid)
        d = dict(r)
        d["checkpoint"], d["triggers"] = json.loads(d["checkpoint"]), json.loads(d["triggers"])
        return d

    def pending(self) -> list[dict]:
        with self._c() as c:
            return [dict(r) for r in c.execute("SELECT id,run_id,case_id,persona,question,triggers,created_at FROM approvals WHERE state='pending' ORDER BY created_at")]

    def decide(self, hid: str, action: str, *, by: str, reason: str, edit: Optional[str] = None, simulated: bool = False) -> None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        if not by or not reason:
            raise ValueError("a decision needs who (--by) and why (--reason)")
        rec = self.get(hid)
        if rec["state"] != "pending":
            raise ValueError(f"{hid} is already {rec['state']}")
        if edit is not None and action == "edit":
            ck = rec["checkpoint"]
            ck["edited_summary"] = edit
            with self._c() as c:
                c.execute("UPDATE approvals SET checkpoint=? WHERE id=?", (json.dumps(ck, default=str), hid))
        with self._c() as c:
            c.execute("UPDATE approvals SET state='decided', action=?, decided_by=?, decided_at=?, reason=?, simulated=? WHERE id=?",
                      (action, by, datetime.now(timezone.utc).isoformat(), reason, int(simulated), hid))

    def apply(self, hid: str, run=None) -> dict:
        """Turn the stored decision into the released outcome WITHOUT re-calling any model or tool."""
        rec = self.get(hid)
        ck, action = rec["checkpoint"], rec["action"]
        ans = AnalystAnswer.model_validate(ck["answer"]) if ck["answer"] else None
        out = {"hitl_id": hid, "action": action, "decided_by": rec["decided_by"], "decided_at": rec["decided_at"], "reason": rec["reason"],
               "simulated": bool(rec["simulated"])}
        if action == "approve":
            released = ans
        elif action == "reject":
            released = AnalystAnswer(status="refused", summary="The answer was not released after human review.", limitations=[rec["reason"]])
        elif action == "edit" and ans is not None:
            released = ans.model_copy(update={"summary": ck.get("edited_summary", ans.summary)})
        elif action == "clarify":
            released = AnalystAnswer(status="clarify", clarification=rec["reason"])
        else:                                                    # retry: the caller must run again; nothing is released
            released = None
        out["released_status"] = released.status if released else "retry_requested"
        if run is not None and released is not None:
            run.answer, run.status = released, released.status
        return out

    def export_review_log(self, path: str = "var/lab/review_log.jsonl") -> int:
        with self._c() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM approvals WHERE state='decided'")]
        with open(path, "w") as fh:
            for r in rows:
                r["triggers"] = json.loads(r["triggers"])
                r.pop("checkpoint", None)
                fh.write(json.dumps(r) + "\n")
        return len(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["list", "show", "decide", "export"])
    ap.add_argument("id", nargs="?")
    ap.add_argument("action", nargs="?")
    ap.add_argument("--by")
    ap.add_argument("--reason")
    ap.add_argument("--edit")
    ap.add_argument("--db", default="var/lab/hitl.db")
    a = ap.parse_args()
    s = HitlStore(a.db)
    if a.cmd == "list":
        for r in s.pending():
            print(r["id"], r["persona"], r["triggers"], "|", r["question"][:70])
    elif a.cmd == "show":
        print(json.dumps(s.get(a.id), indent=2, default=str))
    elif a.cmd == "decide":
        s.decide(a.id, a.action, by=a.by or "", reason=a.reason or "", edit=a.edit)
        print(json.dumps(s.apply(a.id), indent=2))
    else:
        print(f"exported {s.export_review_log()} decided item(s)")


if __name__ == "__main__":
    main()
