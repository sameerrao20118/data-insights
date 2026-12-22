# Evaluation lab on AWS (via HCP Terraform) — **NOT RUN**

Nothing here has been executed against AWS. Treat every step as unverified until you run it and record the result in `docs/current_state.md`.

## What runs where
- The Bedrock-backed lab run executes **inside the AgentCore runtime** (entrypoint action `lab`), because Bedrock is authorised only there (profile `fdm_agentcore` AND `DATAINSIGHTS_PAID_AWS_AUTHORIZED=1`, set by Terraform). Hybrid mode (laptop agents calling Bedrock), Bedrock-as-judge and AgentCore Evaluations are **not authorised**.
- Data layer: Athena over S3 Parquet in Glue, one **IAM role per persona** (from `lab/config/personas.yaml`, trusted only by the runtime role), Lake Formation column grants plus a data-cells filter for row scope (`rm_id` policy column on child tables). Masked columns are **excluded** on AWS (stricter than local masking).
- The evaluator's reference truth is a same-seed DuckDB regenerated inside the runtime; agents never see it.

## Steps
1. Prerequisites: the platform already works (`docs/aws_deployment.md`): bootstrap applied, `platform` workflow `up` succeeded, smoke passed.
2. In bootstrap's `terraform.tfvars` (gitignored) set `enable_lab = true`; apply bootstrap in HCP (it passes the flag to the 30-agents workspace and widens its trigger patterns).
3. Trigger the `platform` workflow with `action=up`, `run_lab=true` (or run `python -m datainsights.deploy.platform_ctl up --stages lab-data,lab --lab-limit 10` yourself). Stage `lab-data` uploads Parquet to the lab bucket; stage `lab` invokes the runtime with `experiment: aws_bedrock`.
4. Keep `--lab-limit` small: **AgentCore synchronous invocation duration limits are unverified**. Results are written to `<insights bucket>/lab/<run>/`.
5. Pull and compare: `python -m lab.aws pull` → `var/lab/runs/`; open the dashboard page **Evaluation lab**, Trade-offs & comparison, to put AWS next to local.
6. **Tear down to stop billing:** `platform` workflow `action=down` (context teardown → marketplace teardown → destroy 30 → 20 → 10). Set `enable_lab = false` to remove only the lab.

## Unverified / manual fallbacks
- Bedrock pricing: `pricing.yaml` `verified: false` → USD shown as n/a until you verify and set it.
- Lake Formation grants may need the data lake admin set manually if the apply is denied (console: Lake Formation → Administrators).
- If the runtime invocation times out, run fewer cases per call and invoke repeatedly.
- `.github/workflows/platform.yml` is never triggered by a session; you run it.
