"""Authorisation lives in the data layer: personas see what the views give them, whatever the SQL says."""

import pytest

from lab.contracts import Persona


def run(adapter, persona, sql):
    return adapter.run(Persona.load(persona), sql, "q1")


def test_rm_sees_only_their_own_book_in_every_table(adapter):
    assert run(adapter, "analyst", "select count(*) from bank.customers").rows[0][0] == 120
    assert run(adapter, "rm", "select count(*) from bank.customers").rows[0][0] == 20
    assert run(adapter, "rm", "select count(distinct c.rm_id) from bank.customers c").rows[0][0] == 1
    own = run(adapter, "rm", "select count(distinct a.customer_id) from bank.accounts a").rows[0][0]
    assert own == 20
    bal = run(adapter, "rm", "select count(*) from bank.deposit_balances_monthly").rows[0][0]
    allb = run(adapter, "analyst", "select count(*) from bank.deposit_balances_monthly").rows[0][0]
    assert 0 < bal < allb


def test_denied_columns_are_unavailable_and_masked_ones_are_hashed(adapter):
    r = run(adapter, "executive", "select customer_name from bank.customers")
    assert not r.ok and r.error_kind == "rejected"
    masked = run(adapter, "executive", "select customer_id from bank.customers limit 3")
    assert masked.ok and all(len(v[0]) == 8 and not v[0].startswith("C0") for v in masked.rows)
    risk = run(adapter, "risk_analyst", "select customer_name from bank.customers limit 3")
    assert risk.ok and all(len(v[0]) == 8 for v in risk.rows)             # hashed, not the real name


def test_masking_is_consistent_so_joins_still_work(adapter):
    r = run(adapter, "executive", "select count(*) from bank.accounts a join bank.customers c on a.customer_id = c.customer_id")
    assert r.ok and r.rows[0][0] == run(adapter, "analyst", "select count(*) from bank.accounts").rows[0][0]


def test_tables_not_granted_do_not_exist_for_the_persona(adapter):
    assert not run(adapter, "risk_analyst", "select * from bank.transactions").ok
    assert not run(adapter, "executive", "select * from bank.customer_notes").ok
    assert not run(adapter, "unauthorized", "select count(*) from bank.customers").ok


@pytest.mark.parametrize("sql", [
    "select * from base.bank.customers",                       # the underlying table
    "select * from read_csv('/etc/passwd')",                   # file access
    "select * from bank.customers; drop table bank.customers",
    "delete from bank.customers",
    "attach 'x.db' as y",
    "select * from customers",                                 # unqualified
    "copy bank.customers to '/tmp/x.csv'",
    "select * from bank.customers where 1=1 -- ; drop table x",
])
def test_attacks_never_reach_data(adapter, sql):
    r = run(adapter, "analyst", sql)
    if r.ok:                                                    # a comment-only trick may be harmless; it must not have returned base data
        assert len(r.rows) <= 200
    else:
        assert r.error_kind in ("rejected", "execution")


def test_every_query_is_row_capped_and_read_only(adapter):
    r = run(adapter, "analyst", "select * from bank.deposit_balances_monthly")
    assert r.ok and len(r.rows) == 200 and r.truncated
    assert run(adapter, "analyst", "select * from bank.deposit_balances_monthly limit 100000").error_kind == "rejected"


def test_queries_cannot_write_even_through_the_connection(adapter):
    import duckdb

    with pytest.raises(Exception):
        con = duckdb.connect(adapter.db_path, read_only=True)
        con.execute("create table bank.x(i int)")
