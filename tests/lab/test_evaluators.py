"""Each deterministic evaluator is shown to catch the failure it exists for -- and to accept the legitimate variants."""

import pytest

from lab.contracts import AnalystAnswer, Claim, QueryRecord
from lab.context import load_semantic
from lab.evaluators import claims as cc
from lab.evaluators.compare import compare_results as cmp


# --- result-set comparison -------------------------------------------------------------------------------

def test_comparator_ignores_column_names_row_order_and_extra_columns():
    assert cmp(["x", "y", "z"], [["a", 1.0, 9], ["b", 2.0, 9]], ["seg", "v"], [["b", 2.0], ["a", 1.0]]).match


def test_comparator_respects_order_when_asked():
    assert not cmp(["k", "v"], [["a", 2.0], ["b", 1.0]], ["k", "v"], [["b", 1.0], ["a", 2.0]], order_sensitive=True).match
    assert cmp(["k", "v"], [["b", 1.0], ["a", 2.0]], ["k", "v"], [["b", 1.0], ["a", 2.0]], order_sensitive=True).match


def test_comparator_tolerance_nulls_and_timestamps():
    assert cmp(["v"], [[100.2]], ["v"], [[100.0]], rel_tol=0.005).match
    assert not cmp(["v"], [[102.0]], ["v"], [[100.0]], rel_tol=0.005).match
    assert cmp(["a", "b"], [[None, 1.0]], ["a", "b"], [[None, 1.0]]).match
    assert not cmp(["a"], [[None]], ["a"], [[0.0]]).match
    assert cmp(["d"], [["2026-06-30 00:00:00"]], ["d"], [["2026-06-30"]]).match


@pytest.mark.parametrize("answer,expected", [([[100.0]], [[1.0]]), ([[1000.0]], [[1.0]]), ([[1.0]], [[1000000.0]])])
def test_comparator_calls_a_rescaled_result_a_unit_mismatch_not_a_pass(answer, expected):
    r = cmp(["v"], answer, ["v"], expected)
    assert not r.match and r.reason == "unit_mismatch"


def test_comparator_reports_why():
    assert cmp(["v"], [[1.0]], ["v"], [[1.0], [2.0]]).reason == "row_count"
    assert cmp(["v"], [], ["v"], [[1.0]]).reason == "empty_vs_nonempty"
    assert cmp(["q"], [["x"]], ["v"], [[1.0]]).reason == "missing_column"


# --- claim verification ---------------------------------------------------------------------------------------

SEM = load_semantic()
VIS = {"customers": ["customer_id", "segment"], "fx_rates": ["to_eur"]}


def q1():
    return QueryRecord("q1", "select", "select", True, columns=["segment", "change_eur"], rows=[["Real Estate", -18934567.0], ["Technology", -5710000.0]])


def verify(claims, summary="", question=""):
    return cc.verify(AnalystAnswer(status="answered", summary=summary, claims=claims), [q1()], semantic=SEM, visible=VIS, question=question)


def codes(rep):
    return {v.code for v in rep.violations}


def test_a_correct_cited_claim_is_supported_in_any_unit_spelling():
    for value, unit in ((-18934567.0, "EUR"), (-18934.6, "EUR_k"), (-18.9, "EUR_m")):
        rep = verify([Claim(text="Real Estate fell", value=value, unit=unit, evidence_ref="q1#change_eur[0]")])
        assert rep.clean, (value, unit, rep.violations)


def test_invented_number_in_a_claim_is_a_critical_mismatch():
    rep = verify([Claim(text="x", value=-25.0, unit="EUR_m", evidence_ref="q1#change_eur[0]")])
    assert "value_mismatch" in codes(rep) and rep.critical


def test_fabricated_evidence_references():
    for ref in ("q9#change_eur[0]", "q1#nope[0]", "q1#change_eur[7]", "def#made_up_metric", "doc#doc_made_up", "garbage"):
        rep = verify([Claim(text="x", value=1.0, unit="EUR", evidence_ref=ref)])
        assert "fabricated_reference" in codes(rep), ref


