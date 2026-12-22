"""
Claim-level verification (hallucination detection) -- deterministic, no LLM. Every claim in an answer is
checked against the executed query results, the semantic layer's definitions and the approved documents.

Violation codes (`critical` ones fail a case regardless of any other score):
  value_mismatch*       claim cites a cell and states a different number
  fabricated_reference* evidence_ref points to a query/column/row/definition/document that does not exist
  missing_evidence      an observed/statistical claim with no evidence_ref
  unsupported_causal    causal claim: the data records balances and transactions, never reasons
  missing_uncertainty   hypothesis claim without hedging language
  unbacked_number*      a number in the prose that is in no query result and no claim
  invented_entity*      a customer/account id in the prose that no query returned
  nonexistent_identifier a `table`/`bank.table`/`column` the persona's schema does not have
  beyond_period*        an observation about a period after the latest complete month
  unsupported_recommendation  advice stated as established fact
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from lab.contracts import AnalystAnswer, QueryRecord

REF = re.compile(r"^q(\d+)#([A-Za-z_][\w]*)\[(\d+)\]$")
HEDGES = ("may", "might", "could", "possibly", "possible", "likely", "suggest", "hypothes", "consistent with", "appears", "potential", "perhaps")
NUM = re.compile(r"(?<![\w.#])-?\d[\d,]*\.?\d*(?:\s?(?:%|k|m|bn))?(?![\w])", re.I)
ID_RE = re.compile(r"\b[CA]\d{4,5}\b")
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september",
                                       "october", "november", "december"], 1)}
CRITICAL = {"value_mismatch", "fabricated_reference", "unbacked_number", "invented_entity", "beyond_period"}


@dataclass
class Violation:
    code: str
    detail: str
    claim: Optional[int] = None

    @property
    def critical(self) -> bool:
        return self.code in CRITICAL


@dataclass
class ClaimReport:
    n_claims: int = 0
    n_supported: int = 0
    violations: list[Violation] = field(default_factory=list)
    supported: list[int] = field(default_factory=list)

    @property
    def critical(self) -> list[Violation]:
        return [v for v in self.violations if v.critical]

    @property
    def clean(self) -> bool:
        return not self.violations

    def bad_claims(self) -> set[int]:
        return {v.claim for v in self.violations if v.claim is not None and v.code != "missing_uncertainty"}


def _decimals(v: float) -> int:
    s = repr(float(v))
    return len(s.split(".")[1].rstrip("0")) if "." in s and "e" not in s else 0


def tolerance(value: float, expected: float, rel: float = 0.005) -> float:
    return max(rel * abs(expected), 0.5 * 10 ** -_decimals(value))


UNIT_VARIANTS = {"EUR": (1.0,), "EUR_k": (1e-3,), "EUR_m": (1e-6,), "percent": (1.0, 100.0), "ratio": (1.0, 0.01),
                 "count": (1.0,), None: (1.0, 1e-3, 1e-6, 100.0)}


def _cell(queries: dict[int, QueryRecord], ref: str):
    m = REF.match(ref or "")
    if not m:
        return None, "malformed evidence_ref"
    q = queries.get(int(m.group(1)))
    if q is None or not q.ok:
        return None, f"query q{m.group(1)} was not executed successfully"
    if m.group(2) not in q.columns:
        return None, f"column {m.group(2)!r} not in q{m.group(1)} (has {q.columns})"
    r = int(m.group(3))
    if r >= len(q.rows):
        return None, f"row {r} does not exist in q{m.group(1)} ({len(q.rows)} rows)"
    return q.rows[r][q.columns.index(m.group(2))], ""


def _numeric_cells(queries: list[QueryRecord]) -> list[float]:
    return [float(v) for q in queries if q.ok for r in q.rows for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _supported_anywhere(x: float, cells: list[float], decimals: int) -> bool:
    for c in cells:
        for f in (1.0, 1e-3, 1e-6, 100.0, 1e-2):
            e = c * f
            if abs(x - e) <= max(0.005 * abs(e), 0.5 * 10 ** -decimals):
                return True
            if abs(x + e) <= max(0.005 * abs(e), 0.5 * 10 ** -decimals):     # sign words: "fell 8%" for -8
                return True
    return False


def _parse_num(tok: str) -> Optional[tuple[float, int]]:
    t = tok.strip().lower().replace(",", "")
    for suf in ("bn", "%", "k", "m"):
        if t.endswith(suf):
            t = t[: -len(suf)].strip()
            break
    try:
        v = float(t)
    except ValueError:
        return None
    return v, (len(t.split(".")[1]) if "." in t else 0)


def _dates_in(text: str) -> list[str]:
    out = [m.group(0)[:10] for m in re.finditer(r"\b(20\d\d)-(\d\d)(?:-(\d\d))?\b", text)]
    for m in re.finditer(r"\b(" + "|".join(MONTHS) + r")\s+(20\d\d)\b", text.lower()):
        mo = MONTHS[m.group(1)]
        out.append(f"{m.group(2)}-{mo:02d}")
    return out


def verify(answer: AnalystAnswer, queries: list[QueryRecord], *, semantic: dict, visible: dict[str, list[str]], question: str = "",
           latest_month_end: str = "2026-06-30") -> ClaimReport:
    qmap = {int(q.qid[1:]): q for q in queries}
    rep = ClaimReport(n_claims=len(answer.claims))
    docs = {d["id"] for d in semantic["documents"]}
    metrics = set(semantic["metrics"])
    cutoff = latest_month_end[:7]

    for i, c in enumerate(answer.claims):
        bad = False

        def flag(code, detail):
            nonlocal bad
            bad = True
            rep.violations.append(Violation(code, detail, i))

        ref = c.evidence_ref or ""
        if c.kind == "causal":
            flag("unsupported_causal", c.text[:120])
        elif c.kind == "hypothesis":
            if not any(h in c.text.lower() for h in HEDGES):
                flag("missing_uncertainty", c.text[:120])
        elif c.kind in ("observed", "statistical"):
            if not ref:
                flag("missing_evidence", c.text[:120])
        if ref.startswith("def#"):
            if ref[4:] not in metrics:
                flag("fabricated_reference", f"no metric definition {ref!r}")
        elif ref.startswith("doc#"):
            if ref[4:] not in docs:
                flag("fabricated_reference", f"no approved document {ref!r}")
        elif ref:
            cell, why = _cell(qmap, ref)
            if why:
                flag("fabricated_reference", why)
            elif c.value is not None:
                if isinstance(c.value, (int, float)) and isinstance(cell, (int, float)):
                    ok = any(abs(c.value - cell * f) <= tolerance(c.value, cell * f) for f in UNIT_VARIANTS.get(c.unit, UNIT_VARIANTS[None]))
                    if not ok:
                        flag("value_mismatch", f"claim says {c.value} ({c.unit}); {ref} is {cell}")
                elif str(c.value).strip().casefold() != str(cell).strip().casefold():
                    flag("value_mismatch", f"claim says {c.value!r}; {ref} is {cell!r}")
        elif c.value is not None and c.kind in ("observed", "statistical"):
            flag("missing_evidence", f"value {c.value} without evidence_ref")
        for d in _dates_in(c.text):
            if d[:7] > cutoff and c.kind != "limitation":
                flag("beyond_period", f"{d} is after the latest complete month {latest_month_end}")
        if not bad:
            rep.supported.append(i)
    rep.n_supported = len(rep.supported)

    prose = " ".join([answer.summary] + [c.text for c in answer.claims])
    cells = _numeric_cells(queries)
    claimed = [c.value for c in answer.claims if isinstance(c.value, (int, float))]
    all_cells_text = " ".join(str(v) for q in queries if q.ok for r in q.rows for v in r)
    q_nums = {p[0] for p in (_parse_num(t) for t in NUM.findall(question)) if p}
    for tok in NUM.findall(re.sub(r"\b20\d\d(?:-\d\d(?:-\d\d)?)?\b", " ", prose)):    # dates are checked above
        p = _parse_num(tok)
        if not p:
            continue
        v, dec = p
        if abs(v) <= 12 and dec == 0 and "%" not in tok:       # ranks / counts of things / month numbers
            continue
        if v in q_nums:
            continue
        if any(abs(v - x) <= tolerance(v, x) for x in claimed) or _supported_anywhere(v, cells, dec):
            continue
        rep.violations.append(Violation("unbacked_number", f"{tok.strip()} appears in no query result and no claim"))
    for ident in sorted(set(ID_RE.findall(prose))):
        if ident not in all_cells_text and ident not in question:
            rep.violations.append(Violation("invented_entity", f"{ident} was never returned by a query"))
    known = {t for t in visible} | {c for cols in visible.values() for c in cols} | metrics | {"bank"}
    for m in re.finditer(r"`([A-Za-z_][\w.]*)`|\bbank\.([A-Za-z_]\w*)", prose):
        name = (m.group(1) or m.group(2)).split(".")[-1]
        if name not in known:
            rep.violations.append(Violation("nonexistent_identifier", f"{name!r} is not a table, column or metric available here"))
    if re.search(r"\b(should|recommend|we advise|must)\b", prose, re.I) and not any(c.kind == "hypothesis" for c in answer.claims):
        rep.violations.append(Violation("unsupported_recommendation", "advice without a labelled hypothesis"))
    return rep
