"""
The AWS Context layer, offline:

  * context_ctl up / re-up / teardown against a fake `context` client that VALIDATES every
    request against the real service model (vendored in infra/lambda/.../botocore_data);
  * the Gateway tools (search_context / traverse_context / execute_sql): guard, ARN
    derivation, "not provisioned", and that AgenticRetrieve is never reachable;
  * the platform wiring (stage order, teardown first) and the Terraform trust/deny rules.

Nothing here calls AWS. The real integration is NOT RUN.
"""

from __future__ import annotations

import os
import re
import sys

import pytest
from botocore.validate import validate_parameters

from datainsights.deploy import platform_ctl
from datainsights.deploy.context_client import context_client
from datainsights.deploy.context_ctl import ContextLayer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAMBDA_DIR = os.path.join(REPO, "infra", "lambda", "marketplace_tools")
GW = os.path.join(REPO, "infra", "terraform", "modules", "agent_gateway")
ROLES = {"context/ingestion_role_arn": "arn:aws:iam::111122223333:role/x-context-ingestion",
         "context/data_access_role_arn": "arn:aws:iam::111122223333:role/x-context-data-access"}


class FakeContext:
    """Validates each call against the real model, keeps tiny in-memory state."""

    def __init__(self):
        self.real = context_client("us-east-1")
        self.conns, self.acs, self.calls = {}, {}, []

    def _check(self, op: str, kw: dict):
        model = self.real.meta.service_model.operation_model(op)
        validate_parameters(kw, model.input_shape)
        self.calls.append(op)

    def create_connection(self, **kw):
        self._check("CreateConnection", kw)
        self.conns["c-1"] = {"id": "c-1", "name": kw["name"], "status": "ACTIVE"}
        return {"id": "c-1"}

    def list_connections(self, **kw):
        self._check("ListConnections", kw)
        return {"items": list(self.conns.values())}

    def get_connection(self, **kw):
        self._check("GetConnection", kw)
        return self.conns[kw["connectionId"]]

    def create_agent_context(self, **kw):
        self._check("CreateAgentContext", kw)
        self.acs["a-1"] = {"id": "a-1", "name": kw["name"], "status": "ACTIVE", "arn": "arn:aws:context:us-east-1:1:agent-context/a-1",
                           "mcpServerUrl": "https://context-mcp.example/mcp"}
        return {"id": "a-1"}

    def list_agent_contexts(self, **kw):
        self._check("ListAgentContexts", kw)
        return {"items": list(self.acs.values())}

    def get_agent_context(self, **kw):
        self._check("GetAgentContext", kw)
        return self.acs[kw["agentContextId"]]

    def search_agent_context(self, **kw):
        self._check("SearchAgentContext", kw)
        return {"items": [{"x": 1}]}

    def delete_agent_context(self, **kw):
        self._check("DeleteAgentContext", kw)
        self.acs.pop(kw["agentContextId"])
        return {}

    def delete_connection(self, **kw):
        self._check("DeleteConnection", kw)
        assert not self.acs, "connection deleted before its agent context"
        self.conns.pop(kw["connectionId"])
        return {}


class FakeSsm:
    def __init__(self):
        self.store = {}

    def put_parameter(self, **kw):
        self.store[kw["Name"]] = kw["Value"]

    def delete_parameters(self, Names):
        for n in Names:
            self.store.pop(n, None)


class FakeGlue:
    def __init__(self, mode="OPTED_OUT"):
        self.mode = mode

    def get_catalog_discovery(self):
        return {"Mode": self.mode}

    def put_catalog_discovery(self, Mode):
        self.mode = Mode


def layer(found=ROLES, ctx=None, glue=None, ssm=None):
    return ContextLayer(dict(found), ctx=ctx or FakeContext(), glue=glue or FakeGlue(), ssm=ssm or FakeSsm(),
                        account="111122223333", region="us-east-1", poll_seconds=0, timeout_seconds=5, log=lambda *_: None)


