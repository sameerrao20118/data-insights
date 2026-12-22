"""
The data-marketplace tools behind the AgentCore Gateway (MCP). Every agent
or app that connects to the Gateway sees these as MCP tools:

  search_data_products   live SMUS marketplace search (published listings)
  describe_data_product  README, contract, relationships, columns -- from the semantic layer
  explain_term           a business term: definition and the assets/columns that carry it
  query_data_product     read-only SQL, checked by sql_guard before Athena runs it
  get_nba_recommendations the NBA agents' latest worklist (their own data product)

The Gateway calls this Lambda with the tool's arguments as the event and
the tool name in context.client_context.custom["bedrockAgentCoreToolName"]
as "<target>___<tool>". Standard library + boto3 (in the Lambda runtime).

NOT RUN until 30-agents applies. Access: Lake Formation grants this role
SELECT on the consumer's tables with restricted columns excluded
(modules/agent_gateway); sql_guard only makes the failure readable.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time

import boto3

from sql_guard import Rejected, check, table_refs

_s3 = boto3.client("s3")
_spec_cache: dict | None = None


def _env_set(name: str) -> set[str]:
    return {v.strip() for v in os.environ.get(name, "").split(",") if v.strip()}


def _spec() -> dict:
    global _spec_cache
    if _spec_cache is None:
        bucket, _, key = os.environ["CATALOG_SPEC_URI"][len("s3://"):].partition("/")
        _spec_cache = json.loads(_s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    return _spec_cache


def search_data_products(query: str = "", **_) -> dict:
    try:
        dz = boto3.client("datazone")
        resp = dz.search_listings(domainIdentifier=os.environ["SMUS_DOMAIN_ID"], searchText=query or "*", maxResults=20)
        out = []
        for item in resp.get("items", []):
            listing = item.get("dataProductListing") or item.get("assetListing") or {}
            out.append({"name": listing.get("name"), "kind": "data product" if "dataProductListing" in item else "asset",
                        "description": (listing.get("description") or "")[:300], "listing_id": listing.get("listingId")})
        return {"source": "SMUS marketplace", "results": out}
    except Exception as exc:  # marketplace unreachable: answer from the semantic layer, and say so
        q = (query or "").lower()
        out = [{"name": n, "kind": "data product", "description": p["description"]}
               for n, p in _spec()["data_products"].items() if q in n.lower() or q in p["description"].lower()]
        return {"source": f"semantic layer (marketplace search failed: {type(exc).__name__})", "results": out}


def describe_data_product(name: str, **_) -> dict:
    spec = _spec()
    if name in spec["data_products"]:
        p = spec["data_products"][name]
        return {"data_product": name, **p,
                "assets": {t: spec["assets"][f"{p['domain']}.{t}"]["readme"] for t in p["assets"]}}
    for key, a in spec["assets"].items():
        if name in (key, a["table"]):
            cols = {c: v["description"] for c, v in a["columns"].items() if not v["restricted"]}
            return {"asset": key, "readme": a["readme"], "contract": a["contract"],
                    "relationships": a["relationships"], "columns": cols}
    return {"error": f"no data product or asset named {name!r}", "known": sorted(spec["data_products"])}


def explain_term(term: str, **_) -> dict:
    spec = _spec()
    for glossary, terms in spec["glossaries"].items():
        for t, definition in terms.items():
            if t.lower() == term.lower():
                carriers = sorted(k for k, a in spec["assets"].items() if t in a["terms"])
                return {"term": t, "glossary": glossary, "definition": definition, "assets": carriers}
    return {"error": f"no glossary term {term!r}"}


def query_data_product(sql: str, **_) -> dict:
    try:
        safe = check(sql, allowed_databases=_env_set("ALLOWED_DATABASES"),
                     restricted_columns=_env_set("RESTRICTED_COLUMNS"), max_rows=int(os.environ.get("MAX_ROWS", "100")))
    except Rejected as exc:
        return {"rejected": str(exc), "sql": sql}
    athena = boto3.client("athena")
    qid = athena.start_query_execution(QueryString=safe, WorkGroup=os.environ["ATHENA_WORKGROUP"])["QueryExecutionId"]
    deadline = time.monotonic() + 50
    while True:
        st = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if st["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        if time.monotonic() > deadline:
            athena.stop_query_execution(QueryExecutionId=qid)
            return {"error": "query timed out after 50s", "sql": safe}
        time.sleep(1)
    if st["State"] != "SUCCEEDED":
        return {"error": st.get("StateChangeReason", st["State"]), "sql": safe}
    rows = athena.get_query_results(QueryExecutionId=qid)["ResultSet"]["Rows"]
    values = [[c.get("VarCharValue") for c in r["Data"]] for r in rows]
    header, data = (values[0], values[1:]) if values else ([], [])
    return {"sql": safe, "columns": header, "rows": data, "row_count": len(data), "query_id": qid}


def get_nba_recommendations(rm_id: str = "", top: int = 10, **_) -> dict:
    bucket, _, prefix = os.environ["INSIGHTS_S3_URI"][len("s3://"):].partition("/")
    try:
        body = _s3.get_object(Bucket=bucket, Key=f"{prefix}/latest/fdm_rm_worklist.csv")["Body"].read().decode()
    except _s3.exceptions.NoSuchKey:
        return {"error": "no worklist yet -- run the NBA agent's book action first"}
    keep = ["rank", "prty_id", "relationship_manager_id", "segment", "sector", "nba_category",
            "indicative_revenue_eur", "why_now", "recommended_action"]
    rows = [r for r in csv.DictReader(io.StringIO(body)) if not rm_id or r.get("relationship_manager_id") == rm_id]
    return {"recommendations": [{k: r.get(k) for k in keep} for r in rows[: max(1, min(int(top), 50))]],
            "total": len(rows)}


# --- AWS Context tools (search / traverse / execute_sql) --------------------------
# Only these three Context operations are ever called. AgenticRetrieve (an LLM
# inside the service) is deliberately absent, and the IAM policy denies it too.

_ctx_cache: dict | None = None
_ctx_client = None


def _context_ids() -> dict | None:
    """agent_context_id / connection_id from SSM (written by context_ctl); None if not provisioned."""
    global _ctx_cache
    if _ctx_cache is None:
        prefix = os.environ.get("CONTEXT_SSM_PREFIX", "")
        if not prefix:
            return None
        ssm = boto3.client("ssm")
        got = {}
        for key in ("agent_context_id", "connection_id"):
            try:
                got[key] = ssm.get_parameter(Name=f"{prefix}/{key}")["Parameter"]["Value"]
            except ssm.exceptions.ParameterNotFound:
                return None
        _ctx_cache = got
    return _ctx_cache


def _context():
    global _ctx_client
    if _ctx_client is None:
        _ctx_client = boto3.client("context")  # model vendored in botocore_data/ (AWS_DATA_PATH)
    return _ctx_client


_NOT_PROVISIONED = {"error": "AWS Context is not provisioned in this environment -- run the platform "
                             "'context' stage (docs/aws_context_runbook.md)"}


def search_context(query: str, max_results: int = 10, **_) -> dict:
    ids = _context_ids()
    if not ids:
        return dict(_NOT_PROVISIONED)
    out = _context().search_agent_context(agentContextId=ids["agent_context_id"], query=query,
                                          searchType="AUTO", maxResults=max(1, min(int(max_results), 25)))
    out.pop("ResponseMetadata", None)
    return json.loads(json.dumps(out, default=str))


def traverse_context(node_id: str, direction: str = "BOTH", max_depth: int = 1, **_) -> dict:
    ids = _context_ids()
    if not ids:
        return dict(_NOT_PROVISIONED)
    strategy = {"direction": direction.upper() if direction.upper() in ("INCOMING", "OUTGOING", "BOTH") else "BOTH",
                "maxDepth": max(1, min(int(max_depth), 3))}
    out = _context().traverse_agent_context(agentContextId=ids["agent_context_id"], nodeId=node_id,
                                            traversalStrategy=strategy)
    out.pop("ResponseMetadata", None)
    return json.loads(json.dumps(out, default=str))


def _cell(v: dict):
    for k in ("stringValue", "longValue", "doubleValue", "booleanValue", "jsonValue"):
        if k in v:
            return v[k]
    if "blobValue" in v:
        return "<blob>"
    return None  # nullValue / unknown


def execute_sql(sql: str, **_) -> dict:
    ids = _context_ids()
    if not ids:
        return dict(_NOT_PROVISIONED)
    try:
        safe = check(sql, allowed_databases=_env_set("ALLOWED_DATABASES"),
                     restricted_columns=_env_set("RESTRICTED_COLUMNS"), max_rows=int(os.environ.get("MAX_ROWS", "100")))
        refs = table_refs(safe)
    except Rejected as exc:
        return {"rejected": str(exc), "sql": sql}
    region, account = os.environ["AWS_REGION"], os.environ["ACCOUNT_ID"]
    tables = [{"glueTableArn": f"arn:aws:glue:{region}:{account}:table/{db}/{tbl}"} for db, tbl in refs]
    out = _context().execute_sql(agentContextId=ids["agent_context_id"], connectionId=ids["connection_id"],
                                 query={"sql": {"statement": safe, "tables": tables}})
    cols = [c.get("name") for c in out.get("columnMetadata", [])]
    rows = [[_cell(v) for v in r.get("values", [])] for r in out.get("rows", [])]
    return {"sql": safe, "columns": cols, "rows": rows, "row_count": len(rows)}


TOOLS = {f.__name__: f for f in (search_data_products, describe_data_product, explain_term,
                                 query_data_product, get_nba_recommendations,
                                 search_context, traverse_context, execute_sql)}


def lambda_handler(event, context):
    full = ""
    try:
        full = context.client_context.custom["bedrockAgentCoreToolName"]
    except (AttributeError, KeyError, TypeError):
        full = (event or {}).pop("tool", "")  # direct test invocations
    tool = full.split("___", 1)[-1]
    if tool not in TOOLS:
        return {"error": f"unknown tool {tool!r}", "tools": sorted(TOOLS)}
    return TOOLS[tool](**(event or {}))
