# AWS sandbox — one click up, one click down

HCP Terraform → AWS foundation → data mesh + SMUS data marketplace → AgentCore (Runtime + Gateway + Memory)

Authorized by the project owner: provisioning in **your own AWS account**
through HCP Terraform (2026-10-23), and AWS-native AI inside that sandbox
(2026-11-24, see `CLAUDE.md`). Everything local (laptop, dashboard, CI,
tests) stays Ollama-only.

**Status: NOT RUN against AWS or HCP Terraform.**

- Every Terraform root passes `terraform validate` against the provider schemas, at the versions in the lock files: aws 6.74.0, awscc 1.111.0, tfe 0.84.0, archive 2.8.1.
- The Python paths pass the test suite with fakes. Every DataZone and Lake Formation request the marketplace script makes is validated against the real boto3 1.43.83 service model.
- Nothing has been planned against a real account, applied, built, pushed or invoked.

## The one click

**Actions → platform → Run workflow → `up`** (or `down`).

```
up    1 foundation    HCP apply 10-foundation  VPC (no NAT by default), KMS, a lake bucket per domain, Athena (1 GB/query cap),
                                               ECR, Lake Formation admins + LF-tags, budget
      2 mesh          HCP apply 20-data-mesh   per domain: Glue DB, contract-typed tables, Glue DQ rulesets, Glue 5.1 job
                                               SMUS V2 domain; producer, consumer and governance projects; the business
                                               glossaries and metadata form types (all from catalog_spec.json)
      3 data          workflow                 generate synthetic data, upload the allow-listed files, run Glue curation + DQ
      4 marketplace   workflow                 PUBLISH: grants, Glue data source, assets enriched (README, terms, forms),
                                               data products published. SUBSCRIBE: each consumer requests its products,
                                               auto-approved (simulated producer)
      5 image         workflow                 build ARM64, prove there's no data in it, push :<sha> (skipped if it exists)
      6 agents        HCP apply 30-agents      AgentCore Runtime (NBA agent), Gateway (MCP) + marketplace-tools Lambda,
                                               Memory, guardrail, run ledger, insights bucket
      7 smoke         workflow                 one whole-book agent run + the Gateway's MCP tools/list
down  marketplace teardown (subscriptions, products, assets, data sources) -> destroy 30 -> 20 -> 10
```

- `datainsights/deploy/platform_ctl.py` queues each HCP run with **auto-apply** and waits for it. Every apply and destroy still runs in HCP Terraform, with state and logs there.
- The same command works from a laptop: `python -m datainsights.deploy.platform_ctl up|down`.
- **`down` keeps only the bootstrap:** the HCP workspaces and two IAM roles, which cost nothing. The buckets, image registry and SMUS domain are deleted even if they hold content, because `ephemeral = true` by default.
- VCS pushes still queue normal runs that wait for a Confirm click. Run triggers are off (`chain_runs = false`), because the workflow orders the runs itself.

## The data marketplace (publish → subscribe)

`config/marketplace.yaml` says who publishes what and who subscribes to
what. `python -m datainsights.deploy.catalog_spec` compiles it, together
with the semantic layer, into `infra/terraform/stacks/20-data-mesh/catalog_spec.json`.
CI fails if that file is stale.

| From the semantic layer | Becomes in SMUS |
|---|---|
| `semantic_model.yaml` concepts + `marketplace.yaml` definitions | Glossary **"Banking concepts"** |
| `categories.yaml` | Glossary **"NBA categories"** |
| `entities_*.yaml` grain, key, as-of rule, provenance, owner, freshness | Metadata form **DataProductContract** on every asset |
| binding `joins` + any field named like another concept's key | Metadata form **DataRelationships** (cross-domain joins included) |
| binding field → column | Glossary terms on the asset; on its columns where the column form type exists |
| all of the above | The asset's **README** (description) |
| `marketplace.yaml` `data_products` | **Data products** bundling the assets, published |
| `marketplace.yaml` `consumers` | Consumer projects + subscription requests (`auto_approve: true` simulates the producer) |
| `marketplace.yaml` `restricted` | Flagged in form + README; the product is subscribable only by the listed consumers; Lake Formation excludes the column from the Gateway's tools |