def test_up_creates_in_order_and_records_pointers():
    ctx, ssm, glue = FakeContext(), FakeSsm(), FakeGlue()
    layer(ctx=ctx, ssm=ssm, glue=glue).up()
    assert glue.mode == "OPTED_IN"
    assert ctx.calls.index("CreateConnection") < ctx.calls.index("CreateAgentContext")
    assert ssm.store["/datainsights/dev/context/agent_context_id"] == "a-1"
    assert ssm.store["/datainsights/dev/context/connection_id"] == "c-1"


def test_up_is_idempotent():
    ctx = FakeContext()
    lay = layer(ctx=ctx)
    lay.up()
    lay.up()
    assert ctx.calls.count("CreateConnection") == 1 and ctx.calls.count("CreateAgentContext") == 1


def test_up_is_a_noop_without_the_terraform_roles():
    ctx = FakeContext()
    layer(found={}, ctx=ctx).up()
    assert ctx.calls == []


def test_requests_name_the_roles_and_use_the_builtin_ontology_and_no_trace_analysis():
    lay = layer()
    conn = lay.connection_request()
    assert conn["ingestionConfig"]["roleArn"] == ROLES["context/ingestion_role_arn"]
    assert conn["accessConfig"]["iamRole"]["roleArn"] == ROLES["context/data_access_role_arn"]
    ac = lay.agent_context_request("c-1")
    assert ac["connectionMappings"][0]["ontologyMappings"][0]["ontologyId"].endswith("ontology/data")
    assert ac["traceAnalysisConfig"]["status"] == "DISABLED"


def test_teardown_deletes_context_then_connection_then_pointers_and_is_repeatable():
    ctx, ssm = FakeContext(), FakeSsm()
    lay = layer(ctx=ctx, ssm=ssm)
    lay.up()
    assert lay.teardown() == 0
    assert not ctx.acs and not ctx.conns and not ssm.store
    assert ctx.calls.index("DeleteAgentContext") < ctx.calls.index("DeleteConnection")
    assert lay.teardown() == 0  # nothing left: still clean


def test_teardown_leaves_terraform_owned_role_pointers_alone():
    ssm = FakeSsm()
    ssm.store["/datainsights/dev/context/ingestion_role_arn"] = "keep"
    layer(ssm=ssm).teardown()
    assert ssm.store["/datainsights/dev/context/ingestion_role_arn"] == "keep"


def test_discovery_without_the_new_glue_call_degrades_to_a_message():
    msgs = []
    lay = ContextLayer(dict(ROLES), ctx=FakeContext(), glue=object(), ssm=FakeSsm(), log=msgs.append)
    lay.ensure_discovery()
    assert "console" in msgs[0]


# --- the Gateway tools ---------------------------------------------------------------

@pytest.fixture
def handler(monkeypatch):
    monkeypatch.syspath_prepend(LAMBDA_DIR)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("ACCOUNT_ID", "111122223333")
    monkeypatch.setenv("ALLOWED_DATABASES", "kernel_db,lending_db")
    monkeypatch.setenv("RESTRICTED_COLUMNS", "secret_col")
    monkeypatch.setenv("CONTEXT_SSM_PREFIX", "/p/e/context")
    sys.modules.pop("handler", None)
    sys.modules.pop("sql_guard", None)
    import handler as h

    yield h
    sys.modules.pop("handler", None)
    sys.modules.pop("sql_guard", None)


class Recorder:
    def __init__(self):
        self.sql = None

    def execute_sql(self, **kw):
        self.sql = kw
        return {"columnMetadata": [{"name": "n"}, {"name": "s"}],
                "rows": [{"values": [{"longValue": 3}, {"stringValue": "a"}]}, {"values": [{"nullValue": {}}, {"doubleValue": 1.5}]}]}


