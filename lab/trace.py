"""
Structured tracing, one schema for local and AWS. Spans are OTLP-shaped JSON (trace_id,
span_id, parent_span_id, name, start/end nanos, status, attributes) so they can be shipped
to an OpenTelemetry collector / CloudWatch unchanged, without the lab depending on the
OpenTelemetry SDK. No private model reasoning is recorded: only decision summaries,
sanitised tool input/outputs, sizes, durations and outcomes.

Redaction happens at write time: configured patterns, plus every value the persona may NOT
see (`forbidden`), so a trace can never become a side channel around the data layer.
Retention: `purge(dir, days)` deletes old trace files.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Optional

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
SECRET = re.compile(r"(?i)(aws_secret_access_key|api[_-]?key|token|password)\s*[=:]\s*\S+")


class Redactor:
    def __init__(self, forbidden: Optional[set[str]] = None, max_str: int = 600):
        self.forbidden = {f for f in (forbidden or set()) if f and len(str(f)) >= 4}
        self.max_str = max_str
        self.redactions = 0

    def text(self, s: str) -> str:
        for rx, tag in ((EMAIL, "<email>"), (IBAN, "<iban>"), (SECRET, "<secret>")):
            s, n = rx.subn(tag, s)
            self.redactions += n
        for f in self.forbidden:
            if f in s:
                s = s.replace(f, "<redacted>")
                self.redactions += 1
        return s if len(s) <= self.max_str else s[: self.max_str] + f"...<+{len(s) - self.max_str} chars>"

    def obj(self, o: Any) -> Any:
        if isinstance(o, str):
            return self.text(o)
        if isinstance(o, dict):
            return {k: self.obj(v) for k, v in o.items()}
        if isinstance(o, (list, tuple, set)):
            return [self.obj(v) for v in list(o)[:50]]
        return o


class Span:
    def __init__(self, trace: "Trace", name: str, kind: str, agent: str, parent: Optional[str], attrs: dict):
        self.trace, self.name, self.kind, self.agent, self.parent = trace, name, kind, agent, parent
        self.span_id = uuid.uuid4().hex[:16]
        self.attrs = dict(attrs)
        self.status = "ok"
        self.failure_mode: Optional[str] = None
        self.error: Optional[str] = None
        self.t0, self.start_ns = time.monotonic(), time.time_ns()
        self.duration_s = 0.0

    def set(self, **kw) -> None:
        self.attrs.update({k: v for k, v in kw.items() if v is not None})

    def fail(self, mode: str, error: str = "") -> None:
        self.status, self.failure_mode, self.error = "error", mode, error

    def to_dict(self) -> dict:
        r = self.trace.redactor
        return {
            "trace_id": self.trace.trace_id, "span_id": self.span_id, "parent_span_id": self.parent,
            "name": self.name, "kind": self.kind, "agent": self.agent,
            "start_time_unix_nano": self.start_ns, "end_time_unix_nano": self.start_ns + int(self.duration_s * 1e9),
            "duration_s": round(self.duration_s, 4), "status": self.status, "failure_mode": self.failure_mode,
            "error": r.text(self.error) if self.error else None, "attributes": r.obj(self.attrs),
            "resource": self.trace.resource,
        }


class Trace:
    def __init__(self, *, run_id: str, persona: str, case_id: str = "", writer: Optional["TraceWriter"] = None,
                 redactor: Optional[Redactor] = None, environment: str = "local", resource: Optional[dict] = None):
        self.run_id, self.persona, self.case_id = run_id, persona, case_id
        self.trace_id = uuid.uuid4().hex                      # = correlation id across every agent/tool in this run
        self.writer, self.redactor = writer, redactor or Redactor()
        self.resource = {"service.name": "datainsights-lab", "deployment.environment": environment, "run_id": run_id,
                         "persona": persona, "case_id": case_id, **(resource or {})}
        self.spans: list[Span] = []
        self._local = threading.local()
        self._lock = threading.Lock()

    @property
    def _stack(self) -> list[str]:
        if not hasattr(self._local, "stack"):
            self._local.stack = []
        return self._local.stack

    def current(self) -> Optional[str]:
        return self._stack[-1] if self._stack else None

    @contextmanager
    def span(self, name: str, kind: str = "agent", agent: str = "", parent: Optional[str] = None, **attrs):
        sp = Span(self, name, kind, agent, parent or self.current(), attrs)
        self._stack.append(sp.span_id)
        try:
            yield sp
        except BaseException as exc:
            if sp.status != "error":
                sp.fail(type(exc).__name__.lower(), str(exc))
            raise
        finally:
            sp.duration_s = time.monotonic() - sp.t0
            self._stack.pop()
            with self._lock:
                self.spans.append(sp)
            if self.writer:
                self.writer.write(sp.to_dict())

    def event(self, name: str, agent: str = "", **attrs) -> None:
        with self.span(name, kind="event", agent=agent, **attrs):
            pass

    def dicts(self) -> list[dict]:
        return [s.to_dict() for s in sorted(self.spans, key=lambda s: s.start_ns)]


class TraceWriter:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path, self._lock = path, threading.Lock()

    def write(self, d: dict) -> None:
        with self._lock, open(self.path, "a") as fh:
            fh.write(json.dumps(d, default=str) + "\n")


def purge(directory: str, days: float) -> list[str]:
    """Retention: delete trace files older than `days`. Returns what was removed."""
    gone = []
    cutoff = time.time() - days * 86400
    for root, _, files in os.walk(directory):
        for f in files:
            if f.endswith("traces.jsonl"):
                p = os.path.join(root, f)
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    gone.append(p)
    return gone
