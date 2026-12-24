# Agent Academy

A standalone knowledge base of agentic AI patterns and how to evaluate them. It works on an invented online
shop, imports nothing from the DataInsights pipeline, and calls local Ollama only.

## Run it

    streamlit run agent_academy/app.py      # on its own
    streamlit run dashboard/app.py          # or under "Agent academy" in the DataInsights sidebar

Needs Ollama running with a chat model that supports tools (built and tried with llama3.1:8b).

## Read it in this order

| File | What it teaches |
|---|---|
| `patterns.py` | One short function per pattern; `agent_loop` is the core of most agents |
| `core.py` | A model call, structured output and tracing, with no framework |
| `world.py` | The toy data and tools, including one that moves money |
| `mcp_server.py` | A real MCP server over stdio |
| `callflow.py` | Builds the call graph from the source with `ast`, so the Call flow page can show each use case down to the Ollama request |
| `evals.py` | Datasets, graders, statistics, the eval loop and readiness gates |
| `ui.py` | The three Streamlit pages |

## Five things worth trying

1. **Tool-using agent**, "Can order A103 still be returned?". Check the answer against the order (41 days old)
   and see in the trace which tools it skipped.
2. **Agent evals, Run a suite, agent.** Outcome and tool trajectory are graded separately.
3. **Guardrails**, attack inputs with guardrails on, then off.
4. **Eval loop** from the weak router prompt; watch the held-out score.
5. **Judge calibration**, before you believe any model-graded number.

## Limits

- The datasets are tiny so they can be read in one screen. They teach the method; they do not certify anything.
- The default thresholds are examples, not a standard. Agree your own before looking at results.
- Keyword retrieval, not embeddings. No A2A protocol, browser use, code execution or checkpointed long runs.
- Model answers vary between models and runs, and some demos fail. Those failures are the reason for the evals.
- Run records are written to `var/agent_academy/` (git-ignored).

## References

- https://www.anthropic.com/engineering/building-effective-agents
- https://github.com/anthropics/claude-cookbooks/tree/main/patterns/agents
- https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents
- https://github.com/strands-agents/samples
- https://github.com/awslabs/agentcore-samples

The code here is written for this repo; these are sources of vocabulary and method, not copied samples.
