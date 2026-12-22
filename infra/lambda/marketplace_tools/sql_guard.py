"""
Deterministic guard for SQL an agent wants to run on the marketplace.
Runs BEFORE Athena sees anything; a query that fails a rule is never sent.

Rules (deny by default):
  * exactly one statement, and it is a SELECT (optionally WITH ... SELECT);
  * no DDL / DML / admin keyword anywhere (INSERT, CREATE, UNLOAD, ...);
  * every table is written database.table and the database is one the
    caller may read; CTE names are the only unqualified names allowed;
  * no restricted column is mentioned (Lake Formation excludes them too --
    this gives the caller a clear error instead of an access-denied);
  * a LIMIT is enforced (appended if missing, capped if too large).

Standard library only (it ships inside the Lambda zip). Deliberately
conservative: it rejects some valid SQL rather than accept unsafe SQL.
"""

from __future__ import annotations

import re

FORBIDDEN = {"insert", "update", "delete", "merge", "create", "drop", "alter", "grant", "revoke", "unload",
             "call", "msck", "repair", "truncate", "vacuum", "optimize", "prepare", "execute", "deallocate",
             "show", "describe", "explain", "use", "set", "reset", "commit", "rollback", "start"}

_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_STRING = re.compile(r"'(?:[^']|'')*'")
_IDENT = r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_]*)'
_TABLE_REF = re.compile(rf"\b(?:from|join)\s+({_IDENT}(?:\s*\.\s*{_IDENT})?)", re.I)
_CTE = re.compile(rf"(?:\bwith|,)\s*({_IDENT})\s+as\s*\(", re.I)
_LIMIT = re.compile(r"\blimit\s+(\d+)\s*$", re.I)


class Rejected(ValueError):
    pass


def _norm(ident: str) -> str:
    return ident.strip().strip('"').lower()


def check(sql: str, *, allowed_databases: set[str], restricted_columns: set[str] = frozenset(),
          max_rows: int = 100, allow_any_database: bool = False) -> str:
    """Return the SQL to run (LIMIT enforced) or raise Rejected.

    allow_any_database is for an operator trying things from a laptop
    (context_ctl sql): Lake Formation still decides what is readable."""
    body = _COMMENT.sub(" ", sql).strip().rstrip(";").strip()
    if not body:
        raise Rejected("empty query")
    scan = _STRING.sub("''", body)  # keywords inside string literals do not count
    if ";" in scan:
        raise Rejected("one statement only")
    words = re.findall(r"[A-Za-z_]+", scan.lower())
    if not words or words[0] not in ("select", "with"):
        raise Rejected("only SELECT queries are allowed")
    bad = sorted(FORBIDDEN & set(words))
    if bad:
        raise Rejected(f"keyword(s) not allowed: {', '.join(bad)}")
    hits = sorted(c for c in {c.lower() for c in restricted_columns} if re.search(rf"\b{re.escape(c)}\b", scan.lower()))
    if hits:
        raise Rejected(f"restricted column(s): {', '.join(hits)}")

    ctes = {_norm(m) for m in _CTE.findall(scan)}
    allowed = {d.lower() for d in allowed_databases}
    for ref in _TABLE_REF.findall(scan):
        parts = [_norm(p) for p in ref.split(".")]
        if len(parts) == 1:
            if parts[0] not in ctes:
                raise Rejected(f"table {parts[0]!r} must be written database.table")
            continue
        if not allow_any_database and parts[0] not in allowed:
            raise Rejected(f"database {parts[0]!r} is not one you may read (allowed: {', '.join(sorted(allowed))})")

    m = _LIMIT.search(scan)
    if m:
        if int(m.group(1)) > max_rows:
            raise Rejected(f"LIMIT {m.group(1)} is above the maximum of {max_rows}")
        return body
    return f"{body}\nLIMIT {max_rows}"


def table_refs(sql: str) -> list[tuple[str, str]]:
    """The (database, table) pairs a checked query reads, in order, without repeats.

    AWS Context's ExecuteSql wants every table by its full Glue ARN, so the
    caller derives the ARNs from this; CTE names are not tables."""
    scan = _STRING.sub("''", _COMMENT.sub(" ", sql))
    ctes = {_norm(m) for m in _CTE.findall(scan)}
    out: list[tuple[str, str]] = []
    for ref in _TABLE_REF.findall(scan):
        parts = [_norm(p) for p in ref.split(".")]
        if len(parts) == 2 and tuple(parts) not in out:
            out.append((parts[0], parts[1]))
        elif len(parts) == 1 and parts[0] not in ctes:
            raise Rejected(f"table {parts[0]!r} must be written database.table")
    return out