**Seeded marketplace:**
- producers `kernel`, `lending`, `market-events`;
- products `party-and-accounts`, `lending-and-collateral`, `market-events`;
- consumers `nba-agents` (all three) and `rm-analytics` (lending + events only);
- a `governance` project that owns the glossaries and form types.

**A new data product from a new schema** takes no Python or Terraform
edit. Add the contract + binding (the onboarding kit proposes both), the
domain and the product to `marketplace.yaml`, regenerate the specs, and
push. A new domain needs nothing else: `10-foundation` derives its lake
buckets from the generated specs, so apply it before `20-data-mesh` (the
platform workflow does). A `check` block in 20-data-mesh fails the plan if
10-foundation is behind.

### The SMUS projects (all from `marketplace.yaml`)

Terraform creates every project; the marketplace script publishes into and
subscribes from them.

| Role | Comes from | Seeded |
|---|---|---|
| **Publisher** | each domain's `publisher_project` (default: the domain's own name) | `kernel`, `lending`, `market-events` |
| **Subscriber** | one per entry under `consumers` | `nba-agents`, `rm-analytics` |
| **Governance** (owns glossaries + form types) | `governance_project`; may be a publisher's name | `governance` |
| **The Gateway's view** | `agent_consumer`: whose subscriptions the Gateway tools can read | `nba-agents` |

The minimal **one publisher + one subscriber** layout is a config edit:

```yaml
governance_project: data-publisher        # the publisher also owns the glossaries
domains:
  kernel:        { publisher_project: data-publisher, ... }
  lending:       { publisher_project: data-publisher, ... }
  market_events: { publisher_project: data-publisher, ... }
consumers:
  nba-agents: { ... }                      # delete rm-analytics
```

Then `python -m datainsights.deploy.catalog_spec` and push. The compiler
refuses a layout that can't work: a project that both publishes and
subscribes, a governance project that subscribes, an `agent_consumer` that
isn't a consumer, or a name that isn't `[a-z0-9-]`.

Changing the layout on a running sandbox replaces projects. Run `down`, change
it, then `up`, rather than applying it over a live marketplace.

## AgentCore: what there is to experiment with

| Feature | Where | Try |
|---|---|---|
| **Runtime** | the NBA agent container | `python -m datainsights.deploy.invoke_agent --action book` (no LLM); `--prty-id PRTY00036` (Bedrock narration, billed) |
| **Gateway (MCP)** | `modules/agent_gateway`, AWS_IAM auth | Connect any MCP client with SigV4 to SSM `agent/gateway_url`. The tools are search / describe / explain_term / query (read-only, guarded) / get_nba_recommendations. |
| **Gateway semantic tool search** | `gateway_semantic_tool_search` (off by default) | Set `true` on 30-agents and apply |
| **Memory** | short-term, 7-day expiry | `DATAINSIGHTS_MEMORY_ID` is on the runtime. The runtime role can create and read events in it. |
| **Observability** | CloudWatch `/aws/bedrock-agentcore/...` | Enable CloudWatch Transaction Search once per account for the GenAI dashboard |
| **Data Agent** | SMUS portal → a project → notebook / Query Editor | Ask in business terms ("collateral value by sector"). It reads the glossaries, forms and READMEs generated above. Notebooks need `enable_nat_gateway = true`. |

What the Gateway's tools can read is exactly what the `nba-agents`
consumer subscribes to in `marketplace.yaml`, with restricted columns
excluded by Lake Formation. `sql_guard` additionally rejects anything
that isn't a single qualified SELECT on those databases.

## AWS Context layer (opt-in)

An optional semantic/context layer over the Glue catalog: AWS Context indexes
the table and column descriptions (written by `20-data-mesh` from
`catalog_spec.json`) and the Gateway exposes `search_context`,
`traverse_context` and `execute_sql` next to the existing marketplace tools.

* **Off by default.** Set `enable_aws_context = true` in bootstrap's
  `terraform.tfvars` (owner's sandbox only; CLAUDE.md, 2026-11-24 decision).
* Terraform owns the two IAM roles, their Lake Formation grants, the Lambda's
  permissions (search/traverse/execute only; AgenticRetrieve, traces and
  changes are explicitly denied) and the role pointers in SSM.
* Terraform and CloudFormation have **no resource** for AWS Context or Glue
  auto-discovery, so the workflow's `context` stage (after `agents`, before
  `smoke`) runs `datainsights.deploy.context_ctl up`, and `down` runs
  `context_ctl teardown` **first**. Manual console steps for both directions:
  [aws_context_runbook.md](aws_context_runbook.md).
