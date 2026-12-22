# infra/

Terraform for the AWS sandbox, deployed through HCP Terraform (VCS-driven
workspaces, keyless OIDC to AWS) and brought **up or down with one click**:
GitHub Actions → `platform` → `up` | `down` (`datainsights/deploy/platform_ctl.py`).
**Runbook, costs, and what is verified vs not run: [docs/aws_deployment.md](../docs/aws_deployment.md).**

```
terraform/
  bootstrap/            run once locally: HCP project + workspaces, AWS OIDC roles (plan=read-only, apply=admin),
                        GitHub OIDC + the platform role the one-click workflow uses
  stacks/10-foundation  VPC, KMS, lake buckets per domain, Athena, ECR, Lake Formation, budget
  stacks/20-data-mesh   Glue DBs/tables/DQ/jobs per domain (lake_tables.json); SMUS domain, producer/consumer/
                        governance projects, glossaries + metadata form types (catalog_spec.json)
  stacks/30-agents      AgentCore Runtime, Gateway (MCP) + tools Lambda, Memory, guardrail, ledger, insights bucket
  modules/              secure_bucket, network, lake_domain, smus, agent_runtime, agent_gateway
glue/curate_domain.py   the Glue 5.1 curation job (raw CSV -> contract-typed, DQ-checked Parquet)
lambda/marketplace_tools  the Gateway's MCP tools (semantic layer, guarded SQL, NBA worklist)
```

`stacks/20-data-mesh/lake_tables.json` and `catalog_spec.json` are generated, never hand-edited:
`python -m datainsights.deploy.lake_contract` and `python -m datainsights.deploy.catalog_spec`
(CI fails if either is stale). The marketplace itself is defined in `config/marketplace.yaml`.
