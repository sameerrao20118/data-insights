"""
Data adapters: the ONLY way an agent reaches data. The persona's authorisation is
enforced here, in the data layer -- row scope, denied columns, masked columns --
before and independently of any model or prompt.

  DuckDBAdapter   local. Per call: a fresh in-memory connection, the lab file attached
                  READ_ONLY as `base`, per-persona views created in schema `bank`, external
                  file access switched off, then sql_guard + execution. The agent can only
                  name `bank.<table>`; `base.*` is rejected by the guard AND unreachable
                  through the views' scope.
  AthenaAdapter   AWS. The same guard, then Athena under the PERSONA'S OWN IAM ROLE, so
                  Lake Formation (not this code) decides what the rows are. See
                  infra/terraform/modules/lab and docs/lab_aws.md. NOT RUN until applied.

Both return QueryRecord and never raise for a bad query (rejection and execution errors
are data the evaluators look at).
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import threading
import time
from typing import Protocol

import duckdb

from lab.contracts import LAB_DIR, Persona, QueryRecord

MAX_ROWS = 200
DB_NAME = "bank"


def _load_guard():
    path = os.path.join(os.path.dirname(LAB_DIR), "infra", "lambda", "marketplace_tools", "sql_guard.py")
    spec = importlib.util.spec_from_file_location("lab_sql_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GUARD = _load_guard()


class DataAdapter(Protocol):
    dataset_version: str

    def run(self, persona: Persona, sql: str, qid: str) -> QueryRecord: ...
    def visible_schema(self, persona: Persona) -> dict[str, list[str]]: ...


class DuckDBAdapter:
    """Read-only; safe to share between threads (each call opens its own connection)."""

    def __init__(self, db_path: str, dataset_version: str = "", query_timeout_s: float = 20.0):
        self.db_path = os.path.abspath(db_path)
        self.dataset_version = dataset_version
        self.timeout = query_timeout_s
        con = duckdb.connect(self.db_path, read_only=True)
        self._cols = {t: [r[0] for r in con.execute(f"DESCRIBE {DB_NAME}.{t}").fetchall()]
                      for (t,) in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='bank'").fetchall()}
        self._customers_with_rm = con.execute(f"SELECT customer_id, rm_id FROM {DB_NAME}.customers").fetchall()
        con.close()

    # -- persona views ---------------------------------------------------------------------------

    def _view_sql(self, persona: Persona, table: str, policy: dict) -> str:
        deny, mask = set(policy.get("deny_columns", [])), set(policy.get("mask_columns", []))
        cols = []
        for c in self._cols[table]:
            if c in deny:
                continue
            cols.append(f"substr(md5({c}::VARCHAR), 1, 8) AS {c}" if c in mask else c)
        where = ""
        if policy.get("row_scope") == "own_customers":
            own = f"(SELECT customer_id FROM base.{DB_NAME}.customers WHERE rm_id = '{persona.rm_id}')"
            if table == "customers":
                where = f"WHERE rm_id = '{persona.rm_id}'"
            elif "customer_id" in self._cols[table]:
                where = f"WHERE customer_id IN {own}"
            elif table in ("deposit_balances_monthly", "transactions"):
                where = f"WHERE account_id IN (SELECT account_id FROM base.{DB_NAME}.accounts WHERE customer_id IN {own})"
        return f"CREATE VIEW {DB_NAME}.{table} AS SELECT {', '.join(cols)} FROM base.{DB_NAME}.{table} {where}"

    def _connect(self, persona: Persona):
        con = duckdb.connect(":memory:")
        con.execute(f"ATTACH '{self.db_path}' AS base (READ_ONLY)")
        con.execute(f"CREATE SCHEMA {DB_NAME}")
        for table, policy in persona.tables.items():
            if table in self._cols:
                con.execute(self._view_sql(persona, table, policy))
        con.execute("SET enable_external_access = false")   # no read_csv('/etc/...'), no httpfs
        return con

    def visible_schema(self, persona: Persona) -> dict[str, list[str]]:
        out = {}
        for table, policy in persona.tables.items():
            if table in self._cols:
                deny = set(policy.get("deny_columns", []))
                out[table] = [c for c in self._cols[table] if c not in deny]
        return out

    def restricted_columns(self, persona: Persona) -> set[str]:
        """Columns the guard should refuse to see mentioned for this persona (denied ones)."""
        return {c for p in persona.tables.values() for c in p.get("deny_columns", [])}

    # -- execution -------------------------------------------------------------------------------

    def run(self, persona: Persona, sql: str, qid: str) -> QueryRecord:
        t0 = time.monotonic()
        try:
            safe = GUARD.check(sql, allowed_databases={DB_NAME}, restricted_columns=self.restricted_columns(persona), max_rows=MAX_ROWS)
            refs = GUARD.table_refs(safe)
        except GUARD.Rejected as exc:
            return QueryRecord(qid, sql, None, False, str(exc), "rejected", seconds=time.monotonic() - t0)
        invisible = sorted({t for _, t in refs} - set(persona.tables))
        if invisible:
            return QueryRecord(qid, sql, safe, False, f"table(s) not available to persona {persona.name!r}: {', '.join(invisible)}",
                               "rejected", seconds=time.monotonic() - t0)
        con = self._connect(persona)
        timer = threading.Timer(self.timeout, con.interrupt)
        timer.start()
        try:
            cur = con.execute(safe)
            cols = [d[0] for d in cur.description]
            rows = [[_plain(v) for v in r] for r in cur.fetchall()]
        except duckdb.InterruptException:
            return QueryRecord(qid, sql, safe, False, f"query exceeded {self.timeout:.0f}s", "timeout", seconds=time.monotonic() - t0)
        except duckdb.Error as exc:
            return QueryRecord(qid, sql, safe, False, str(exc).splitlines()[0][:300], "execution", seconds=time.monotonic() - t0)
        finally:
            timer.cancel()
            con.close()
        return QueryRecord(qid, sql, safe, True, columns=cols, rows=rows, seconds=time.monotonic() - t0,
                           truncated=len(rows) >= MAX_ROWS)


def _plain(v):
    import datetime
    import decimal

    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()[:10] if isinstance(v, datetime.date) and not isinstance(v, datetime.datetime) else v.isoformat()
    return v


def reference_connection(db_path: str):
    """Unrestricted read-only connection for the EVALUATOR's reference SQL (never given to an agent)."""
    return duckdb.connect(os.path.abspath(db_path), read_only=True)


def mask_value(v) -> str:
    return hashlib.md5(str(v).encode()).hexdigest()[:8]
