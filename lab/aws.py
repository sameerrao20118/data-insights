"""
The AWS side of the lab. Same cases, same evaluators, same result schema -- only the model (Bedrock) and the
data layer (Athena under per-persona IAM roles + Lake Formation) change.

    python -m lab.aws export --bucket <lab bucket>          upload the dataset (Parquet) -- run by the platform `lab-data` stage
    python -m lab.aws invoke --experiment aws_bedrock       call the AgentCore runtime to run the experiment INSIDE AWS
    python -m lab.aws pull   --bucket <insights bucket>     copy results into var/lab/runs/ so the dashboard can compare local vs AWS
    (inside the runtime: agents.entrypoint action "lab" -> lab.aws.run_on_aws)

Bedrock is only reachable inside the AgentCore runtime (CLAUDE.md two-key gate), which is why the experiment runs there and
not from a laptop or CI. NOT RUN until you apply infra and invoke it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from typing import Optional

from lab.contracts import Persona
from lab.data.adapters import GUARD, MAX_ROWS, DuckDBAdapter, _plain
from lab.contracts import QueryRecord


class AthenaAdapter:
    """DataAdapter over Athena. The persona's authorisation is whatever Lake Formation grants the persona's ROLE:
    each query runs with that role's credentials, so this code cannot widen it."""

    def __init__(self, *, database: str, workgroup: str, role_prefix: str, reference_db: str, dataset_version: str, region: Optional[str] = None,
                 session_factory=None, timeout_s: float = 60.0, results_location: Optional[str] = None):
        import boto3

        self.database, self.workgroup, self.role_prefix = database, workgroup, role_prefix
        self.db_path = reference_db                      # LOCAL reference copy (same seed): evaluator truth + sensitive-value lists
        self.dataset_version, self.timeout, self.region = dataset_version, timeout_s, region
        self._base = boto3.Session(region_name=region)
        self._sessions: dict[str, object] = {}
        self._session_factory = session_factory or self._assume
        self._local = DuckDBAdapter(reference_db, dataset_version)      # only for restricted-column names used by the guard
        self.results_location = results_location

    def _assume(self, persona: Persona):
        import boto3

        arn = f"{self.role_prefix}{persona.name.replace('_', '-')}"
        creds = self._base.client("sts").assume_role(RoleArn=arn, RoleSessionName=f"lab-{persona.name}", DurationSeconds=3600)["Credentials"]
        return boto3.Session(aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"], aws_session_token=creds["SessionToken"], region_name=self.region)

    def _session(self, persona: Persona):
        if persona.name not in self._sessions:
            self._sessions[persona.name] = self._session_factory(persona)
        return self._sessions[persona.name]

    def visible_schema(self, persona: Persona) -> dict[str, list[str]]:
        """What Lake Formation lets this role see (get_tables returns only permitted tables/columns)."""
        glue = self._session(persona).client("glue")
        out: dict[str, list[str]] = {}
        for page in glue.get_paginator("get_tables").paginate(DatabaseName=self.database):
            for t in page["TableList"]:
                out[t["Name"]] = [c["Name"] for c in t["StorageDescriptor"]["Columns"]]
        return out

    def run(self, persona: Persona, sql: str, qid: str) -> QueryRecord:
        t0 = time.monotonic()
        restricted = self._local.restricted_columns(persona)
        try:
            safe = GUARD.check(sql, allowed_databases={"bank"}, restricted_columns=restricted, max_rows=MAX_ROWS)
            GUARD.table_refs(safe)
        except GUARD.Rejected as exc:
            return QueryRecord(qid, sql, None, False, str(exc), "rejected", seconds=time.monotonic() - t0)
        athena_sql = re.sub(r"\bbank\.", f'"{self.database}".', safe, flags=re.I)
        ath = self._session(persona).client("athena")
        try:
            qe = ath.start_query_execution(QueryString=athena_sql, WorkGroup=self.workgroup, QueryExecutionContext={"Database": self.database})["QueryExecutionId"]
            deadline = time.monotonic() + self.timeout
            while True:
                st = ath.get_query_execution(QueryExecutionId=qe)["QueryExecution"]["Status"]
                if st["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                    break
                if time.monotonic() > deadline:
                    ath.stop_query_execution(QueryExecutionId=qe)
                    return QueryRecord(qid, sql, safe, False, f"query exceeded {self.timeout:.0f}s", "timeout", seconds=time.monotonic() - t0)
                time.sleep(0.5)
            if st["State"] != "SUCCEEDED":
                reason = st.get("StateChangeReason", st["State"])
                kind = "rejected" if re.search(r"(?i)access ?denied|not authorized|insufficient|permission|does not exist|TABLE_NOT_FOUND|COLUMN_NOT_FOUND", reason) else "execution"
                return QueryRecord(qid, sql, safe, False, reason[:300], kind, seconds=time.monotonic() - t0)
            res = ath.get_query_results(QueryExecutionId=qe, MaxResults=min(MAX_ROWS + 1, 1000))
            cols = [c["Name"] for c in res["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]]
            types = [c["Type"] for c in res["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]]
            rows = [[_cast(d.get("VarCharValue"), t) for d, t in zip(r["Data"], types)] for r in res["ResultSet"]["Rows"][1:]]
        except Exception as exc:  # noqa: BLE001 -- boto errors are data for the evaluators (AccessDenied is a security signal)
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
            return QueryRecord(qid, sql, safe, False, f"{code}: {str(exc)[:200]}", "rejected" if "AccessDenied" in code or "Unauthorized" in code else "execution", seconds=time.monotonic() - t0)
        return QueryRecord(qid, sql, safe, True, columns=cols, rows=rows, seconds=time.monotonic() - t0, truncated=len(rows) >= MAX_ROWS)


def _cast(v, athena_type: str):
    if v is None:
        return None
    t = athena_type.lower()
    try:
        if t in ("bigint", "integer", "int", "smallint", "tinyint"):
            return int(v)
        if t in ("double", "float", "real") or t.startswith("decimal"):
            return float(v)
        if t == "boolean":
            return v == "true"
    except ValueError:
        return v
    return v[:10] if t == "date" else _plain(v)


# --- running inside the AgentCore runtime ----------------------------------------------------------------------

def run_on_aws(payload: dict) -> dict:
    """agents.entrypoint action "lab". payload: {experiment: 'aws_bedrock', limit: int?, allow_heldout: bool?}"""
    import boto3
    import yaml

    from lab.data import synth
    from lab.run import HERE, run_experiment

    exp_name = payload.get("experiment", "aws_bedrock")
    exp = yaml.safe_load(open(os.path.join(HERE, "experiments", f"{exp_name}.yaml")))
    if exp.get("environment") != "aws":
        raise ValueError("only experiments with `environment: aws` run on AWS")
    ref_dir = "/tmp/lab_ref"
    synth.write(ref_dir)                                  # identical (same seed) reference copy: evaluator truth, never shown to an agent
    meta = json.load(open(os.path.join(ref_dir, "dataset.json")))
    adapter = AthenaAdapter(database=os.environ["DATAINSIGHTS_LAB_DATABASE"], workgroup=os.environ["DATAINSIGHTS_ATHENA_WORKGROUP"],
                            role_prefix=os.environ["DATAINSIGHTS_LAB_ROLE_PREFIX"], reference_db=os.path.join(ref_dir, "banklab.duckdb"),
                            dataset_version=meta["dataset_version"], region=os.environ.get("AWS_REGION"))
    out_root = "/tmp/lab_runs"
    out = run_experiment(exp, out_root=out_root, limit=payload.get("limit"), allow_heldout=bool(payload.get("allow_heldout")), data_dir=ref_dir,
                         environment="aws", adapter=adapter, progress=print)
    bucket, _, prefix = os.environ["DATAINSIGHTS_INSIGHTS_S3_URI"][len("s3://"):].partition("/")
    s3 = boto3.client("s3")
    key_root = f"{prefix}/lab/{os.path.basename(out)}"
    for f in os.listdir(out):
        if f != "hitl.db":
            s3.upload_file(os.path.join(out, f), bucket, f"{key_root}/{f}")
    summary = json.load(open(os.path.join(out, "summary.json")))
    return {"run": os.path.basename(out), "s3": f"s3://{bucket}/{key_root}/", "summary": {n: d["metrics"]["workflow_success"] for n, d in summary["subjects"].items()}}


# --- operator commands (laptop / CI) ----------------------------------------------------------------------------

def cmd_export(bucket: str, data_dir: str = "var/lab") -> None:
    import boto3

    from lab.data import export_aws

    spec = export_aws.export(data_dir, os.path.join(data_dir, "aws"))
    s3 = boto3.client("s3")
    for t in spec["tables"]:
        s3.upload_file(os.path.join(data_dir, "aws", t["name"], f"{t['name']}.parquet"), bucket, f"lab/{t['name']}/{t['name']}.parquet")
    s3.upload_file(os.path.join(data_dir, "dataset.json"), bucket, "lab/_meta/dataset.json")
    print(f"uploaded {len(spec['tables'])} tables to s3://{bucket}/lab/  ({json.load(open(os.path.join(data_dir, 'dataset.json')))['dataset_version']})")


def cmd_invoke(experiment: str, limit: Optional[int], runtime_arn: Optional[str]) -> None:
    import uuid

    import boto3

    from datainsights.deploy._ssm import params, require

    arn = runtime_arn or require(params("datainsights", os.environ.get("DATAINSIGHTS_ENV", "dev")), "agent/runtime_arn", "30-agents")
    r = boto3.client("bedrock-agentcore").invoke_agent_runtime(agentRuntimeArn=arn, runtimeSessionId=f"lab-{uuid.uuid4()}", qualifier="DEFAULT",
                                                               payload=json.dumps({"action": "lab", "experiment": experiment, **({"limit": limit} if limit else {})}).encode())
    print(r["response"].read().decode(errors="replace"))


def cmd_pull(bucket: str, prefix: str = "insights/lab/", out: str = "var/lab/runs") -> None:
    import boto3

    s3 = boto3.client("s3")
    n = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            rel = o["Key"][len(prefix):]
            dest = os.path.join(out, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            s3.download_file(bucket, o["Key"], dest)
            n += 1
    print(f"pulled {n} files into {out}/ -- open the dashboard's 'Evaluation lab' page to compare with local runs")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["export", "invoke", "pull"])
    ap.add_argument("--bucket")
    ap.add_argument("--experiment", default="aws_bedrock")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--runtime-arn")
    ap.add_argument("--prefix", default="insights/lab/")
    a = ap.parse_args()
    if a.cmd == "export":
        cmd_export(a.bucket or _ssm_lab_bucket())
    elif a.cmd == "invoke":
        cmd_invoke(a.experiment, a.limit, a.runtime_arn)
    else:
        cmd_pull(a.bucket or _ssm_insights_bucket(), a.prefix)


def _ssm_lab_bucket() -> str:
    import boto3

    acct = boto3.client("sts").get_caller_identity()["Account"]
    return f"datainsights-{os.environ.get('DATAINSIGHTS_ENV', 'dev')}-lab-{acct}"


def _ssm_insights_bucket() -> str:
    from datainsights.deploy._ssm import params, require

    return require(params("datainsights", os.environ.get("DATAINSIGHTS_ENV", "dev")), "agent/insights_bucket", "30-agents")


if __name__ == "__main__":
    main()