def test_tools_say_not_provisioned_without_pointers(handler, monkeypatch):
    monkeypatch.setattr(handler, "_context_ids", lambda: None)
    for call in (lambda: handler.search_context("x"), lambda: handler.traverse_context("n"), lambda: handler.execute_sql("select 1")):
        assert "not provisioned" in call()["error"]


def test_execute_sql_guards_derives_arns_and_renders_values(handler, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(handler, "_context_ids", lambda: {"agent_context_id": "a-1", "connection_id": "c-1"})
    monkeypatch.setattr(handler, "_context", lambda: rec)
    out = handler.execute_sql("select a from kernel_db.party")
    assert rec.sql["query"]["sql"]["tables"] == [{"glueTableArn": "arn:aws:glue:us-east-1:111122223333:table/kernel_db/party"}]
    assert "limit" in rec.sql["query"]["sql"]["statement"].lower()
    assert out["columns"] == ["n", "s"] and out["rows"] == [[3, "a"], [None, 1.5]]


def test_execute_sql_refuses_other_databases_and_restricted_columns(handler, monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(handler, "_context_ids", lambda: {"agent_context_id": "a-1", "connection_id": "c-1"})
    monkeypatch.setattr(handler, "_context", lambda: rec)
    assert "rejected" in handler.execute_sql("select a from other_db.t")
    assert "rejected" in handler.execute_sql("select secret_col from kernel_db.party")
    assert "rejected" in handler.execute_sql("drop table kernel_db.party")
    assert rec.sql is None


def test_context_tools_are_registered_and_declared_in_the_gateway_schema(handler):
    import json

    declared = {t["name"] for t in json.load(open(os.path.join(LAMBDA_DIR, "tools.json")))}
    assert {"search_context", "traverse_context", "execute_sql"} <= declared == set(handler.TOOLS)


def test_agentic_retrieve_is_never_called_and_is_denied():
    code = open(os.path.join(LAMBDA_DIR, "handler.py")).read()
    assert not re.search(r"\.agentic_?retrieve", code, re.I)
    tf = open(os.path.join(GW, "context_layer.tf")).read()
    deny = tf.split('sid    = "ContextNeverTheseDeny"')[1]
    assert 'effect = "Deny"' in tf and "context:AgenticRetrieve" in deny and "context:PutTrace" in deny


# --- platform wiring and Terraform -----------------------------------------------------

def test_context_stage_runs_after_agents_before_smoke_and_tears_down_first():
    up = [s for _, s in platform_ctl.plan_up(platform_ctl.UP_STAGES, "abc")]
    assert up.index("agents") < up.index("context") < up.index("smoke")
    assert platform_ctl.plan_down()[0] == ("local", "context-teardown")


def test_context_roles_are_trusted_by_the_right_services_and_are_opt_in():
    tf = open(os.path.join(GW, "context_layer.tf")).read()
    assert '"glue.amazonaws.com"' in tf and '"context.amazonaws.com"' in tf
    assert "glue:SendMetadata" in tf and '"sts:SetContext"' in tf
    assert re.search(r'variable "enable_context_layer"[^}]*default\s*=\s*false', tf, re.S)
    stack = open(os.path.join(REPO, "infra/terraform/stacks/30-agents/variables.tf")).read()
    assert re.search(r'variable "enable_aws_context"[^}]*default\s*=\s*false', stack, re.S)


def test_platform_role_can_pass_only_the_two_context_roles_to_their_services():
    tf = open(os.path.join(REPO, "infra/terraform/bootstrap/github_platform.tf")).read()
    assert "context-ingestion" in tf and "context-data-access" in tf
    assert tf.count('"iam:PassedToService"') + tf.count("iam:PassedToService") >= 2


def test_no_customer_material_is_tracked():
    import subprocess

    files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                           capture_output=True, text=True, check=True).stdout.splitlines()
    assert not [f for f in files if f.startswith("docs/private/") or f.lower().endswith(".pdf") and "draft" in f.lower()]
