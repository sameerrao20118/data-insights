"""
The one-click AWS platform and the SMUS data marketplace, offline:

  * the semantic layer -> business catalog compiler (catalog_spec.py):
    current, generic, relationships derived, restricted columns enforced;
  * marketplace.py's publish / subscribe / teardown against a fake DataZone
    client that VALIDATES every request against the real boto3 DataZone
    model -- a misspelt parameter fails here, not on AWS;
  * platform_ctl.py's ordering and hcp.py's HCP Terraform API calls;
  * the Gateway Lambda: sql_guard and the tool routing.

Nothing here calls AWS or HCP Terraform.
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest
import yaml

from datainsights.deploy import catalog_spec, platform_ctl
from datainsights.deploy.hcp import Hcp, HcpError
from datainsights.deploy.marketplace import Marketplace

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAMBDA_DIR = os.path.join(REPO, "infra", "lambda", "marketplace_tools")
SPEC = catalog_spec.compile_spec()


# --- the compiler ------------------------------------------------------------------

def test_committed_catalog_spec_is_current():
    with open(catalog_spec.DEFAULT_OUT) as f:
        assert f.read() == catalog_spec.render(), "run: python -m datainsights.deploy.catalog_spec"


def test_every_contract_table_is_an_asset_with_readme_forms_and_terms():
    lake = json.load(open(os.path.join(REPO, "infra/terraform/stacks/20-data-mesh/lake_tables.json")))
    for t in lake["tables"]:
        a = SPEC["assets"][f"{t['domain']}.{t['table']}"]
        assert a["readme"] and len(a["readme"]) <= 2048
        assert set(a["contract"]) == {"domain", "owner", "grain", "primaryKey", "bitemporal", "asOfRule",
                                      "freshness", "provenance", "restrictedColumns", "contractRef"}
        assert set(a["columns"]) == {c["name"] for c in t["columns"]}
    assert SPEC["assets"]["kernel.party"]["terms"] == ["Party", "RiskGradeVersion"]


def test_relationships_are_derived_including_across_domains():
    rel = SPEC["assets"]["lending.agreement_collateral_item"]["relationships"]["relationships"]
    assert "agreement.agrmnt_id = agreement_collateral_item.agrmnt_id" in rel
    assert "kernel<->lending" in SPEC["assets"]["lending.agreement_collateral_item"]["relationships"]["joinGuidance"]
    assert "party.prty_id = party_agreement.prty_id" in SPEC["assets"]["kernel.party"]["relationships"]["relationships"]


def test_form_type_fields_match_the_generated_form_content():
    for form, key in (("DataProductContract", "contract"), ("DataRelationships", "relationships")):
        fields = {line.split(":")[0].strip() for line in SPEC["form_types"][form].splitlines()[1:-1]}
        for a in SPEC["assets"].values():
            assert set(a[key]) == fields, (form, a["table"])


def test_restricted_column_is_flagged_and_its_product_is_subscribable_only_by_the_allowed_consumer():
    col = SPEC["assets"]["kernel.party"]["columns"]["high_rsk_cust_ind"]
    assert col["restricted"] and "RESTRICTED" in col["description"]
    assert SPEC["data_products"]["party-and-accounts"]["restricted_to"] == ["nba-agents"]
    assert "party-and-accounts" not in SPEC["consumers"]["rm-analytics"]["subscribes"]


def test_a_consumer_subscribing_to_a_restricted_product_is_refused(tmp_path):
    mp = yaml.safe_load(open(catalog_spec.DEFAULT_MARKETPLACE))
    mp["consumers"]["rm-analytics"]["subscribes"].append("party-and-accounts")
    p = tmp_path / "marketplace.yaml"
    p.write_text(yaml.safe_dump(mp))
    with pytest.raises(ValueError, match="restricted"):
        catalog_spec.compile_spec(str(p))


# --- SMUS project layout (config/marketplace.yaml) --------------------------------

def _compile_with(tmp_path, change):
    mp = yaml.safe_load(open(catalog_spec.DEFAULT_MARKETPLACE))
    change(mp)
    p = tmp_path / "marketplace.yaml"
    p.write_text(yaml.safe_dump(mp))
    return catalog_spec.compile_spec(str(p))


def test_by_default_each_domain_publishes_from_its_own_project_named_with_hyphens():
    assert {d: p["project"] for d, p in SPEC["producers"].items()} == {
        "kernel": "kernel", "lending": "lending", "market_events": "market-events"}
    assert SPEC["agent_consumer"] == "nba-agents"


def test_the_minimal_layout_is_one_publisher_and_one_subscriber_from_config_alone(tmp_path):
    def minimal(mp):
        for d in mp["domains"].values():
            d["publisher_project"] = "data-publisher"
        mp["governance_project"] = "data-publisher"
        mp["consumers"] = {"nba-agents": mp["consumers"]["nba-agents"]}
    spec = _compile_with(tmp_path, minimal)
    assert {p["project"] for p in spec["producers"].values()} == {"data-publisher"}
    assert set(spec["consumers"]) == {"nba-agents"} and spec["governance_project"] == "data-publisher"


@pytest.mark.parametrize("change, why", [
    (lambda mp: mp["domains"]["kernel"].update(publisher_project="nba-agents"), "both publish and subscribe"),
    (lambda mp: mp.update(governance_project="rm-analytics"), "also a subscriber"),
    (lambda mp: mp.update(agent_consumer="nobody"), "not one of the consumers"),
    (lambda mp: mp["domains"]["kernel"].update(publisher_project="Kernel Team"), "not a valid SMUS project name"),
])
def test_an_unworkable_project_layout_is_refused_at_compile_time(tmp_path, change, why):
    with pytest.raises(ValueError, match=why):
        _compile_with(tmp_path, change)


def test_domains_sharing_a_publisher_project_all_publish_from_it():
    spec = json.loads(json.dumps(SPEC))
    for p in spec["producers"].values():
        p["project"] = "data-publisher"
    found = {"smus/domain_id": "dzd_1", "smus/project/data-publisher": "prj_pub", "smus/project/nba-agents": "prj_nba",
             **{f"mesh/{d}/glue_database": f"db_{d}" for d in spec["producers"]}}
    dz, lf = ValidatingFake("datazone", _dz_responses()), ValidatingFake("lakeformation", {})
    mp = Marketplace(spec, found, dz=dz, lf=lf, poll_seconds=0, log=lambda *_: None)
    for d in sorted(spec["producers"]):
        mp.publish(d)
    sources = [p for m, p in dz.calls if m == "create_data_source"]
    assert {s["projectIdentifier"] for s in sources} == {"prj_pub"}
    assert {s["name"] for s in sources} == {f"db_{d}-glue" for d in spec["producers"]}  # one data source per domain


def test_terraform_takes_the_project_layout_and_domain_list_from_the_generated_specs():
    tf = os.path.join(os.path.dirname(__file__), "..", "infra", "terraform")
    foundation = open(os.path.join(tf, "stacks", "10-foundation", "main.tf")).read()
    mesh = open(os.path.join(tf, "stacks", "20-data-mesh", "main.tf")).read()
    agents = open(os.path.join(tf, "stacks", "30-agents", "main.tf")).read()
    assert "catalog_spec.json" in foundation and "lake_tables.json" in foundation and "var.data_domains" not in foundation
    assert "producer_projects       = { for d, v in local.catalog.producers : d => v.project }" in mesh
    assert "local.catalog.agent_consumer" in agents


def test_glossaries_come_from_the_semantic_model_and_the_categories():
    concepts = yaml.safe_load(open(os.path.join(REPO, "config/semantic_model.yaml")))["concepts"]
    cats = yaml.safe_load(open(os.path.join(REPO, "config/categories.yaml")))["categories"]
    assert set(SPEC["glossaries"]["Banking concepts"]) == set(concepts)
    assert set(SPEC["glossaries"]["NBA categories"]) == {c["label"] for c in cats.values()}
    for terms in SPEC["glossaries"].values():  # DataZone term names: letters, digits, space, - _
        assert all(all(ch.isalnum() or ch in " -_" for ch in t) for t in terms)


# --- the marketplace, against the real DataZone request model -----------------------

class ValidatingFake:
    """Any boto3 client method; every request is validated against the real
    service model, and the response comes from `responses[method]`."""

    def __init__(self, service: str, responses: dict):
        import boto3
        from botocore.validate import ParamValidator

        self._client = boto3.client(service, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        self._validator, self.responses, self.calls = ParamValidator(), responses, []

    def __getattr__(self, method):
        op = self._client.meta.method_to_api_mapping[method]
        shape = self._client.meta.service_model.operation_model(op).input_shape

        def call(**params):
            report = self._validator.validate(params, shape)
            assert not report.has_errors(), f"{method}: {report.generate_report()}"
            _check_enums(method, params, shape)
            self.calls.append((method, params))
            r = self.responses.get(method, {})
            return r(params) if callable(r) else r
        return call


def _check_enums(method, value, shape, path=""):
    """botocore's validator does not check enum values; this does."""
    if shape.type_name == "structure" and isinstance(value, dict):
        for k, v in value.items():
            _check_enums(method, v, shape.members[k], f"{path}.{k}")
    elif shape.type_name == "list" and isinstance(value, list):
        for i, v in enumerate(value):
            _check_enums(method, v, shape.member, f"{path}[{i}]")
    elif shape.type_name == "string" and getattr(shape, "enum", None):
        assert value in shape.enum, f"{method}{path}: {value!r} not in {shape.enum}"