* Destroying the HCP workspaces directly (not through `down`) leaves the
  connection and agent context behind.
* **Verified offline:** requests validated against the real service model
  (vendored under `infra/lambda/marketplace_tools/botocore_data`), idempotent
  up, ordered teardown, SQL guard, IAM trust/deny rules, stage order.
  **NOT RUN:** any call to a live AWS account; ingestion time, search quality
  and cost are unmeasured.

## Where every setting lives

| What | File | Committed? |
|---|---|---|
| Account, region, environment, HCP org, GitHub repo + branch, admin ARNs, Bedrock model, budget, NAT, VPC CIDR, AZ count, `ephemeral`, SMUS on/off, Identity Center, Gateway semantic search, the Gateway's consumer override | `infra/terraform/bootstrap/terraform.tfvars` (from `terraform.tfvars.example`) | no (gitignored). Bootstrap writes them into the three HCP workspaces as variables |
| Domains, publisher / subscriber / governance projects, data products, subscriptions, restricted columns, `auto_approve`, business definitions, `agent_consumer` | `config/marketplace.yaml` | yes. Compiled to `catalog_spec.json`; CI fails if stale |
| Tables, columns, grain, keys, domains of the physical data | `config/entities_*.yaml` + `config/bindings/*.yaml` | yes. Compiled to `lake_tables.json` |
| The agent's behaviour on AgentCore (Bedrock provider, dated paid authorization) | `config/profiles/fdm_agentcore.yaml` | yes |
| What the workflow uses to reach AWS and HCP | GitHub repo variables `AWS_REGION`, `AWS_PLATFORM_ROLE_ARN`, `TFC_ORGANIZATION`, `DATAINSIGHTS_ENV` + secret `TF_API_TOKEN` | GitHub settings. `terraform output github_settings` prints them |

You never edit the stacks' `variables.tf`. To change a bootstrap setting,
edit `terraform.tfvars` and re-run `terraform apply` in bootstrap; the next
`platform up` uses it. `extra_data_domains` (10-foundation) is the one stack
variable left unset by bootstrap: it only exists to add a bucket for a domain
that isn't in the config yet.

## First-time setup (once per account)

1. **AWS:**
   - Pick a region with AgentCore, SMUS and your Bedrock model (default `us-east-1`).
   - Enable Bedrock model access for your model. Anthropic models need the one-time use-case form.
   - Activate the cost-allocation tag `project`.
2. **HCP Terraform:**
   - an organization;
   - `terraform login`;
   - the HCP Terraform GitHub App on the repo's account;
   - an API token that can queue runs and edit variables in the project. A user token works; a team token is better.
3. **Push** the repo to GitHub, with the branch the workspaces track (`vcs_branch`, default `main`).
4. **Bootstrap**, locally, once, with your own AWS credentials:
   ```bash
   cd infra/terraform/bootstrap
   cp terraform.tfvars.example terraform.tfvars   # fill in; gitignored
   export TF_CLOUD_ORGANIZATION=<your-hcp-org>
   terraform init        # then set workspace datainsights-00-bootstrap to Execution Mode "Local"
   terraform apply
   terraform output github_settings
   ```
   This creates:
   - the HCP OIDC trust and the plan (ReadOnly) and apply (Admin) roles;
   - the three VCS-driven workspaces with their variables;
   - the GitHub OIDC trust and the **platform role**.
5. **GitHub:** set the four variables and the one secret that `github_settings` prints. Then press **Run workflow**.

Before the first `up`, read this: `aws_lakeformation_data_lake_settings`
in 10-foundation is **account-wide**. It replaces the Lake Formation
admins. On a fresh sandbox account that's what you want.

## Cost

| While up, idle | Roughly |
|---|---|
| KMS key | USD 1/month (pro-rated) |
| SSM parameters, IAM, Glue catalog, SMUS domain, Gateway, Memory, Lambda | nothing idle |
| NAT gateway | **off by default.** ~USD 33/month if you set `enable_nat_gateway = true` for SMUS notebooks |

