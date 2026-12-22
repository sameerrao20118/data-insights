"""
Model providers behind ONE interface, plus the metering wrapper every agent talks to.

  OllamaModel     local, measured token counts and speed from Ollama itself.
  ScriptedModel   deterministic stub for orchestration tests: no LLM, no network.
  BedrockModel    AWS; refuses unless the AgentCore two-key gate is satisfied
                  (profile paid_authorization is enforced by the runtime profile; this
                  adds the DATAINSIGHTS_PAID_AWS_AUTHORIZED=1 key). CONTRACT-TESTED
                  against a fake client only -- NOT RUN against Bedrock.

`LLM` wraps any of them with: the call budget, fault injection, trace spans, a per-agent
usage ledger and bounded retry-on-invalid-output. Token counts carry their provenance:
measured (the provider said so) | estimated (chars/4) | simulated (scripted stub).
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional, Protocol

from lab.contracts import load_yaml

TokenSource = Literal["measured", "estimated", "simulated"]


class ModelError(Exception):
    """kind: timeout | throttle | unavailable | malformed | refused"""

    def __init__(self, kind: str, message: str = ""):
        super().__init__(f"{kind}: {message}" if message else kind)
        self.kind = kind


class BudgetExceeded(Exception):
    def __init__(self, what: str, detail: str = ""):
        super().__init__(f"budget exceeded: {what} {detail}".strip())
        self.what = what


@dataclass
class ModelResult:
    text: str
    input_tokens: int
    output_tokens: int
    latency_s: float
    token_source: TokenSource
    provider: str
    model: str
    task: str = ""
    cached_tokens: Optional[int] = None
    tokens_per_s: Optional[float] = None      # Ollama: eval_count / eval_duration
    finish: str = "stop"


class Model(Protocol):
    provider: str
    model_id: str

    def chat(self, task: str, messages: list[dict], schema: Optional[dict] = None, *, temperature: float = 0.0,
             seed: int = 0, max_tokens: int = 1200) -> ModelResult: ...


def _est(text: str) -> int:
    return max(1, len(text) // 4)


class OllamaModel:
    provider = "ollama"

    def __init__(self, model_id: str, base_url: str = "http://127.0.0.1:11434", timeout_s: float = 120.0):
        from datainsights.config import LLMConfig

        LLMConfig(provider="ollama", base_url=base_url, model=model_id)   # local-only, no "-cloud" tags (CLAUDE.md)
        self.model_id, self.base_url, self.timeout = model_id, base_url.rstrip("/"), timeout_s

    def chat(self, task, messages, schema=None, *, temperature=0.0, seed=0, max_tokens=1200) -> ModelResult:
        body = {"model": self.model_id, "messages": messages, "stream": False,
                "options": {"temperature": temperature, "seed": seed, "num_predict": max_tokens}}
        if schema:
            body["format"] = schema
        req = urllib.request.Request(f"{self.base_url}/api/chat", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = json.loads(r.read())
        except (socket.timeout, TimeoutError):
            raise ModelError("timeout", f"no answer in {self.timeout:.0f}s") from None
        except urllib.error.URLError as exc:
            raise ModelError("unavailable", str(exc.reason)) from None
        text = raw.get("message", {}).get("content", "")
        pin, pout = raw.get("prompt_eval_count"), raw.get("eval_count")
        measured = pin is not None and pout is not None
        dur = raw.get("eval_duration")
        return ModelResult(text, pin if measured else _est(json.dumps(messages)), pout if measured else _est(text),
                           time.monotonic() - t0, "measured" if measured else "estimated", self.provider, self.model_id, task,
                           tokens_per_s=(pout / (dur / 1e9)) if measured and dur else None,
                           finish="length" if raw.get("done_reason") == "length" else "stop")


class ScriptedModel:
    """responder(task, messages, schema) -> str. The deterministic stand-in used to test orchestration."""

    provider = "scripted"

    def __init__(self, responder: Callable[[str, list[dict], Optional[dict]], str], model_id: str = "scripted"):
        self.responder, self.model_id = responder, model_id

    def chat(self, task, messages, schema=None, *, temperature=0.0, seed=0, max_tokens=1200) -> ModelResult:
        t0 = time.monotonic()
        text = self.responder(task, messages, schema)
        return ModelResult(text, _est(json.dumps(messages)), _est(text), time.monotonic() - t0, "simulated", self.provider, self.model_id, task)


class BedrockModel:
    provider = "bedrock"

    def __init__(self, model_id: str, region: Optional[str] = None, client=None):
        if os.environ.get("DATAINSIGHTS_PAID_AWS_AUTHORIZED") != "1":
            raise PermissionError("BedrockModel refused: DATAINSIGHTS_PAID_AWS_AUTHORIZED=1 is not set. Bedrock is authorised only "
                                  "inside the AgentCore deployment (CLAUDE.md); never on a laptop, the dashboard or CI.")
        self.model_id = model_id
        if client is None:
            import boto3

            client = boto3.client("bedrock-runtime", region_name=region or os.environ.get("AWS_REGION"))
        self.client = client

    def chat(self, task, messages, schema=None, *, temperature=0.0, seed=0, max_tokens=1200) -> ModelResult:
        system = [{"text": m["content"]} for m in messages if m["role"] == "system"]
        conv = [{"role": m["role"], "content": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
        t0 = time.monotonic()
        try:
            r = self.client.converse(modelId=self.model_id, messages=conv, system=system,
                                     inferenceConfig={"temperature": temperature, "maxTokens": max_tokens})
        except Exception as exc:  # noqa: BLE001 -- map the provider's errors onto ours
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code in ("ThrottlingException", "TooManyRequestsException"):
                raise ModelError("throttle", code) from None
            if "Timeout" in code or "timeout" in str(exc).lower():
                raise ModelError("timeout", str(exc)) from None
            raise ModelError("unavailable", f"{code or type(exc).__name__}") from None
        u = r.get("usage", {})
        text = "".join(b.get("text", "") for b in r["output"]["message"]["content"])
        return ModelResult(text, u.get("inputTokens", _est(json.dumps(messages))), u.get("outputTokens", _est(text)),
                           time.monotonic() - t0, "measured" if "inputTokens" in u else "estimated", self.provider, self.model_id, task,
                           cached_tokens=u.get("cacheReadInputTokens"), finish=r.get("stopReason", "stop"))


# --- budget and metering ---------------------------------------------------------------------------

@dataclass
class Budget:
    max_llm_calls: int = 12
    max_total_tokens: int = 40000
    max_seconds: float = 300.0
    max_retries: int = 2           # per LLM step, for invalid output
    max_rounds: int = 2            # critic / refinement / supervisor rounds
    llm_calls: int = 0
    tokens: int = 0
    started: float = field(default_factory=time.monotonic)

    def check_before_call(self) -> None:
        if self.llm_calls >= self.max_llm_calls:
            raise BudgetExceeded("llm_calls", f"({self.max_llm_calls})")
        if time.monotonic() - self.started > self.max_seconds:
            raise BudgetExceeded("seconds", f"({self.max_seconds:.0f}s)")
        if self.tokens >= self.max_total_tokens:
            raise BudgetExceeded("tokens", f"({self.max_total_tokens})")

    def charge(self, r: ModelResult) -> None:
        self.llm_calls += 1
        self.tokens += r.input_tokens + r.output_tokens


@dataclass
class Usage:
    """Per-agent ledger entry."""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    retries: int = 0
    failed_calls: int = 0
    sources: set = field(default_factory=set)


def dollars(result: ModelResult, pricing: Optional[dict] = None) -> Optional[float]:
    """Bedrock cost of one call, or None when the price is not configured/verified (never guessed)."""
    pricing = pricing or load_yaml("pricing.yaml")
    if result.provider != "bedrock":
        return None
    p = pricing.get("bedrock", {}).get("models", {}).get(result.model)
    if not p or p.get("input_per_1k_usd") is None:
        return None
    return result.input_tokens / 1000 * p["input_per_1k_usd"] + result.output_tokens / 1000 * p["output_per_1k_usd"]


def energy_eur(seconds: float, pricing: Optional[dict] = None) -> float:
    """ESTIMATED local energy cost of `seconds` of inference (watts and price are configured assumptions)."""
    loc = (pricing or load_yaml("pricing.yaml"))["local"]
    return loc["assumed_watts_under_load"] * seconds / 3.6e6 * loc["energy_eur_per_kwh"]


class LLM:
    """What an agent calls. Every call is budgeted, fault-injectable, traced and attributed to an agent."""

    def __init__(self, model: Model, *, trace, budget: Budget, faults=None, task_models: Optional[dict[str, Model]] = None,
                 temperature: float = 0.0, seed_base: int = 0):
        self.model, self.trace, self.budget, self.faults = model, trace, budget, faults
        self.temperature, self.seed_base = temperature, seed_base
        self.task_models = task_models or {}
        self.usage: dict[str, Usage] = {}
        self.calls: list[ModelResult] = []
        self._lock = threading.Lock()

    def _model_for(self, task: str) -> Model:
        return self.task_models.get(task, self.model)

    def json_call(self, agent: str, task: str, messages: list[dict], schema_model, *, temperature: float = 0.0) -> tuple[object, ModelResult]:
        """Call, parse and validate against a pydantic model; on invalid output retry (bounded) with the
        validation error fed back. Raises ModelError('malformed') when retries are spent."""
        schema = schema_model.model_json_schema()
        msgs = list(messages)
        last_err = ""
        for attempt in range(self.budget.max_retries + 1):
            try:
                res = self.call(agent, task, msgs, schema, temperature=temperature, attempt=attempt)
            except ModelError as exc:
                if exc.kind in ("timeout", "throttle") and attempt < self.budget.max_retries:   # transient: bounded retry
                    with self._lock:
                        self.usage[agent].retries += 1
                    time.sleep(0)            # a real deployment would back off here
                    continue
                raise
            try:
                return schema_model.model_validate_json(_extract_json(res.text)), res
            except Exception as exc:  # noqa: BLE001 -- pydantic or json errors both mean "not valid output"
                last_err = str(exc).splitlines()[0][:200]
                with self._lock:
                    self.usage[agent].retries += 1
                with self.trace.span("validation", kind="eval", agent=agent) as sp:
                    sp.fail("malformed_output", last_err)
                msgs = msgs + [{"role": "assistant", "content": res.text[:1500]},
                               {"role": "user", "content": f"That was not valid ({last_err}). Reply with ONLY the JSON object."}]
        raise ModelError("malformed", last_err)

    def call(self, agent: str, task: str, messages: list[dict], schema: Optional[dict] = None, *, temperature: float = 0.0,
             attempt: int = 0) -> ModelResult:
        with self._lock:
            u = self.usage.setdefault(agent, Usage())
            self.budget.check_before_call()
        model = self._model_for(task)
        with self.trace.span(f"llm.{task}", kind="llm", agent=agent, model=model.model_id, provider=model.provider, attempt=attempt) as sp:
            try:
                if self.faults:
                    self.faults.before_model(task, self.budget.llm_calls + 1, sp)
                res = model.chat(task, messages, schema, temperature=max(temperature, self.temperature), seed=self.seed_base + attempt)
                if self.faults:
                    res = self.faults.after_model(task, self.budget.llm_calls + 1, res, sp)
            except ModelError as exc:
                with self._lock:
                    u.failed_calls += 1
                    self.budget.llm_calls += 1       # a failed call still consumes a call
                sp.fail(f"model_{exc.kind}", str(exc))
                raise
            with self._lock:
                self.budget.charge(res)
                u.calls += 1
                u.input_tokens += res.input_tokens
                u.output_tokens += res.output_tokens
                u.seconds += res.latency_s
                u.sources.add(res.token_source)
                self.calls.append(res)
            sp.set(input_tokens=res.input_tokens, output_tokens=res.output_tokens, token_source=res.token_source,
                   tokens_per_s=res.tokens_per_s, finish=res.finish)
            if res.finish == "length":
                sp.set(truncated=True)
        return res


def _extract_json(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):] if "{" in t else t
    a, b = t.find("{"), t.rfind("}")
    return t[a:b + 1] if a != -1 and b > a else t