def test_the_fake_rejects_bad_requests():
    dz = ValidatingFake("datazone", {})
    for bad in (dict(domainIdentifier="d", searchScope="NOPE"), dict(domainIdentifier="d", searchScope="ASSET", owningProject="x")):
        with pytest.raises(AssertionError):
            dz.search(**bad)


def _found():
    return {"smus/domain_id": "dzd_1", "mesh/kernel/glue_database": "datainsights_dev_kernel",
            **{f"smus/project/{p}": f"prj_{p}" for p in ("kernel", "lending", "market-events", "nba-agents",
                                                         "rm-analytics", "governance")}}


def _dz_responses():
    tables = SPEC["data_products"]["party-and-accounts"]["assets"]

    def search(p):
        if p["searchScope"] == "GLOSSARY_TERM":
            return {"items": [{"glossaryTermItem": {"domainId": "dzd_1", "glossaryId": "g", "id": f"term_{n}", "name": n,
                                                    "status": "ENABLED"}} for n in ("Party", "Account", "Transaction",
                                                                                    "BalanceObservation", "RiskGradeVersion")]}
        if p["searchScope"] == "ASSET":
            return {"items": [{"assetItem": {"domainId": "dzd_1", "identifier": f"ast_{t}", "name": t, "typeIdentifier": "glue",
                                             "typeRevision": "1", "owningProjectId": "prj_kernel"}} for t in tables]}
        return {"items": []}

    return {
        "list_connections": {"items": [{"connectionId": "conn_lake", "domainId": "dzd_1", "domainUnitId": "du", "name": "lakehouse",
                                        "type": "IAM", "props": {"lakehouseProperties": {}},
                                        "physicalEndpoints": [{"awsLocation": {"accessRole": "arn:aws:iam::1:role/proj"}}]}]},
        "list_data_sources": {"items": []},
        "create_data_source": {"id": "ds_1", "status": "READY", "type": "GLUE", "name": "n", "domainId": "dzd_1", "projectId": "p"},
        "start_data_source_run": {"id": "run_1", "status": "SUCCESS", "domainId": "dzd_1", "dataSourceId": "ds_1", "projectId": "p",
                                  "type": "PRIORITIZED", "createdAt": 0, "updatedAt": 0},
        "search": search,
        "get_form_type": {"revision": "7", "domainId": "dzd_1", "name": "f", "model": {"smithy": "x"}},
        "get_asset": lambda p: {"id": p["identifier"], "name": p["identifier"][4:], "domainId": "dzd_1", "typeIdentifier": "glue",
                                "typeRevision": "1", "revision": "1", "owningProjectId": "prj_kernel", "createdAt": 0,
                                "formsOutput": [{"formName": "GlueTableForm", "typeName": "amazon.datazone.GlueTableFormType",
                                                 "typeRevision": "3", "content": "{}"}]},
        "create_asset_revision": {},
        "create_listing_change_set": {"listingId": "l", "listingRevision": "1", "status": "ACTIVE"},
        "create_data_product": {"id": "dp_1", "domainId": "dzd_1", "revision": "1", "owningProjectId": "prj_kernel",
                                "name": "party-and-accounts", "status": "CREATED"},
    }


