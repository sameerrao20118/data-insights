"""
The publish -> subscribe data marketplace in SageMaker Unified Studio,
driven entirely by catalog_spec.json (config/marketplace.yaml + the
semantic layer; datainsights/deploy/catalog_spec.py):

    python -m datainsights.deploy.marketplace up         # publish + subscribe (what `platform up` runs)
    python -m datainsights.deploy.marketplace publish    # producers only
    python -m datainsights.deploy.marketplace subscribe  # consumers only
    python -m datainsights.deploy.marketplace status
    python -m datainsights.deploy.marketplace teardown   # before `terraform destroy` (what `platform down` runs)

PUBLISH, for each producer domain, from its publisher project (`publisher_project`
in marketplace.yaml; by default one per domain):
  1. grant the project role (and the domain's manage-access role) Lake
     Formation DESCRIBE/SELECT on the domain's database WITH GRANT OPTION,
     so SMUS can later grant subscribers -- no consumer ever gets a manual grant;
  2. create (or reuse) a Glue data source for the database and run it: the
     tables land in the project's inventory and are published as assets;
  3. enrich every asset from the semantic layer: README, glossary terms on
     the asset (and its columns, where the column form type exists), and the
     DataProductContract + DataRelationships metadata forms;
  4. bundle the assets into the spec's DATA PRODUCTS and publish them.

SUBSCRIBE, for each consumer project: request each data product it lists;
with `auto_approve: true` the producer approves at once (simulated owner),
otherwise the requests wait in the portal for a human.

TEARDOWN undoes all of it (subscriptions, products, listings, assets, data
sources), so the Terraform destroy that follows can delete the projects.

Everything is idempotent: re-running skips what exists. NOT RUN against
AWS. Request shapes are checked offline against the boto3 DataZone model
(tests/test_marketplace.py); the SMUS V2 connection lookup and the column
business-metadata form are the parts to watch on the first real run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from datainsights.deploy._ssm import params, require
from datainsights.deploy.catalog_spec import DEFAULT_OUT as DEFAULT_SPEC

COLUMN_FORM_TYPE = "amazon.datazone.ColumnBusinessMetadataFormType"  # assumed id: probed, skipped if absent
TERMINAL_RUN = {"SUCCESS", "PARTIALLY_SUCCEEDED", "FAILED"}


def _pages(call, key: str = "items", **kw):
    while True:
        page = call(**kw)
        yield from page.get(key, [])
        if not page.get("nextToken"):
            return
        kw["nextToken"] = page["nextToken"]


class Marketplace:
    def __init__(self, spec: dict, found: dict[str, str], *, dz, lf, iam=None, poll_seconds: float = 15,
                 timeout_seconds: float = 1800, log=print):
        self.spec, self.found, self.dz, self.lf, self.iam = spec, found, dz, lf, iam
        self.domain_id = require(found, "smus/domain_id", "20-data-mesh")
        self.projects = {k.split("/")[-1]: v for k, v in found.items() if k.startswith("smus/project/")}
        self.poll, self.timeout, self.log = poll_seconds, timeout_seconds, log
        self._terms: dict[str, str] | None = None

    # --- lookups ---------------------------------------------------------------

    def project(self, name: str) -> str:
        key = name.replace("_", "-")
        if key not in self.projects:
            raise SystemExit(f"no SMUS project {key!r} in SSM -- has 20-data-mesh been applied with this catalog_spec.json?")
        return self.projects[key]

    def terms(self) -> dict[str, str]:
        """glossary term name -> id (every glossary in the domain)."""
        if self._terms is None:
            self._terms = {i["glossaryTermItem"]["name"]: i["glossaryTermItem"]["id"]
                           for i in _pages(self.dz.search, domainIdentifier=self.domain_id, searchScope="GLOSSARY_TERM",
                                           maxResults=50) if "glossaryTermItem" in i}
        return self._terms

    def term_ids(self, names) -> list[str]:
        ids = self.terms()
        missing = [n for n in names if n not in ids]
        if missing:
            self.log(f"  warn: glossary terms not found (skipped): {missing}")
        return [ids[n] for n in names if n in ids]

    def project_access(self, project_id: str) -> tuple[str, dict]:
        """(project role ARN, data-source location kwargs) for a project.

        SMUS V2 projects expose their access through CONNECTIONS; older
        DataZone projects through environments. Try connections first."""
        conns = list(_pages(self.dz.list_connections, domainIdentifier=self.domain_id, projectIdentifier=project_id))
        role = next((c["physicalEndpoints"][0]["awsLocation"]["accessRole"] for c in conns
                     if c.get("physicalEndpoints") and c["physicalEndpoints"][0].get("awsLocation", {}).get("accessRole")), None)
        lake = next((c for c in conns if "lakehouseProperties" in (c.get("props") or {})), None) or \
            next((c for c in conns if c.get("type") == "IAM"), None)
        if role and lake:
            return role, {"connectionIdentifier": lake["connectionId"]}
        for e in _pages(self.dz.list_environments, domainIdentifier=self.domain_id, projectIdentifier=project_id):
            if "lakehouse" in e["name"].lower() or "datalake" in e["name"].lower():
                env = self.dz.get_environment(domainIdentifier=self.domain_id, identifier=e["id"])
                role = next((r["value"] for r in env.get("provisionedResources", [])
                             if r.get("name") in ("userRoleArn", "projectRoleArn")), None)
                if role:
                    return role, {"environmentIdentifier": env["id"]}
        raise SystemExit(f"project {project_id}: no connection or Lakehouse environment yet -- the project's "
                         "environments deploy for several minutes after 20-data-mesh applies; re-run shortly")

    # --- publish ---------------------------------------------------------------

    def grant(self, principal: str, database: str) -> None:
        self.lf.grant_permissions(Principal={"DataLakePrincipalIdentifier": principal},
                                  Resource={"Database": {"Name": database}},
                                  Permissions=["DESCRIBE"], PermissionsWithGrantOption=["DESCRIBE"])
        self.lf.grant_permissions(Principal={"DataLakePrincipalIdentifier": principal},
                                  Resource={"Table": {"DatabaseName": database, "TableWildcard": {}}},
                                  Permissions=["SELECT", "DESCRIBE"], PermissionsWithGrantOption=["SELECT", "DESCRIBE"])

    def data_source(self, project_id: str, location: dict, database: str) -> str:
        name = f"{database}-glue"
        for ds in _pages(self.dz.list_data_sources, domainIdentifier=self.domain_id, projectIdentifier=project_id):
            if ds["name"] == name:
                return ds["dataSourceId"]
        return self.dz.create_data_source(
            domainIdentifier=self.domain_id, projectIdentifier=project_id, name=name, type="GLUE",
            description=f"Curated tables of {database}", **location,
            configuration={"glueRunConfiguration": {"relationalFilterConfigurations": [{"databaseName": database}],
                                                    "autoImportDataQualityResult": True}},
            publishOnImport=True, enableSetting="ENABLED",
            # generative business names are paid AI and the semantic layer already names everything
            recommendation={"enableBusinessNameGeneration": False},
        )["id"]

    def run_data_source(self, ds_id: str) -> str:
        run = self.dz.start_data_source_run(domainIdentifier=self.domain_id, dataSourceIdentifier=ds_id)
        deadline = time.monotonic() + self.timeout
        while run["status"] not in TERMINAL_RUN:
            if time.monotonic() > deadline:
                raise SystemExit(f"data source run {run['id']} still {run['status']} after {self.timeout}s")
            time.sleep(self.poll)
            run = self.dz.get_data_source_run(domainIdentifier=self.domain_id, identifier=run["id"])
        if run["status"] == "FAILED":
            raise SystemExit(f"data source run {run['id']} failed: {run.get('errorMessage')}")
        return run["status"]

    def form_revision(self, type_id: str) -> str | None:
        try:
            return self.dz.get_form_type(domainIdentifier=self.domain_id, formTypeIdentifier=type_id)["revision"]
        except Exception as exc:  # absent form type: skip that form, keep going
            self.log(f"  warn: form type {type_id} unavailable ({type(exc).__name__}) -- skipped")
            return None

    def enrich_asset(self, asset_id: str, a: dict) -> None:
        current = self.dz.get_asset(domainIdentifier=self.domain_id, identifier=asset_id)
        ours = {}
        for form, content in (("DataProductContract", a["contract"]), ("DataRelationships", a["relationships"])):
            rev = self.form_revision(form)
            if rev:
                ours[form] = {"formName": form, "typeIdentifier": form, "typeRevision": rev, "content": json.dumps(content)}
        if a["columns"]:
            rev = self.form_revision(COLUMN_FORM_TYPE)
            if rev:
                ours["ColumnBusinessMetadataForm"] = {
                    "formName": "ColumnBusinessMetadataForm", "typeIdentifier": COLUMN_FORM_TYPE, "typeRevision": rev,
                    "content": json.dumps({"columnsBusinessMetadata": [
                        {"columnIdentifier": col, "description": c["description"][:2000], "glossaryTerms": self.term_ids(c["terms"])}
                        for col, c in sorted(a["columns"].items())]})}
        # carry every existing form (the Glue table form, DQ, ...) and replace ours
        forms = [{"formName": f["formName"], "typeIdentifier": f["typeName"], "typeRevision": f["typeRevision"],
                  "content": f["content"]} for f in current.get("formsOutput", []) if f["formName"] not in ours]
        self.dz.create_asset_revision(domainIdentifier=self.domain_id, identifier=asset_id, name=current["name"],
                                      description=a["readme"], glossaryTerms=self.term_ids(a["terms"]),
                                      formsInput=forms + list(ours.values()))
        self.dz.create_listing_change_set(domainIdentifier=self.domain_id, entityIdentifier=asset_id,
                                          entityType="ASSET", action="PUBLISH")

    def project_assets(self, project_id: str) -> dict[str, str]:
        return {i["assetItem"]["name"]: i["assetItem"]["identifier"]
                for i in _pages(self.dz.search, domainIdentifier=self.domain_id, owningProjectIdentifier=project_id,
                                searchScope="ASSET", maxResults=50) if "assetItem" in i}

    def project_products(self, project_id: str) -> dict[str, str]:
        return {i["dataProductItem"]["name"]: i["dataProductItem"]["id"]
                for i in _pages(self.dz.search, domainIdentifier=self.domain_id, owningProjectIdentifier=project_id,
                                searchScope="DATA_PRODUCT", maxResults=50) if "dataProductItem" in i}

    def publish(self, domain: str) -> None:
        # the publisher project config/marketplace.yaml names (several domains may share one)
        project_id = self.project(self.spec["producers"][domain].get("project", domain))
        database = require(self.found, f"mesh/{domain}/glue_database", "20-data-mesh")
        role, location = self.project_access(project_id)
        principals = [role]
        if self.iam is not None:
            prefix = self.found.get("_name_prefix")
            if prefix:
                principals.append(self.iam.get_role(RoleName=f"{prefix}-smus-manage-access")["Role"]["Arn"])
        for p in principals:
            self.grant(p, database)
        ds = self.data_source(project_id, location, database)
        self.log(f"{domain}: data source {ds} -> {self.run_data_source(ds)}")

        assets = self.project_assets(project_id)
        spec_assets = {a["table"]: a for a in self.spec["assets"].values() if a["domain"] == domain}
        for table, a in sorted(spec_assets.items()):
            if table not in assets:
                self.log(f"  warn: {domain}.{table} not imported yet -- skipped")
                continue
            self.enrich_asset(assets[table], a)
            self.log(f"  {domain}.{table}: README, terms and forms applied, published")

        existing = self.project_products(project_id)
        for name, p in sorted(self.spec["data_products"].items()):
            if p["domain"] != domain:
                continue
            if name in existing:
                pid = existing[name]
            else:
                items = [{"itemType": "ASSET", "identifier": assets[t]} for t in p["assets"] if t in assets]
                if not items:  # the API needs at least one asset; re-run once the data source has imported them
                    self.log(f"  warn: data product {name}: none of its tables imported yet -- skipped")
                    continue
                pid = self.dz.create_data_product(domainIdentifier=self.domain_id, owningProjectIdentifier=project_id,
                                                  name=name, description=p["description"],
                                                  glossaryTerms=self.term_ids(p["terms"]), items=items)["id"]
            self.dz.create_listing_change_set(domainIdentifier=self.domain_id, entityIdentifier=pid,
                                              entityType="DATA_PRODUCT", action="PUBLISH")
            self.log(f"  data product {name} published")

    # --- subscribe -------------------------------------------------------------

    def listing(self, product: str) -> str:
        for i in _pages(self.dz.search_listings, domainIdentifier=self.domain_id, searchText=product, maxResults=50):
            dp = i.get("dataProductListing")
            if dp and dp["name"] == product:
                return dp["listingId"]
        raise SystemExit(f"data product {product!r} has no listing -- run `marketplace publish` first")

    def subscribe(self, consumer: str) -> None:
        cid = self.project(consumer)
        approved = {s["subscribedListing"]["id"] for s in
                    _pages(self.dz.list_subscriptions, domainIdentifier=self.domain_id, owningProjectId=cid, status="APPROVED")}
        pending = {sl["id"]: r["id"] for r in
                   _pages(self.dz.list_subscription_requests, domainIdentifier=self.domain_id, owningProjectId=cid, status="PENDING")
                   for sl in r["subscribedListings"]}
        for product in self.spec["consumers"][consumer]["subscribes"]:
            lid = self.listing(product)
            if lid in approved:
                self.log(f"{consumer} <- {product}: already subscribed")
                continue
            req = pending.get(lid) or self.dz.create_subscription_request(
                domainIdentifier=self.domain_id, subscribedPrincipals=[{"project": {"identifier": cid}}],
                subscribedListings=[{"identifier": lid}],
                requestReason=f"{consumer} subscribes to {product} (config/marketplace.yaml)")["id"]
            if self.spec["auto_approve"]:
                self.dz.accept_subscription_request(domainIdentifier=self.domain_id, identifier=req,
                                                    decisionComment="auto_approve: simulated producer approval")
                self.log(f"{consumer} <- {product}: requested and approved")
            else:
                self.log(f"{consumer} <- {product}: requested ({req}) -- approve it in the SMUS portal")

    # --- teardown --------------------------------------------------------------

    def teardown(self) -> int:
        failures = 0

        def attempt(what, fn, **kw):
            nonlocal failures
            try:
                fn(**kw)
                self.log(f"  {what}")
            except Exception as exc:
                failures += 1
                self.log(f"  FAILED {what}: {exc}")

        for name, pid in sorted(self.projects.items()):
            for s in _pages(self.dz.list_subscriptions, domainIdentifier=self.domain_id, owningProjectId=pid, status="APPROVED"):
                attempt(f"revoke subscription {s['id']} ({name})", self.dz.revoke_subscription,
                        domainIdentifier=self.domain_id, identifier=s["id"], retainPermissions=False)
            for r in _pages(self.dz.list_subscription_requests, domainIdentifier=self.domain_id, owningProjectId=pid, status="PENDING"):
                attempt(f"delete request {r['id']} ({name})", self.dz.delete_subscription_request,
                        domainIdentifier=self.domain_id, identifier=r["id"])
        for name, pid in sorted(self.projects.items()):
            for prod, prod_id in self.project_products(pid).items():
                attempt(f"unpublish data product {prod}", self.dz.create_listing_change_set, domainIdentifier=self.domain_id,
                        entityIdentifier=prod_id, entityType="DATA_PRODUCT", action="UNPUBLISH")
                attempt(f"delete data product {prod}", self.dz.delete_data_product,
                        domainIdentifier=self.domain_id, identifier=prod_id)
            for asset, asset_id in self.project_assets(pid).items():
                attempt(f"unpublish asset {asset}", self.dz.create_listing_change_set, domainIdentifier=self.domain_id,
                        entityIdentifier=asset_id, entityType="ASSET", action="UNPUBLISH")
                attempt(f"delete asset {asset}", self.dz.delete_asset, domainIdentifier=self.domain_id, identifier=asset_id)
            for ds in _pages(self.dz.list_data_sources, domainIdentifier=self.domain_id, projectIdentifier=pid):
                attempt(f"delete data source {ds['name']}", self.dz.delete_data_source,
                        domainIdentifier=self.domain_id, identifier=ds["dataSourceId"])
        return failures

    def status(self) -> None:
        for name, pid in sorted(self.projects.items()):
            subs = [s["subscribedListing"]["name"] for s in
                    _pages(self.dz.list_subscriptions, domainIdentifier=self.domain_id, owningProjectId=pid, status="APPROVED")]
            self.log(f"{name}: products={sorted(self.project_products(pid))} assets={len(self.project_assets(pid))} "
                     f"subscribed_to={sorted(subs)}")


def load_spec(path: str = DEFAULT_SPEC) -> dict:
    with open(path) as f:
        return json.load(f)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["up", "publish", "subscribe", "status", "teardown"])
    ap.add_argument("--project", default="datainsights")
    ap.add_argument("--environment", default=os.environ.get("DATAINSIGHTS_ENV", "dev"))
    ap.add_argument("--spec", default=DEFAULT_SPEC)
    args = ap.parse_args()

    import boto3

    found = params(args.project, args.environment)
    if "smus/domain_id" not in found:
        if args.action == "teardown":
            print("no SMUS domain in SSM -- nothing to tear down")
            return
        raise SystemExit("SSM has no smus/domain_id -- apply 20-data-mesh (with enable_smus) first")
    found["_name_prefix"] = f"{args.project}-{args.environment}"
    mp = Marketplace(load_spec(args.spec), found, dz=boto3.client("datazone"), lf=boto3.client("lakeformation"),
                     iam=boto3.client("iam"))
    if args.action in ("up", "publish"):
        for domain in sorted(mp.spec["producers"]):
            mp.publish(domain)
    if args.action in ("up", "subscribe"):
        for consumer in sorted(mp.spec["consumers"]):
            mp.subscribe(consumer)
    if args.action == "status":
        mp.status()
    if args.action == "teardown":
        failures = mp.teardown()
        sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