| Per use | |
|---|---|
| Glue curation | 2 × G.1X workers for a few minutes per domain, on each `up` |
| Athena | USD 5/TB scanned; this data is MBs; 1 GB/query cap |
| AgentCore Runtime / Gateway / Memory | active seconds / calls / events only |
| Bedrock | tokens, only on narrated single-client calls |
| SMUS Data Agent | per use, if you use it |
| S3, DynamoDB on-demand, CloudWatch | small |

`down` removes everything that can bill. The budget in 10-foundation
alerts at 80% forecast and 100% actual if you set `budget_alert_emails`.

## The paid-inference gate (two keys, unchanged)

| Key | Where | Effect |
|---|---|---|
| `fdm_agentcore.yaml`: `llm.provider: bedrock` + dated `cost.paid_authorization` | git | `datainsights/config.py` refuses Bedrock on any profile that isn't `runtime.target: agentcore` |
| `DATAINSIGHTS_PAID_AWS_AUTHORIZED=1` | set only on the Runtime by `modules/agent_runtime` | `agents/model_factory.get_model()` raises without it |

The runtime can invoke one model, through one guardrail. Whole-book runs
never call the LLM. The marketplace sets `enableBusinessNameGeneration:
false`, and Gateway semantic search is off: both are AI features you
turn on deliberately.

## Verified / assumed / not run

**Verified here, 2026-11-29 (and again 2026-12-02 after the config pass-through and project-layout change):**
- `terraform validate` passes and `fmt` is clean for bootstrap and all three stacks, at the lock-file provider versions.
- `pytest tests/ -k "not live"` passes. It includes:
  - the catalog compiler being current, generic, and refusing restricted subscriptions;
  - marketplace publish, subscribe and teardown with every DataZone and Lake Formation request validated against the boto3 model, enums included;
  - the platform order;
  - the HCP API calls against a fake;
  - `sql_guard` accept and reject cases;
  - Gateway tool routing;
  - the earlier whole-book lake parity and paid-gate tests.

**Assumed, watch on the first run:**

| Assumption | Fallback if wrong |
|---|---|
| The SMUS V2 blueprint names (`Tooling`, `DataLake`) and their regional parameter keys | A wrong name fails at **plan** |
| The project's Lakehouse **connection** carries the project role (`ListConnections` → `awsLocation.accessRole`) | The script falls back to the environment's provisioned resources |
| The column business-metadata form type id `amazon.datazone.ColumnBusinessMetadataFormType` | Probed first and skipped if absent; asset-level terms still apply |
| A data product can be published from assets the data source just published | The script publishes the assets first |
| Destroying SMUS projects succeeds after the marketplace teardown; `skip_deletion_check` is set on the domain | — |
| The Gateway passes the tool name as `context.client_context.custom["bedrockAgentCoreToolName"]` = `<target>___<tool>` | — |
| HCP Terraform honours `auto-apply` on API-created runs of a VCS-driven workspace | — |
| Glue 5.1 is available in your region | — |
| HCP Terraform uploads the whole repository for a VCS workspace, so 10-foundation and 30-agents can read the generated JSON under `20-data-mesh/` | Set the workspaces' working directory as today and leave "trigger prefixes" off; a missing file fails at plan |

**Not run:** anything against AWS, HCP Terraform or GitHub Actions; the Docker build; Glue; Athena; Bedrock; SMUS; AgentCore.

**Known limits:**
- Access is per project (SMUS subscriptions), not per user. The Gateway uses AWS_IAM auth. Per-user JWT auth (Identity Center or Cognito) is the next step in `docs/marketplace_target_architecture.md`.
- The Gateway's Lambda gets its table grants from Terraform, mirroring the `nba-agents` subscriptions, not from the SMUS subscription itself.
- The apply role is AdministratorAccess. Add a permissions boundary before this is more than a sandbox.
- AWS runs are always full book runs (no watermark across sessions).

## Evaluation lab on AWS (opt-in, NOT RUN)
`enable_lab = true` in bootstrap adds the `lab_aws` module to the 30-agents stack: a lab S3 bucket, Glue/Athena tables, Lake Formation grants and one IAM role per persona (trusted only by the runtime role). The platform workflow input `run_lab` runs stages `lab-data` and `lab`; Bedrock is used only inside the AgentCore runtime under the existing two-key gate. Steps, teardown and unverified items: `docs/lab_aws.md`.