def test_publish_grants_imports_enriches_and_publishes_with_valid_requests():
    dz, lf = ValidatingFake("datazone", _dz_responses()), ValidatingFake("lakeformation", {})
    Marketplace(SPEC, _found(), dz=dz, lf=lf, poll_seconds=0, log=lambda *_: None).publish("kernel")
    names = [m for m, _ in dz.calls]
    assert names.count("create_asset_revision") == len(SPEC["data_products"]["party-and-accounts"]["assets"])
    assert ("create_listing_change_set" in names) and ("create_data_product" in names)
    ds = next(p for m, p in dz.calls if m == "create_data_source")
    assert ds["connectionIdentifier"] == "conn_lake" and ds["recommendation"] == {"enableBusinessNameGeneration": False}
    rev = next(p for m, p in dz.calls if m == "create_asset_revision" and p["identifier"] == "ast_party")
    forms = {f["formName"] for f in rev["formsInput"]}
    assert {"GlueTableForm", "DataProductContract", "DataRelationships"} <= forms  # existing form kept
    assert "term_Party" in rev["glossaryTerms"]
    assert {p["Principal"]["DataLakePrincipalIdentifier"] for m, p in lf.calls} == {"arn:aws:iam::1:role/proj"}


def test_subscribe_requests_and_auto_approves_each_product():
    listings = {"items": [{"dataProductListing": {"listingId": f"lst_{n}", "name": n}} for n in SPEC["data_products"]]}
    dz = ValidatingFake("datazone", {
        "list_subscriptions": {"items": []}, "list_subscription_requests": {"items": []},
        "search_listings": listings,
        "create_subscription_request": lambda p: {"id": "req_" + p["subscribedListings"][0]["identifier"], "createdBy": "x",
                                                  "domainId": "dzd_1", "status": "PENDING", "createdAt": 0, "updatedAt": 0,
                                                  "requestReason": "r", "subscribedPrincipals": [], "subscribedListings": []},
        "accept_subscription_request": {}})
    Marketplace(SPEC, _found(), dz=dz, lf=None, log=lambda *_: None).subscribe("rm-analytics")
    accepted = [p["identifier"] for m, p in dz.calls if m == "accept_subscription_request"]
    assert accepted == [f"req_lst_{p}" for p in SPEC["consumers"]["rm-analytics"]["subscribes"]]


