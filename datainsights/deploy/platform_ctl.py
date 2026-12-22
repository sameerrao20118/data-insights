"""
One command (one click in GitHub Actions) to bring the whole AWS sandbox up
or down, in the right order, through HCP Terraform:

    python -m datainsights.deploy.platform_ctl up --image-tag <sha>
    python -m datainsights.deploy.platform_ctl up --stages foundation,mesh,data,marketplace
    python -m datainsights.deploy.platform_ctl down

UP     foundation   HCP apply  10-foundation   VPC, KMS, lake buckets, Athena, ECR, Lake Formation, budget
       mesh         HCP apply  20-data-mesh    Glue + DQ per domain, SMUS domain, projects, glossaries, form types
       data         local      generate the synthetic data, upload the allow-listed files, run Glue curation
       marketplace  local      publish data products, enrich assets, subscribe + approve (marketplace.py)
       agents       HCP apply  30-agents       AgentCore Runtime + Gateway (MCP) + Memory, with --image-tag
       context      local      AWS Context connection + agent context over the Glue catalog (context_ctl);
                               a no-op unless `enable_aws_context = true` created its roles. No Terraform
                               resource exists for it -- manual steps: docs/aws_context_runbook.md
       smoke        local      one whole-book agent run + the Gateway's MCP tools/list (+ search_context)
DOWN   context teardown, marketplace teardown, then HCP destroy 30 -> 20 -> 10 (a workspace with nothing in it is skipped).

The image is built between `marketplace` and `agents` by the workflow
(.github/workflows/platform.yml); run locally, pass --image-tag of an image
already pushed. Every HCP run is queued with auto-apply, so nothing waits for
a Confirm click; VCS-triggered runs still wait, as configured in bootstrap.

Needs: TF_API_TOKEN, TFC_ORGANIZATION, AWS credentials (the GitHub platform
role in CI). NOT RUN against AWS or HCP Terraform until you run it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid

from datainsights.deploy.hcp import Hcp

UP_STAGES = ["foundation", "mesh", "data", "marketplace", "agents", "context", "smoke"]
LAB_STAGES = ["lab-data", "lab"]          # opt-in: never part of the default `up` (a Bedrock-backed lab run costs money)
ALL_STAGES = UP_STAGES + LAB_STAGES
WORKSPACE = {"foundation": "10-foundation", "mesh": "20-data-mesh", "agents": "30-agents"}


def ws_name(project: str, stack: str) -> str:
    return f"{project}-{stack}"


def plan_up(stages: list[str], image_tag: str | None) -> list[tuple[str, str]]:
    """[(kind, stage)] in execution order -- kind is hcp | local."""
    unknown = [s for s in stages if s not in ALL_STAGES]
    if unknown:
        raise SystemExit(f"unknown stage(s) {unknown}; choose from {ALL_STAGES}")
    if "agents" in stages and not image_tag:
        raise SystemExit("stage `agents` needs --image-tag (the git sha the image workflow pushed)")
    return [("hcp" if s in WORKSPACE else "local", s) for s in ALL_STAGES if s in stages]


def plan_down() -> list[tuple[str, str]]:
    return [("local", "context-teardown"), ("local", "marketplace-teardown"), ("hcp", "agents"), ("hcp", "mesh"), ("hcp", "foundation")]


def _py(*args: str) -> None:
    print(f"  $ python {' '.join(args)}")
    subprocess.run([sys.executable, *args], check=True)


def run_local(stage: str, args) -> None:
    common = ["--environment", args.environment]
    if stage == "data":
        _py("-m", "data_generator.fdm.generate_fdm", "--seed", "42")
        _py("-m", "data_generator.fdm.generate_fdm_events")
        _py("-m", "datainsights.deploy.publish_raw", "--curate", *common)
    elif stage == "marketplace":
        _py("-m", "datainsights.deploy.marketplace", "up", *common)
    elif stage == "context":
        _py("-m", "datainsights.deploy.context_ctl", "up", *common)
    elif stage == "lab-data":
        _py("-m", "lab.aws", "export")
    elif stage == "lab":
        _py("-m", "lab.aws", "invoke", "--experiment", getattr(args, "lab_experiment", "aws_bedrock"), "--limit", str(getattr(args, "lab_limit", 10)))
    elif stage == "context-teardown":
        # FIRST on the way down: the connection/agent context live outside Terraform, so
        # destroying the workspaces alone would leave them (and their roles' dependants) behind.
        try:
            _py("-m", "datainsights.deploy.context_ctl", "teardown", *common)
        except subprocess.CalledProcessError:
            print("  context teardown reported failures -- continuing; delete leftovers per docs/aws_context_runbook.md")
    elif stage == "marketplace-teardown":
        try:
            _py("-m", "datainsights.deploy.marketplace", "teardown", *common)
        except subprocess.CalledProcessError:
            # keep going: a half-torn-down marketplace is what the destroy
            # below may trip on, and its error names the leftover resource
            print("  marketplace teardown reported failures -- continuing with destroy")
    elif stage == "smoke":
        smoke(args.project, args.environment)


def smoke(project: str, environment: str) -> None:
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    from datainsights.deploy._ssm import params, require

    found = params(project, environment)
    arn = require(found, "agent/runtime_arn", "30-agents")
    resp = boto3.client("bedrock-agentcore").invoke_agent_runtime(
        agentRuntimeArn=arn, runtimeSessionId=f"platform-smoke-{uuid.uuid4()}",
        payload=json.dumps({"action": "book", "top": 3}).encode(), qualifier="DEFAULT")
    print("  agent book run:", resp["response"].read()[:400].decode(errors="replace"))

    url = found.get("agent/gateway_url")
    if url:
        session = boto3.Session()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        req = AWSRequest(method="POST", url=url, data=body,
                         headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        SigV4Auth(session.get_credentials(), "bedrock-agentcore", session.region_name).add_auth(req)
        import urllib.request

        with urllib.request.urlopen(urllib.request.Request(url, data=body.encode(), headers=dict(req.headers),
                                                           method="POST")) as r:
            print("  gateway tools/list:", r.read()[:600].decode(errors="replace"))

        if found.get("context/agent_context_id"):  # only when the `context` stage ran; never fails the smoke
            call = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "marketplace___search_context",
                                          "arguments": {"query": "customer", "max_results": 3}}})
            req = AWSRequest(method="POST", url=url, data=call,
                             headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
            SigV4Auth(session.get_credentials(), "bedrock-agentcore", session.region_name).add_auth(req)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=call.encode(), headers=dict(req.headers),
                                                                   method="POST")) as r:
                    print("  gateway search_context:", r.read()[:600].decode(errors="replace"))
            except Exception as exc:  # noqa: BLE001 -- informational probe
                print(f"  gateway search_context not answered ({exc}); ingestion may still be running")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["up", "down", "plan"])
    ap.add_argument("--stages", default=",".join(UP_STAGES))
    ap.add_argument("--image-tag")
    ap.add_argument("--lab-experiment", default="aws_bedrock")
    ap.add_argument("--lab-limit", type=int, default=10, help="cases per lab run; keep small (AgentCore sync invocation limits are unverified)")
    ap.add_argument("--project", default="datainsights")
    ap.add_argument("--environment", default=os.environ.get("DATAINSIGHTS_ENV", "dev"))
    ap.add_argument("--organization", default=os.environ.get("TFC_ORGANIZATION"))
    args = ap.parse_args()

    steps = plan_down() if args.action == "down" else plan_up(args.stages.split(","), args.image_tag)
    if args.action == "plan":
        for kind, stage in steps:
            print(f"{kind:6} {stage}")
        return
    if not args.organization:
        raise SystemExit("set TFC_ORGANIZATION (or --organization)")
    hcp = Hcp(args.organization)
    for kind, stage in steps:
        print(f"== {args.action} {stage}")
        if kind == "local":
            run_local(stage, args)
            continue
        name = ws_name(args.project, WORKSPACE[stage])
        if args.action == "up" and stage == "agents":
            hcp.set_var(hcp.workspace(name)["id"], "agent_image_tag", args.image_tag)
        hcp.apply(name, f"platform {args.action} ({stage})", destroy=args.action == "down")
    print(f"platform {args.action}: done")


if __name__ == "__main__":
    main()
