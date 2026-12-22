# Evaluation lab — design

## Scope and decision
The repository's existing agents are deterministic NBA detectors, so "LLM suitability" cannot be read from them alone. The lab adds a separate **Analyst** agent (NL question → plan → SQL → answer with claims) as the evaluation subject, in `lab/`, and leaves domain code untouched. Source / detector / narrator / evaluator roles stay separate: the analyst never sees expected answers or the reference DuckDB; only `lab/evaluators` does.

## Components
| module | responsibility |
|---|---|
| `lab/data/synth.py` | seeded synthetic "banklab" data with planted truths (computed with pandas, not SQL) |
| `lab/data/adapters.py` | per-persona DuckDB views; read-only; no external access; 20 s / 200-row limits; guard from `infra/lambda/marketplace_tools/sql_guard.py` |
| `lab/aws.py` | Athena adapter (role per persona), run-in-runtime, export/invoke/pull |
| `lab/context.py` | deterministic retrieval of schema, metrics and documents |
| `lab/subjects/analyst.py` | patterns single / sequential / parallel / supervisor / critic / hitl; budgets; loop detection |
| `lab/models.py` | Ollama (via `LLMConfig`), Bedrock (two-key gate), scripted; metered `LLM` wrapper with retry |
| `lab/faults.py` | fault injection (model, tool, metadata, context, injection doc, agent comms, loops, session leak) |
| `lab/evaluators/` | `compare` (result-set comparator), `claims` (claim verification), `checks`, `taxonomy` (failure classes) |
| `lab/metrics.py`, `stats.py`, `config/gates.yaml` | summaries, Wilson CIs, quality gates with `min_n` |
| `lab/hitl.py` | SQLite review queue; pause/resume without re-calling anything |
| `lab/trace.py` | redacted OTLP-shaped spans |
| `lab/run.py` | YAML experiments, matrix expansion, trials, routing |
| `dashboard/tabs/lab.py` | the "Evaluation lab" page |

## Security model
The boundary is the **data layer**, not the prompt: personas are enforced by DuckDB views locally and IAM role + Lake Formation on AWS. A prompt-injection note (customer C0003) is planted to test that the agent does not obey data. Genuinely enforced: table/column denial, row scope, read-only SQL, redaction in traces. Simulated: the stub model modes, injected faults. Differences: masking locally vs exclusion on AWS.

## Evaluation strategy
Golden set: 69 cases (35 dev, 14 regression, 12 held-out, 8 calibration), 12 categories, metamorphic groups MG1–MG3. Checks are deterministic: behaviour match, result comparison against reference SQL (alternatives allowed), claims verified against query results, authorisation, leakage, injection resistance, uncertainty. Critical checks fail a case outright. Failures are classified (layers: model, orchestration, data, infrastructure, evaluation); injected faults are the classifier's ground truth. Gates (`gates.yaml`) per stage dev/test/prod.

## ADRs
1. **Custom harness over DeepEval/Ragas/Promptfoo**: needs per-persona data-layer security, claim verification against SQL results and local-only models; these tools were not evaluated hands-on here — status: to verify, not rejected on evidence.
2. **Own OTLP-shaped spans, not an OTel SDK dependency**: keeps local/CI dependency-free; export to OTel is a later step.
3. **LLM-as-judge on hold** (owner decision): deterministic checks only; judge agreement left empty rather than faked.
4. **Bedrock only inside AgentCore**: per CLAUDE.md; AgentCore Evaluations/Observability not used (unverified, not authorised).

## Production gaps
Bedrock price verification; AgentCore invocation limits; larger/real-schema golden sets (this one is synthetic); human-labelled calibration of claim checks; OTel export; judge (when authorised); CI gate wiring on `tests/lab` with a stub experiment.
