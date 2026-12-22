# AWS Context layer — bring-up, teardown, and the manual fallback

Status: **NOT RUN against AWS.** Everything here is built and unit-tested
against the real service model, but no call has been made to a live account.

AWS Context (GA December 2026; us-east-1, us-west-2, eu-west-1) reads the
**Glue Data Catalog** metadata of the lake and gives agents three tools:
*search*, *traverse* (relationships) and *execute SQL*. It is **opt-in**
(CLAUDE.md: AWS-native AI stays off unless the owner turns it on) and only in
the owner's sandbox.

## What is automated, what is not

| Piece | How | Why |
|---|---|---|
| Ingestion role (trusted by Glue) and data-access role (trusted by Context) | Terraform, `30-agents`, `enable_aws_context = true` | normal IAM |
| Lake Formation grants for the data-access role (restricted columns excluded) | Terraform | same grants as the tools Lambda |
| Business wording on Glue tables/columns | Terraform, `20-data-mesh` (from `catalog_spec.json`) | Context indexes those comments |
| Gateway tools `search_context`, `traverse_context`, `execute_sql` | Terraform (Lambda + Gateway target) | `AgenticRetrieve` is never called and is explicitly denied |
| **Glue auto-discovery opt-in, Context connection, agent context** | **`python -m datainsights.deploy.context_ctl`** (platform stage `context`) | **Terraform and CloudFormation have no resource for these** |

## One click (normal path)

1. In `infra/terraform/bootstrap/terraform.tfvars` set `enable_aws_context = true`
   and apply bootstrap through HCP Terraform (it passes the flag to `30-agents`).
2. Actions → **platform** → *Run workflow* → `up`. The `agents` job applies
   `30-agents` (roles) and then runs stage `context`, which:
   1. opts Glue catalog discovery in (needs boto3 ≥ 1.44.23 — `requirements-context.txt`;
      otherwise it prints the console step below and carries on),
   2. creates the connection `<project>-<env>-glue` and waits for ACTIVE,
   3. creates the agent context `<project>-<env>-context` (built-in *Data* ontology, trace analysis off),
   4. writes ids to SSM `/<project>/<env>/context/{connection_id,agent_context_id,agent_context_arn,mcp_server_url}`.
3. The first ingestion can take minutes; the smoke test tolerates "not there yet".

Run it by hand any time (idempotent):

```
python -m datainsights.deploy.context_ctl plan        # prints the exact requests, touches nothing
python -m datainsights.deploy.context_ctl up
python -m datainsights.deploy.context_ctl status
python -m datainsights.deploy.context_ctl search "customer"
python -m datainsights.deploy.context_ctl sql 'select * from "<db>"."<table>" limit 5'
```

## Tear down (so nothing bills while idle)

Actions → **platform** → *Run workflow* → `down`. The first step is
`context_ctl teardown` (agent context, then the connection with
`deletionMode=DELETE`, then the SSM pointers), followed by the usual
HCP destroys 30 → 20 → 10.

> **Do not destroy the workspaces directly in the HCP UI first.** The connection
> and agent context live outside Terraform, so they would be left behind.
> If that happens, run `context_ctl teardown`, or delete them in the console
> (below). Delete the agent context **before** its connection.

## Manual fallback (console) — if the script cannot run

Region: one of the three above. Do the Terraform roles first
(`enable_aws_context = true`, apply `30-agents`), then:

1. **Glue → Data Catalog settings → auto-discovery**: opt in.
   (CLI: `aws glue put-catalog-discovery --mode OPTED_IN` on a recent CLI.)
2. **AWS Context console → Connections → Create connection → AWS Glue Data Catalog.**
   Name `<project>-<env>-glue`. Scope: the Glue service.
   Ingestion role: `<project>-<env>-context-ingestion`.
   Data-access role: `<project>-<env>-context-data-access` (cannot be changed later).
3. Wait until the connection is **Active**.
4. **Agent context → Create.** Name `<project>-<env>-context`, attach the
   connection with the built-in **Data** ontology, leave trace analysis off.
5. Copy the connection id and agent-context id into SSM (String):
   `/<project>/<env>/context/connection_id` and `.../agent_context_id`
   (the Gateway tools read them; without them they answer "not provisioned").
6. Check: **Agent context → Test** (search for a table name), or
   `context_ctl search "<table>"`.

Manual teardown: delete the **agent context**, wait until it is gone, delete the
**connection** (choose *delete data*), delete the three SSM parameters, then run
`down` (or destroy the workspaces).

`context_ctl plan` prints the same requests as JSON if you prefer
CloudFormation-less CLI/SDK calls over the console.

## Cost and safety notes

* Idle cost is low; the cost is mostly search/SQL calls and ingestion volume.
  `down` removes it all. Check the account's Cost Explorer after the first run
  — **NOT VERIFIED**.
* Names, descriptions and column names in the catalog are visible to every
  reader of the agent context — keep sensitive wording out of Glue comments.
* `ExecuteSql` has its own limits (30 s, 2 concurrent per account, 50,000 rows,
  5 MiB). The tool adds the repository's SQL guard first: single SELECT,
  allow-listed databases, restricted columns refused, LIMIT enforced.
* The Lambda carries the Context service model in `botocore_data/` (see its
  `NOTICE.md`) so it works with the Lambda runtime's own boto3.
