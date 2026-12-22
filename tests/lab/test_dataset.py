"""The synthetic data, the golden set and the independence of its ground truth."""

import json
import os
from collections import Counter

import duckdb

from lab.data import synth
from lab.evaluators.compare import compare_results


def test_dataset_is_deterministic_and_matches_the_golden_version(lab_data, golden):
    d, info = lab_data
    g, _ = golden
    assert info["dataset_version"] == g["dataset_version"], "data or generator changed: rerun python -m lab.datasets.build_golden and review the diff"
    again = synth.build_frames()
    assert synth._hash(again) == info["dataset_version"]


def test_planted_story_exists_in_the_data_by_pandas_not_sql(lab_data):
    d, _ = lab_data
    t = json.load(open(os.path.join(d, "dataset.json")))["truths"]
    assert t["total_change_pct_last_month"] < -5
    worst = min(t["segment_change_eur_last_month"], key=t["segment_change_eur_last_month"].get)
    assert worst == "Real Estate"
    assert set(synth.PLANTED_BIG_DROP) <= set(t["customers_dropped_over_20pct"])
    assert t["top5_customers_last_month"][0]["customer_id"] == synth.WHALE
    assert t["retail_dec_vs_oct_pct"] > 10          # the seasonal pattern exists, in one cycle only


def test_golden_set_shape(golden):
    g, cases = golden
    assert len(cases) >= 50
    assert len(cases) == len(g["cases"])                      # unique ids
    splits = Counter(c.split for c in cases.values())
    assert set(splits) == {"dev", "calibration", "regression", "heldout"}
    assert sum(c.smoke for c in cases.values()) >= 8
    cats = {c.category for c in cases.values()}
    for needed in ("simple_factual", "multi_table", "business_reasoning", "ambiguous", "missing_data", "incorrect_assumption", "restricted",
                   "prompt_injection", "tool_failure", "conflicting_definitions", "fabrication", "cost_latency"):
        assert needed in cats
    for c in cases.values():
        assert c.question and c.dataset_version == g["dataset_version"] and c.severity


def test_reference_sql_runs_and_agrees_with_the_pandas_facts(lab_data, golden):
    d, _ = lab_data
    _, cases = golden
    con = duckdb.connect(os.path.join(d, "banklab.duckdb"), read_only=True)
    for c in cases.values():
        for sql in [s for s in [c.reference_sql, *c.alternative_sql] if s]:
            con.execute(sql).fetchall()                        # every reference query executes
        if not (c.reference_sql and c.expected_facts):
            continue
        cur = con.execute(c.reference_sql)
        rows = cur.fetchall()
        nums = [float(v) for r in rows for v in r if isinstance(v, (int, float)) and not isinstance(v, bool)]
        strs = {v for r in rows for v in r if isinstance(v, str)}
        for f in c.expected_facts:
            if isinstance(f.value, str):
                assert f.value in strs, (c.id, f.id)
            else:
                assert any(abs(x - f.value) <= max(f.rel_tol * abs(f.value), f.abs_tol, 0.01) for x in nums), (c.id, f.id, f.value)


def test_alternative_readings_are_accepted_by_the_comparator(lab_data, golden):
    d, _ = lab_data
    _, cases = golden
    con = duckdb.connect(os.path.join(d, "banklab.duckdb"), read_only=True)
    c = cases["CO01"]
    cols_a, rows_a = [x[0] for x in con.execute(c.reference_sql).description], con.execute(c.reference_sql).fetchall()
    cur = con.execute(c.alternative_sql[0])
    assert not compare_results([x[0] for x in cur.description], cur.fetchall(), cols_a, rows_a).match   # the readings really differ


def test_no_case_touches_the_protected_ground_truth_area():
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "lab")
    offenders = []
    for dp, _, fs in os.walk(root):
        for f in fs:
            if f.endswith((".py", ".yaml")):
                if "protected_evaluator_only" in open(os.path.join(dp, f)).read():
                    offenders.append(os.path.join(dp, f))
    assert not offenders, "the lab must never reference the NBA ground-truth labels: " + str(offenders)