def test_teardown_revokes_unpublishes_and_deletes_with_valid_requests():
    dz = ValidatingFake("datazone", {
        "list_subscriptions": {"items": [{"id": "sub_1", "subscribedListing": {"id": "l", "name": "n"}}]},
        "list_subscription_requests": {"items": []},
        "search": lambda p: {"items": [{"dataProductItem": {"id": "dp_1", "name": "x", "domainId": "d", "owningProjectId": "p"}}]
                             if p["searchScope"] == "DATA_PRODUCT" else []},
        "list_data_sources": {"items": [{"dataSourceId": "ds_1", "name": "db-glue"}]},
    })
    assert Marketplace(SPEC, _found(), dz=dz, lf=None, log=lambda *_: None).teardown() == 0
    names = {m for m, _ in dz.calls}
    assert {"revoke_subscription", "delete_data_product", "delete_data_source", "create_listing_change_set"} <= names


# --- platform ordering + the HCP Terraform API -------------------------------------

def test_platform_up_runs_in_dependency_order_and_down_reverses_it():
    assert [s for _, s in platform_ctl.plan_up(platform_ctl.UP_STAGES, "abc")] == platform_ctl.UP_STAGES
    assert [s for _, s in platform_ctl.plan_down()] == ["context-teardown", "marketplace-teardown", "agents", "mesh", "foundation"]
    with pytest.raises(SystemExit, match="image-tag"):
        platform_ctl.plan_up(["agents"], None)


def test_the_workflow_only_names_real_stages():
    wf = open(os.path.join(REPO, ".github/workflows/platform.yml")).read()
    for line in wf.splitlines():
        if "--stages" in line:
            stages = line.split("--stages", 1)[1].split()[0]
            assert set(stages.split(",")) <= set(platform_ctl.ALL_STAGES)


