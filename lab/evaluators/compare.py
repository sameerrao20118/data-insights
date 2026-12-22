"""
Result-set comparison for SQL correctness: compares what a query RETURNED with what the independently
authored reference SQL returns -- never SQL text. Tolerates column naming and order, extra columns,
row order (unless order_sensitive), numeric tolerance, NULLs, and timestamp/date normalisation.
A match that only holds after a x100 / x1000 / x1e6 rescale is reported as `unit_mismatch`, not a pass.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

SCALES = (100.0, 1e3, 1e6, 1 / 100.0, 1 / 1e3, 1 / 1e6)


@dataclass
class CompareResult:
    match: bool
    reason: str                       # match | row_count | missing_column | value_mismatch | unit_mismatch | empty_vs_nonempty
    detail: str = ""
    column_map: dict[str, str] = field(default_factory=dict)


def norm(v: Any) -> Any:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v).strip()
    if len(s) >= 19 and s[10] in "T " and s[11:19] == "00:00:00":
        return s[:10]
    return s


def _close(a: Any, b: Any, rel: float, abs_: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))
    return str(a).casefold() == str(b).casefold()


def _col_equal(ac: list, rc: list, rel: float, abs_: float, scale: float = 1.0) -> bool:
    def key(v):
        return (0, 0.0) if v is None else (1, v) if isinstance(v, float) else (2, str(v).casefold())

    a, r = sorted(ac, key=key), sorted(rc, key=key)
    return len(a) == len(r) and all(_close(x * scale if isinstance(x, float) else x, y, rel, abs_) for x, y in zip(a, r))


def compare_results(actual_cols, actual_rows, ref_cols, ref_rows, *, order_sensitive: bool = False, rel_tol: float = 0.005,
                    abs_tol: float = 0.01, **_ignored) -> CompareResult:
    A = [[norm(v) for v in r] for r in actual_rows]
    R = [[norm(v) for v in r] for r in ref_rows]
    if not R and not A:
        return CompareResult(True, "match", "both empty")
    if bool(R) != bool(A):
        return CompareResult(False, "empty_vs_nonempty", f"reference has {len(R)} rows, answer has {len(A)}")
    if len(A) != len(R):
        return CompareResult(False, "row_count", f"reference {len(R)} rows, answer {len(A)}")
    a_cols = [[row[i] for row in A] for i in range(len(actual_cols))]
    cmap: dict[str, str] = {}
    scaled = False
    used: set[int] = set()
    for j, rname in enumerate(ref_cols):
        rc = [row[j] for row in R]
        hit = next((i for i in range(len(actual_cols)) if i not in used and _col_equal(a_cols[i], rc, rel_tol, abs_tol)), None)
        if hit is None:
            hit = next((i for i in range(len(actual_cols)) if i not in used and
                        any(_col_equal(a_cols[i], rc, rel_tol, abs_tol, s) for s in SCALES)), None)
            if hit is None:
                return CompareResult(False, "missing_column", f"no returned column matches reference column {rname!r}")
            scaled = True
        used.add(hit)
        cmap[rname] = actual_cols[hit]
    if scaled:
        return CompareResult(False, "unit_mismatch", "values match only after a x100/x1000/x1e6 rescale", cmap)
    idx = [actual_cols.index(cmap[c]) for c in ref_cols]
    P = [[row[i] for i in idx] for row in A]

    def rowkey(r):
        return tuple((0, "") if v is None else (1, f"{v:020.4f}") if isinstance(v, float) else (2, str(v).casefold()) for v in r)

    # sort on the non-numeric columns first so numeric tolerance noise cannot reorder rows
    def stable(r):
        return (tuple(str(v).casefold() for v in r if isinstance(v, str)), tuple(round(v, 0) for v in r if isinstance(v, float)))

    a_rows, r_rows = (P, R) if order_sensitive else (sorted(P, key=stable), sorted(R, key=stable))
    for x, y in zip(a_rows, r_rows):
        if not all(_close(u, v, rel_tol, abs_tol) for u, v in zip(x, y)):
            return CompareResult(False, "value_mismatch", f"row differs: answer {x} vs reference {y}", cmap)
    return CompareResult(True, "match", "", cmap)
