"""The only plumbing every pattern shares: a local Ollama client that records a trace.

No framework on purpose -- what an "agent" does is visible in patterns.py as ordinary Python.
Local only: a non-localhost URL or a "-cloud" model tag is refused before any request is made.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlparse

from pydantic import BaseModel, ValidationError

BASE_URL = "http://127.0.0.1:11434"
# Preference order for the default model, by family prefix. Whatever is installed wins.
PREFERRED = ("llama3.1", "qwen2.5", "gpt-oss", "llama3.2", "mistral")


class ModelUnavailable(Exception):
    pass


class BudgetExceeded(Exception):
    pass


def check_local(base_url: str, model: str) -> None:
    if urlparse(base_url).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"local Ollama only, refused URL {base_url!r}")
    if "-cloud" in model or model.endswith(":cloud"):
        raise ValueError(f"cloud-routed model refused: {model!r}")


def installed_models(base_url: str = BASE_URL) -> list[str]:
    """Local chat models. Cloud tags, embedding models and local aliases that borrow a
    hosted vendor's model name are left out."""
    try:
        with urllib.request.urlopen(f"{base_url}/api/tags", timeout=3) as r:
            names = [m["name"] for m in json.load(r)["models"]]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return []
    skip = ("-cloud", "embed", "minilm", "claude")
    names = [n for n in names if not any(s in n for s in skip)]
    rank = {p: i for i, p in enumerate(PREFERRED)}
    return sorted(names, key=lambda n: (rank.get(n.split(":")[0], len(rank)), n))


@dataclass
class Event:
    kind: str                 # llm | tool | decision | guard | human | error
    name: str
    detail: str = ""
    ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class Trace:
    events: list[Event] = field(default_factory=list)

    def add(self, kind: str, name: str, detail="", **kw) -> None:
        text = detail if isinstance(detail, str) else json.dumps(detail, default=str, indent=1)
        self.events.append(Event(kind, name, text, **kw))

    def summary(self) -> dict:
        return {
            "llm_calls": sum(e.kind == "llm" for e in self.events),
            "tool_calls": sum(e.kind == "tool" for e in self.events),
            "tokens": sum(e.tokens_in + e.tokens_out for e in self.events),
            "seconds": round(sum(e.ms for e in self.events) / 1000, 1),
        }


class LLM:
    """chat() is one model call. ask() returns text. structured() returns a validated pydantic object."""

    def __init__(self, model: str, *, base_url: str = BASE_URL, temperature: float = 0.0,
                 max_calls: int = 30, timeout_s: float = 240.0):
        check_local(base_url, model)
        self.model, self.base_url, self.temperature = model, base_url.rstrip("/"), temperature
        self.max_calls, self.timeout_s = max_calls, timeout_s
        self.trace = Trace()
        self.calls = 0
        self.requests: list[dict] = []   # one record per HTTP request, shown on the Call flow page

    def _post(self, body: dict) -> dict:
        req = urllib.request.Request(f"{self.base_url}/api/chat", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelUnavailable(f"Ollama call failed: {exc}") from exc

    def chat(self, messages: list[dict], *, label: str = "model", tools: list[dict] | None = None,
             schema: dict | None = None, temperature: float | None = None) -> dict:
        self.calls += 1
        if self.calls > self.max_calls:
            raise BudgetExceeded(f"more than {self.max_calls} model calls in one run")
        body = {"model": self.model, "messages": messages, "stream": False,
                "options": {"temperature": self.temperature if temperature is None else temperature,
                            "num_predict": 1500}}
        if tools:
            body["tools"] = tools
        if schema:
            body["format"] = schema
        t0 = time.monotonic()
        raw = self._post(body)
        self.requests.append({
            "n": self.calls, "label": label, "url": f"{self.base_url}/api/chat", "model": self.model,
            "temperature": body["options"]["temperature"], "structured_output": bool(schema),
            "tools": [t["function"]["name"] for t in tools or []], "messages": len(messages),
            "ms": round((time.monotonic() - t0) * 1000), "tokens_in": raw.get("prompt_eval_count") or 0,
            "tokens_out": raw.get("eval_count") or 0})
        message = raw.get("message", {})
        calls = [c["function"] for c in message.get("tool_calls") or []]
        self.trace.add("llm", label, message.get("content") or (calls and {"requested tools": calls}) or "",
                       ms=(time.monotonic() - t0) * 1000, tokens_in=raw.get("prompt_eval_count") or 0,
                       tokens_out=raw.get("eval_count") or 0)
        return message

    def ask(self, system: str, user: str, *, label: str = "model", temperature: float | None = None) -> str:
        msg = self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                        label=label, temperature=temperature)
        return (msg.get("content") or "").strip()

    def structured(self, system: str, user: str, schema: type[BaseModel], *, label: str = "model") -> BaseModel:
        """Schema-constrained output, validated, with one repair attempt."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for attempt in (1, 2):
            msg = self.chat(messages, label=label, schema=schema.model_json_schema())
            try:
                return schema.model_validate_json(msg.get("content") or "")
            except ValidationError as exc:
                self.trace.add("error", "invalid structured output", str(exc)[:400])
                if attempt == 2:
                    raise
                messages += [msg, {"role": "user", "content": f"That was invalid: {exc}. Return valid JSON only."}]