class FakeHcp:
    def __init__(self, statuses, resource_count=3):
        self.requests, self.statuses, self.count = [], list(statuses), resource_count

    def __call__(self, req):
        body = json.loads(req.data) if req.data else None
        self.requests.append((req.get_method(), req.full_url, body))
        path = req.full_url.split("/api/v2", 1)[1]
        if path.startswith("/organizations/"):
            data = {"data": {"id": "ws-1", "attributes": {"resource-count": self.count}}}
        elif path == "/runs":
            data = {"data": {"id": "run-1"}}
        else:
            data = {"data": {"attributes": {"status": self.statuses.pop(0)}}}
        return io.BytesIO(json.dumps(data).encode())


def test_hcp_apply_queues_an_auto_applying_run_and_waits_for_it():
    fake = FakeHcp(["planning", "applying", "applied"])
    assert Hcp("org", "t", opener=fake, poll_seconds=0, log=lambda *_: None).apply("ws", "m") == "applied"
    run = next(b for m, u, b in fake.requests if u.endswith("/runs"))
    assert run["data"]["attributes"] == {"message": "m", "is-destroy": False, "auto-apply": True}


def test_hcp_destroy_skips_an_empty_workspace_and_fails_loudly_on_error():
    empty = FakeHcp([], resource_count=0)
    assert Hcp("org", "t", opener=empty, log=lambda *_: None).apply("ws", "m", destroy=True) == "empty"
    assert not any(u.endswith("/runs") for _, u, _ in empty.requests)
    with pytest.raises(HcpError, match="errored"):
        Hcp("org", "t", opener=FakeHcp(["errored"]), poll_seconds=0, log=lambda *_: None).apply("ws", "m")


# --- the Gateway Lambda --------------------------------------------------------------

@pytest.fixture
def guard():
    sys.path.insert(0, LAMBDA_DIR)
    try:
        import sql_guard
        yield sql_guard
    finally:
        sys.path.remove(LAMBDA_DIR)


DBS = {"datainsights_dev_kernel", "datainsights_dev_lending"}


def test_sql_guard_accepts_a_qualified_select_and_enforces_a_limit(guard):
    sql = guard.check("SELECT prty_id FROM datainsights_dev_kernel.party", allowed_databases=DBS)
    assert sql.endswith("LIMIT 100")
    cte = "WITH p AS (SELECT * FROM datainsights_dev_kernel.party) SELECT * FROM p JOIN datainsights_dev_lending.mortgage_agreement m ON 1=1 LIMIT 5"
    assert guard.check(cte, allowed_databases=DBS) == cte
    assert guard.check("SELECT 'drop table' AS x FROM datainsights_dev_kernel.party", allowed_databases=DBS)


@pytest.mark.parametrize("sql, why", [
    ("DROP TABLE datainsights_dev_kernel.party", "only SELECT"),
    ("SELECT 1 FROM datainsights_dev_kernel.party; DELETE FROM datainsights_dev_kernel.party", "one statement"),
    ("SELECT * FROM party", "database.table"),
    ("SELECT * FROM other_db.secrets", "not one you may read"),
    ("SELECT high_rsk_cust_ind FROM datainsights_dev_kernel.party", "restricted"),
    ("SELECT * FROM datainsights_dev_kernel.party LIMIT 5000", "maximum"),
    ("WITH x AS (SELECT 1) INSERT INTO datainsights_dev_kernel.party SELECT * FROM x", "insert"),
])
def test_sql_guard_rejects(guard, sql, why):
    with pytest.raises(guard.Rejected, match=why):
        guard.check(sql, allowed_databases=DBS, restricted_columns={"high_rsk_cust_ind"})


def test_every_gateway_tool_has_a_handler_and_routing_strips_the_target_prefix(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    sys.path.insert(0, LAMBDA_DIR)
    try:
        import handler
    finally:
        sys.path.remove(LAMBDA_DIR)
    tools = json.load(open(os.path.join(LAMBDA_DIR, "tools.json")))
    assert {t["name"] for t in tools} == set(handler.TOOLS)
    monkeypatch.setattr(handler, "_spec_cache", SPEC)

    class Ctx:
        class client_context:
            custom = {"bedrockAgentCoreToolName": "marketplace___explain_term"}
    out = handler.lambda_handler({"term": "party"}, Ctx)
    assert out["term"] == "Party" and "kernel.party" in out["assets"]
    described = handler.describe_data_product("party")
    assert "high_rsk_cust_ind" not in described["columns"]  # restricted columns are never described to tools
