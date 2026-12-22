"""
AWS Context (the context layer) for the sandbox: connection + Agent Context,
created and removed by script, because AWS Context has no Terraform or
CloudFormation resource type yet (docs/aws_context_runbook.md has the same
steps for the console, as the fallback).

    python -m datainsights.deploy.context_ctl up         # what `platform up` runs (stage `context`)
    python -m datainsights.deploy.context_ctl status
    python -m datainsights.deploy.context_ctl teardown   # BEFORE `terraform destroy` (what `platform down` runs)
    python -m datainsights.deploy.context_ctl plan       # print the exact requests; touches nothing (console / CLI fallback)
    python -m datainsights.deploy.context_ctl search "deposit balance"       # try it from a laptop
    python -m datainsights.deploy.context_ctl sql 'SELECT ... FROM "db"."table"'

What `up` does, in order (every step skips what already exists):
  1. Glue catalog discovery -> OPTED_IN. AWS Glue sends metadata to AWS Context
     only for an account that has turned it on (account-wide, free). Needs a
     boto3 that has the call; otherwise the script says so and you turn it on
     in the Glue console.
  2. CreateConnection: the account's Glue Data Catalog. Two roles that
     Terraform made (modules/agent_gateway): the INGESTION role Glue assumes
     to send metadata, and the DATA ACCESS role AWS Context assumes to read
     the tables. The data access role only sees what Lake Formation grants it:
     the consumer's subscribed tables, restricted columns excluded.
  3. CreateAgentContext: maps the connection with the built-in Data ontology.
     Trace analysis is OFF (AWS Context's models would read agent traces,
     which can contain query results).
  4. Writes the ids to SSM (/<project>/<env>/context/...), where the tools
     Lambda finds them, and waits until a search returns the first tables.

Not done here, on purpose: AgenticRetrieve (AWS Context's own models would
read the question and the rows) is never called, and the Lambda's IAM role
denies it. Everything runs as the platform role from GitHub Actions or from
your laptop with your own credentials. NOT RUN against AWS until you run it;
every request is validated against the real service model in the tests.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time

from datainsights.deploy._ssm import params
from datainsights.deploy.context_client import DATA_DIR, context_client

ONTOLOGY = "arn:aws:context:{region}::ontology/data"  # the built-in Data ontology (AWS docs: Create a data mapping)
SSM_KEYS = ("connection_id", "agent_context_id", "agent_context_arn", "mcp_server_url")
READY = {"ACTIVE"}


def _pages(call, key: str = "items", **kw):
    token = None
    while True:
        page = call(**kw, **({"nextToken": token} if token else {}))
        yield from page.get(key, [])
        token = page.get("nextToken")
        if not token:
            return


def _code(exc: Exception) -> str:
    return getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)


class ContextLayer:
    def __init__(self, found: dict[str, str], *, ctx, glue=None, ssm=None, project: str = "datainsights",
                 environment: str = "dev", account: str = "<account-id>", region: str = "<region>",
                 poll_seconds: float = 15, timeout_seconds: float = 1800, log=print):
        self.found, self.ctx, self.glue, self.ssm = found, ctx, glue, ssm
        self.project, self.environment, self.account, self.region = project, environment, account, region
        self.poll, self.timeout, self.log = poll_seconds, timeout_seconds, log
        self.base = f"{project}-{environment}"
        self.connection_name = f"{self.base}-glue"
        self.context_name = f"{self.base}-context"

    # --- the requests (also what `plan` prints) ---------------------------------

    def enabled(self) -> bool:
        return "context/ingestion_role_arn" in self.found and "context/data_access_role_arn" in self.found

    def connection_request(self) -> dict:
        return {
            "name": self.connection_name,
            "dataSource": {"type": "GLUE_DATA_CATALOG",
                           "location": {"arn": f"arn:aws:glue:{self.region}:{self.account}:catalog"}},
            "scope": {"selectors": [{"path": [{"level": "glueService", "id": "GLUE"}]}]},
            "accessConfig": {"iamRole": {"roleArn": self.found.get("context/data_access_role_arn", "<data-access-role-arn>")}},
            "ingestionConfig": {"roleArn": self.found.get("context/ingestion_role_arn", "<ingestion-role-arn>")},
            "tags": {"project": self.project, "environment": self.environment},
        }

    def agent_context_request(self, connection_id: str) -> dict:
        return {
            "name": self.context_name,
            "description": "DataInsights sandbox: banking data products for the NBA agents and relationship managers",
            "connectionMappings": [{"connectionId": connection_id,
                                    "ontologyMappings": [{"ontologyId": ONTOLOGY.format(region=self.region)}]}],
            # AWS Context's own models would read agent traces (they can carry query results)
            "traceAnalysisConfig": {"status": "DISABLED"},
            "tags": {"project": self.project, "environment": self.environment},
        }

    # --- lookups ----------------------------------------------------------------

    def _find(self, lister, name: str) -> dict | None:
        for item in _pages(lister):
            if item.get("name") == name:
                return item
        return None

    def connection(self) -> dict | None:
        return self._find(self.ctx.list_connections, self.connection_name)

    def agent_context(self) -> dict | None:
        return self._find(self.ctx.list_agent_contexts, self.context_name)

    def _wait(self, what: str, getter, *, gone: bool = False) -> dict | None:
        deadline = time.monotonic() + self.timeout
        while True:
            item = getter()
            if gone and item is None:
                return None
            if not gone and item is not None:
                status = item.get("status")
                if status in READY:
                    return item
                if status == "FAILED":
                    raise SystemExit(f"{what} FAILED: {item.get('failure') or item}")
            if time.monotonic() > deadline:
                raise SystemExit(f"timed out after {self.timeout:.0f}s waiting for {what}")
            time.sleep(self.poll)

    # --- up ---------------------------------------------------------------------

    def ensure_discovery(self) -> None:
        if self.glue is None or not hasattr(self.glue, "put_catalog_discovery"):
            self.log("  Glue auto-discovery: this boto3 has no put_catalog_discovery -- turn it on in the Glue console "
                     "(docs/aws_context_runbook.md, step 1) or `pip install -r requirements-context.txt`")
            return
        mode = self.glue.get_catalog_discovery().get("Mode")
        if mode != "OPTED_IN":
            self.glue.put_catalog_discovery(Mode="OPTED_IN")
            self.log("  Glue auto-discovery -> OPTED_IN")
        else:
            self.log("  Glue auto-discovery already OPTED_IN")

    def ensure_connection(self) -> str:
        existing = self.connection()
        if existing:
            cid = existing["id"]
            self.log(f"  connection {self.connection_name}: exists ({cid})")
        else:
            cid = self.ctx.create_connection(**self.connection_request())["id"]
            self.log(f"  connection {self.connection_name}: created ({cid})")
        self._wait(f"connection {self.connection_name}", lambda: self.ctx.get_connection(connectionId=cid))
        return cid

    def ensure_agent_context(self, connection_id: str) -> dict:
        existing = self.agent_context()
        if existing:
            self.log(f"  agent context {self.context_name}: exists ({existing['id']})")
            aid = existing["id"]
        else:
            aid = self.ctx.create_agent_context(**self.agent_context_request(connection_id))["id"]
            self.log(f"  agent context {self.context_name}: created ({aid})")
        return self._wait(f"agent context {self.context_name}", lambda: self.ctx.get_agent_context(agentContextId=aid))

    def first_tables_arrived(self, agent_context_id: str, probe: str = "table") -> bool:
        """True once a keyword search returns something -- i.e. Glue has sent the catalog and ingestion has built a graph."""
        try:
            r = self.ctx.search_agent_context(agentContextId=agent_context_id, query=probe, searchType="KEYWORD", maxResults=1)
        except Exception as exc:  # ConflictException while the context is still being allocated / first ingestion running
            if _code(exc) in ("ConflictException", "ResourceNotFoundException", "ThrottlingException"):
                return False
            raise
        return bool(r.get("items"))

    def wait_for_first_ingestion(self, agent_context_id: str, minutes: float = 20) -> bool:
        deadline = time.monotonic() + minutes * 60
        while time.monotonic() < deadline:
            if self.first_tables_arrived(agent_context_id):
                return True
            time.sleep(self.poll)
        return False

    def save(self, values: dict[str, str]) -> None:
        if self.ssm is None:
            return
        for key, value in values.items():
            if value:
                self.ssm.put_parameter(Name=f"/{self.project}/{self.environment}/context/{key}", Value=value,
                                       Type="String", Overwrite=True)

    def up(self) -> None:
        if not self.enabled():
            self.log("AWS Context layer is not enabled (no context/* roles in SSM -- set enable_aws_context in bootstrap "
                     "and apply 30-agents). Nothing to do.")
            return
        self.ensure_discovery()
        connection_id = self.ensure_connection()
        ac = self.ensure_agent_context(connection_id)
        self.save({"connection_id": connection_id, "agent_context_id": ac["id"], "agent_context_arn": ac.get("arn", ""),
                   "mcp_server_url": ac.get("mcpServerUrl", "")})
        if self.wait_for_first_ingestion(ac["id"]):
            self.log("  first tables are searchable")
        else:
            self.log("  ingestion has not produced results yet -- wait a few minutes, then run `context_ctl status`")
        self.log(f"agent context {ac['id']} is ACTIVE; MCP endpoint: {ac.get('mcpServerUrl') or '(see the console Integration tab)'}")

    # --- teardown ---------------------------------------------------------------

    def teardown(self) -> int:
        failures = 0

        def attempt(what: str, fn, **kw) -> bool:
            nonlocal failures
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    fn(**kw)
                    self.log(f"  {what}")
                    return True
                except Exception as exc:
                    if _code(exc) == "ResourceNotFoundException":
                        self.log(f"  {what} (already gone)")
                        return True
                    # the connection cannot be deleted while data is still being removed from the agent context
                    if _code(exc) == "ConflictException" and time.monotonic() < deadline:
                        time.sleep(self.poll)
                        continue
                    failures += 1
                    self.log(f"  FAILED {what}: {exc}")
                    return False

        ac = self.agent_context()
        if ac:
            if attempt(f"delete agent context {ac['id']}", self.ctx.delete_agent_context, agentContextId=ac["id"]):
                self._wait("agent context deletion", self.agent_context, gone=True)
        conn = self.connection()
        if conn:
            if attempt(f"delete connection {conn['id']}", self.ctx.delete_connection, connectionId=conn["id"], deletionMode="DELETE"):
                self._wait("connection deletion", self.connection, gone=True)
        if not ac and not conn:
            self.log("  no AWS Context connection or agent context to remove")
        if self.ssm is not None:
            names = [f"/{self.project}/{self.environment}/context/{k}" for k in SSM_KEYS]
            try:
                self.ssm.delete_parameters(Names=names)
            except Exception as exc:  # leftover pointers are harmless but untidy
                self.log(f"  could not delete the SSM pointers: {exc}")
        return failures

    # --- inspection -------------------------------------------------------------

    def status(self) -> None:
        conn, ac = self.connection(), self.agent_context()
        self.log(f"connection {self.connection_name}: {conn['status'] if conn else 'absent'}")
        self.log(f"agent context {self.context_name}: {ac['status'] if ac else 'absent'}")
        if ac:
            self.log(f"  searchable: {'yes' if self.first_tables_arrived(ac['id']) else 'not yet'}")

    def search(self, query: str, agent_context_id: str | None = None) -> dict:
        aid = agent_context_id or (self.agent_context() or {}).get("id")
        if not aid:
            raise SystemExit("no agent context -- run `context_ctl up` first")
        return self.ctx.search_agent_context(agentContextId=aid, query=query, searchType="KEYWORD", maxResults=10)


def load_sql_guard():
    path = os.path.join(os.path.dirname(DATA_DIR), "sql_guard.py")
    spec = importlib.util.spec_from_file_location("sql_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["up", "status", "teardown", "plan", "search", "sql"])
    ap.add_argument("text", nargs="?", help="the query for `search`, the statement for `sql`")
    ap.add_argument("--project", default="datainsights")
    ap.add_argument("--environment", default=os.environ.get("DATAINSIGHTS_ENV", "dev"))
    args = ap.parse_args()

    import boto3

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or boto3.Session().region_name or "us-east-1"
    ctx = context_client(region)
    if args.action == "plan":
        layer = ContextLayer(params_or_empty(args), ctx=ctx, project=args.project, environment=args.environment, region=region,
                             account=os.environ.get("AWS_ACCOUNT_ID", "<account-id>"))
        print(json.dumps({"1_glue_PutCatalogDiscovery": {"Mode": "OPTED_IN"},
                          "2_context_CreateConnection": layer.connection_request(),
                          "3_context_CreateAgentContext": layer.agent_context_request("<connection-id from step 2>")}, indent=2))
        return
    account = boto3.client("sts").get_caller_identity()["Account"]
    found = params(args.project, args.environment)
    layer = ContextLayer(found, ctx=ctx, glue=boto3.client("glue"), ssm=boto3.client("ssm"), project=args.project,
                         environment=args.environment, account=account, region=region)
    if args.action == "up":
        layer.up()
    elif args.action == "status":
        layer.status()
    elif args.action == "teardown":
        sys.exit(1 if layer.teardown() else 0)
    elif args.action == "search":
        print(json.dumps(layer.search(args.text or "table"), indent=2, default=str))
    elif args.action == "sql":
        ac = layer.agent_context()
        if not ac or not found.get("context/connection_id"):
            raise SystemExit("no agent context -- run `context_ctl up` first")
        guard = load_sql_guard()
        safe = guard.check(args.text or "", allowed_databases=set(), restricted_columns=set(), max_rows=100,
                           allow_any_database=True)
        tables = [{"glueTableArn": f"arn:aws:glue:{region}:{account}:table/{d}/{t}"} for d, t in guard.table_refs(safe)]
        r = ctx.execute_sql(agentContextId=ac["id"], connectionId=found["context/connection_id"],
                            query={"sql": {"statement": safe, "tables": tables}})
        print(json.dumps(r, indent=2, default=str))


def params_or_empty(args) -> dict[str, str]:
    try:
        return params(args.project, args.environment)
    except Exception:
        return {}


if __name__ == "__main__":
    main()
