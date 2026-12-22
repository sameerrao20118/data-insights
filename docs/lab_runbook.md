# Evaluation lab — runbook (local MacBook first)

Goal: measure how suitable a local LLM (and, later, Bedrock) is for the **Analyst** agent (question → plan → SQL → verified answer) on a synthetic bank dataset. Same cases, same evaluators locally and on AWS. LLM-as-judge is **on hold** (the "judge agreement" panel is intentionally empty).

Evidence labels used everywhere: tokens are *measured* (Ollama/Bedrock counts), *estimated* or *simulated* (stub); USD is `None` unless a verified price is set (`lab/config/pricing.yaml`, Bedrock is `verified: false`); local energy is an **estimate**.

## Baby steps

Run everything from the repo root with the project venv active.

1. **Generate the dataset** (deterministic, seed 20260713, ~1 s):
   `python -m lab.data.synth` → `var/lab/banklab.duckdb`, `parquet/`, `dataset.json`. Re-running yields the same `dataset_version`.
2. **Run the lab tests** (no model, no network): `pytest tests/lab -q` → expect all green (93 at time of writing).
3. **First experiment, stub model** (no Ollama; proves the harness):
   `python -m lab.run lab/experiments/smoke_stub.yaml` → prints a summary and writes `var/lab/runs/<stamp>_smoke_stub/`.
4. **Look at it**: `streamlit run dashboard/app.py` → page **Evaluation lab** (Overview / Quality gates / Failures / Trade-offs & comparison / Drill down).
5. **Stub experiments worth running** (each shows one idea; all offline):
   | file | shows |
   |---|---|
   | `patterns_stub` | six orchestration patterns on the same cases |
   | `security_stub` | leaking/injectable/fabricating stubs *fail* the gates (the gates have teeth) |
   | `faults_stub` | injected faults → recovery vs failure, taxonomy |
   | `hitl_stub` | HITL pause/approve/reject |
6. **Pull local models** (Ollama running, `OLLAMA_NO_CLOUD=1`): `ollama pull qwen2.5:7b llama3.1:8b mistral:7b llama3.2:latest` (the tags are in the experiment YAML; edit them to what you have).
7. **First real run (4 cases, minutes)**: `python -m lab.run lab/experiments/local_smoke.yaml`.
8. **Model comparison**: `python -m lab.run lab/experiments/local_models.yaml --limit 12` first, then without `--limit`. Read the pass rate **with its Wilson interval**, then tokens/latency. Gates with fewer than `min_n` cases report `insufficient_sample`, not pass.
9. **Other local experiments**: `orchestration_local` (pattern × model), `ablations_local` (semantic context / validator / planner off one at a time), `routing_local` (small model for planning, larger for SQL).
10. **Held-out cases** are refused unless you pass `--allow-heldout`; do that once, at the end, to avoid tuning on them.

`python -m lab.run --list` lists experiments. A run folder holds `experiment.json`, `env.json` (versions, hardware), `results.jsonl`, `traces.jsonl` (redacted, OTLP-shaped spans), `summary.json`, `hitl.db`.

## Human-in-the-loop CLI
`python -m lab.hitl list --db <run>/hitl.db` · `show <id>` · `decide <id> approve|reject|edit --by <name> --reason "<why>"` · `export`. Decisions require `--by` and `--reason`; resuming does not re-call the model or the database.

## Troubleshooting
- *Ollama refused*: the lab only accepts local tags (no `-cloud`), via the project's `LLMConfig`.
- *Everything `insufficient_sample`*: you used `--limit` below the gate's `min_n` — expected.
- *dataset_version mismatch*: regenerate (`rm -r var/lab && python -m lab.data.synth`); goldens pin `dataset_version`.
- Never open `protected_evaluator_only/`; the lab has no reference to it (a test enforces this).

AWS bring-up: see `docs/lab_aws.md`. Design and rationale: `docs/lab_design.md`.
