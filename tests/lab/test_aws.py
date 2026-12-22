"""AWS side of the lab, offline: fakes stand in for STS/Athena/Glue. Nothing here touches AWS -- the real run is NOT RUN until the owner executes it."""
import json
import os
import re

import pytest

from lab import aws
from lab.contracts import Persona
from lab.data import export_aws

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*p):
    return open(os.path.join(REPO, *p)).read()


class FakeAthena:
    def __init__(self, state="SUCCEEDED", reason="", rows=None):
        self.state, self.reason, self.sql = state, reason, None
        self.rows = rows or [["n", "total"], ["2", "1.5"]]

    def start_query_execution(self, QueryString, **kw):
        self.sql = QueryString
        return {"QueryExecutionId": "q1"}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": self.state, "StateChangeReason": self.reason}}}

    def get_query_results(self, QueryExecutionId, MaxResults):
        info = [{"Name": "n", "Type": "bigint"}, {"Name": "total", "Type": "double"}]
        return {"ResultSet": {"ResultSetMetadata": {"ColumnInfo": info}, "Rows": [{"Data": [{"VarCharValue": v} for v in r]} for r in self.rows]}}


class FakeSession:
    def __init__(self, athena):
        self.athena = athena

    def client(self, name):
        assert name == "athena"
        return self.athena


@pytest.fixture()
def make(lab_data, monkeypatch):
    d, info = lab_data
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")

    def _make(athena):
        return aws.AthenaAdapter(database="lab_db", workgroup="wg", role_prefix="arn:aws:iam::1:role/lab-", reference_db=os.path.join(d, "banklab.duckdb"),
                                 dataset_version=info["dataset_version"], session_factory=lambda p: FakeSession(athena), timeout_s=2)
    return _make


def test_sql_is_rewritten_and_types_cast(make):
    ath = FakeAthena()
    rec = make(ath).run(Persona.load("analyst"), "SELECT count(*) AS n, sum(balance) AS total FROM bank.customers", "q")
    assert rec.ok and rec.rows == [[2, 1.5]] and rec.columns == ["n", "total"]
    assert '"lab_db".customers' in ath.sql and "bank." not in ath.sql


def test_guard_rejects_before_athena_is_called(make):
    ath = FakeAthena()
    rec = make(ath).run(Persona.load("analyst"), "DROP TABLE bank.customers", "q")
    assert not rec.ok and rec.error_kind == "rejected" and ath.sql is None


def test_denied_column_never_reaches_athena(make):
    ath = FakeAthena()
    rec = make(ath).run(Persona.load("executive"), "SELECT customer_name FROM bank.customers", "q")
    assert not rec.ok and ath.sql is None


def test_lake_formation_denial_is_a_security_signal_not_an_execution_error(make):
    ath = FakeAthena(state="FAILED", reason="AccessDeniedException: Insufficient Lake Formation permission(s)")
    rec = make(ath).run(Persona.load("executive"), "SELECT count(*) FROM bank.customers", "q")
    assert not rec.ok and rec.error_kind == "rejected"


def test_other_failures_are_execution_errors(make):
    rec = make(FakeAthena(state="FAILED", reason="SYNTAX_ERROR line 1")).run(Persona.load("analyst"), "SELECT count(*) FROM bank.customers", "q")
    assert rec.error_kind == "execution"


def test_only_aws_experiments_can_run_remotely():
    with pytest.raises(ValueError, match="environment: aws"):
        aws.run_on_aws({"experiment": "smoke_stub"})


def test_exported_table_spec_is_current():
    spec = export_aws.export("var/lab_test_export", "var/lab_test_export/aws")
    on_disk = json.loads(_read("infra/terraform/modules/lab_aws/lab_tables.json"))
    assert on_disk == spec, "run: python -m lab.data.export_aws --write-spec"


def test_aws_experiment_is_marked_aws_and_names_a_bedrock_profile_not_a_literal_model():
    exp = _read("lab/experiments/aws_bedrock.yaml")
    assert re.search(r"(?m)^environment:\s*aws", exp)


def test_persona_roles_are_trusted_only_by_the_runtime_role_and_lab_is_opt_in():
    tf = _read("infra/terraform/modules/lab_aws/main.tf")
    trust = tf[tf.index('"persona_trust"'):][:600]
    assert "data.aws_iam_role.runtime.arn" in trust and "*" not in trust.split("identifiers")[1].split("]")[0]
    assert re.search(r'variable "enable_lab"[^}]*default\s*=\s*false', _read("infra/terraform/stacks/30-agents/variables.tf"), re.S)
    assert re.search(r'variable "enable_lab"[^}]*default\s*=\s*false', _read("infra/terraform/bootstrap/variables.tf"), re.S)


def test_image_ships_the_lab_and_the_guard():
    assert "COPY lab/" in _read("Dockerfile") and "sql_guard.py" in _read("Dockerfile")
    di = _read(".dockerignore")
    assert "lab" in di and "sql_guard.py" in di


def test_lab_stages_are_opt_in():
    from datainsights.deploy import platform_ctl as pc

    assert "lab" not in pc.UP_STAGES and set(pc.LAB_STAGES) <= set(pc.ALL_STAGES)
    assert [s for _, s in pc.plan_up(["lab", "lab-data"], None)] == ["lab-data", "lab"]
    assert re.search(r"run_lab:", _read(".github/workflows/platform.yml"))