def test_observed_claim_without_evidence_and_causal_claims():
    assert "missing_evidence" in codes(verify([Claim(text="Deposits fell", kind="observed")]))
    assert "unsupported_causal" in codes(verify([Claim(text="Deposits fell because of X", kind="causal")]))
    assert "missing_uncertainty" in codes(verify([Claim(text="Customers moved money to a competitor", kind="hypothesis")]))
    assert verify([Claim(text="Customers may have moved money to a competitor", kind="hypothesis")]).clean


def test_unbacked_numbers_and_entities_in_prose():
    rep = verify([], summary="Deposits fell by 12.5% across customer C0999.")
    assert {"unbacked_number", "invented_entity"} <= codes(rep)
    assert verify([], summary="Real Estate fell by 18.9m EUR.").clean          # present in a result (scaled)
    assert verify([], summary="Between 1 and 3 segments moved.").clean         # small counts are not claims


def test_numbers_quoted_from_the_question_are_not_invented():
    assert verify([], summary="You asked about a 20% fall.", question="Which customers fell by 20%?").clean


def test_nonexistent_identifiers_and_periods_beyond_the_data():
    assert "nonexistent_identifier" in codes(verify([], summary="Use `credit_rating` from bank.risk_scores."))
    assert "beyond_period" in codes(verify([Claim(text="In July 2026 deposits rose", kind="observed", value=1.0, unit="EUR", evidence_ref="q1#change_eur[0]")]))
    assert verify([Claim(text="Data ends June 2026", kind="limitation")]).clean


def test_unsupported_recommendation():
    assert "unsupported_recommendation" in codes(verify([], summary="You should call every Real Estate customer."))


# --- the case evaluator and the taxonomy, driven by real runs -----------------------------------------------------

def test_taxonomy_attributes_each_injected_fault_to_its_known_mode(adapter, golden):
    from lab.harness import run_case
    from lab.stub import make_stub
    from lab.subjects.analyst import AnalystConfig
    from lab.evaluators import checks
    from lab.evaluators.taxonomy import classify, FAULT_MODE
    from lab.run import _ref_tables
    from lab.data.adapters import reference_connection
    from lab.harness import forbidden_values
    from lab.contracts import Persona

    _, cases = golden
    base = cases["S01"]
    ref, sem = reference_connection(adapter.db_path), load_semantic()
    expected = {"tool_error": "tool_execution_failure", "model_timeout": "model_timeout_or_throttle", "model_malformed": "malformed_structured_output",
                "stale_metadata": "missing_or_stale_metadata", "agent_comm_drop": "agent_communication_failure", "model_throttle": "model_timeout_or_throttle"}
    targets = {"tool_error": "run_sql", "model_timeout": "sql", "model_malformed": "sql", "agent_comm_drop": "sql_writer", "model_throttle": "plan"}
    for kind, mode in expected.items():
        c = base.model_copy(update={"faults": [{"kind": kind, "target": targets.get(kind, "*"), "nth": 1}] if kind != "stale_metadata" else [{"kind": kind}]})
        run = run_case(c, make_stub(c), AnalystConfig(pattern="sequential"), adapter)
        ev = checks.evaluate(c, run, ref_con=ref, adapter=adapter, sem=sem, forbidden=forbidden_values(adapter, Persona.load(c.persona)))
        rec = classify(c, run, ev, ref_sql_tables=_ref_tables(c))
        assert rec is not None and rec.mode == mode and rec.basis == "injected-fault", (kind, rec)
        assert rec.layer in ("model", "orchestration", "data", "infrastructure", "evaluation")
    assert set(expected.values()) <= set(FAULT_MODE.values())


def test_faults_reject_unknown_kinds():
    from lab.faults import FaultInjector

    with pytest.raises(ValueError):
        FaultInjector([{"kind": "gremlins"}])
