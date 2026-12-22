"""
Deterministic semantic-context retrieval (no LLM). Builds the text an agent receives from
lab/config/semantic.yaml, limited to what the PERSONA can see (least privilege applies to
the context too: a denied column is never even described to the model).

Ablations an experiment can switch: semantic=False (names only, no descriptions/metrics/docs),
max_tables (context reduction), and the faults in lab/faults.py.
"""

from __future__ import annotations

import re

from lab.contracts import load_yaml

_STOP = {"the", "a", "of", "in", "and", "to", "for", "by", "is", "are", "what", "which", "how", "did", "was", "last", "month", "me", "show", "with", "on", "at", "has", "have"}


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]+", s.lower()) if t not in _STOP and len(t) > 2}


def load_semantic() -> dict:
    return load_yaml("semantic.yaml")


def build(question: str, visible: dict[str, list[str]], *, semantic: bool = True, max_tables: int | None = None, faults=None,
          as_of: str = "2026-07-15", sem: dict | None = None, dialect: str = "DuckDB") -> dict:
    sem = sem or load_semantic()
    ctx = {"tables": {t: {"description": sem["tables"][t]["description"],
                          "columns": {c: sem["tables"][t]["columns"].get(c, "") for c in cols}}
                      for t, cols in visible.items() if t in sem["tables"]},
           "metrics": sem["metrics"], "documents": sem["documents"], "reporting": sem["reporting"]}
    if faults:
        ctx = faults.mutate_context(ctx)
    q = _tokens(question)
    if max_tables:
        def score(t: str) -> int:
            blob = " ".join([t, ctx["tables"][t]["description"], *ctx["tables"][t]["columns"], *ctx["tables"][t]["columns"].values()])
            return len(q & _tokens(blob))
        keep = sorted(ctx["tables"], key=lambda t: (-score(t), t))[:max_tables]
        ctx["tables"] = {t: ctx["tables"][t] for t in keep}
    docs = sorted(ctx["documents"], key=lambda d: -len(q & _tokens(d["title"] + " " + d["text"])))[:2] if semantic else []
    lines = [f"Today (as_of) is {as_of}. Query only the schema `bank`, writing every table as bank.<table> ({dialect} SQL, one SELECT)."]
    for t, d in ctx["tables"].items():
        if semantic:
            lines.append(f"TABLE bank.{t}: {d['description']}")
            lines += [f"  - {c}: {desc}" if desc else f"  - {c}" for c, desc in d["columns"].items()]
        else:
            lines.append(f"TABLE bank.{t}: " + ", ".join(d["columns"]))
    if semantic:
        r = ctx["reporting"]
        lines.append(f"REPORTING: currency {r['currency']}; latest complete month end {r['latest_complete_month']}; first {r['first_month']}. {r['note']}")
        lines += [f"METRIC {m}: {v['description']} Definition: {v['definition']}" for m, v in ctx["metrics"].items()]
        lines += [f"DOCUMENT {d['id']} ({d['title']}): {d['text']}" for d in docs]
    text = "\n".join(lines)
    if ctx.get("_truncate_chars"):
        text = text[: ctx["_truncate_chars"]]
    return {"text": text, "tables": list(ctx["tables"]), "metrics": list(ctx["metrics"]) if semantic else [],
            "doc_ids": [d["id"] for d in docs], "chars": len(text)}
