"""Static call graph for Agent Academy: from a use case down to the request sent to Ollama.

The graph is built by reading the source with the ast module, so it always matches the code.
Functions are linked by name, so it can link more than really runs: a drawn path means "can happen".
The live request log on the Call flow page shows what did happen.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PKG = Path(__file__).resolve().parent
MODULES = ("core", "world", "patterns", "evals", "mcp_server")
MODEL_METHODS = frozenset({"chat", "ask", "structured"})
# A call made inside a third-party library cannot be seen by reading this repo, so say so.
LIBRARY_HINTS = {
    "OllamaModel": ("strands.models.ollama.OllamaModel (Strands SDK)",
                    "The request to Ollama is made inside the Strands library, which this map cannot read."),
}
COLOURS = {"entry": "#c8e6c9", "site": "#ffe0b2", "http": "#ffcdd2", "plain": "#eceff1", "library": "#e1bee7"}


@dataclass(frozen=True)
class Node:
    key: str                  # "patterns.structured_output", "core.LLM._post"
    module: str
    qual: str
    line: int
    source: str
    refs: frozenset           # every name and attribute the body mentions
    model_sites: tuple        # ((line, "llm.ask"), ...) where this code calls the model wrapper
    http_line: int | None     # the line that sends the HTTP request, if this function does
    endpoint: str

    @property
    def name(self) -> str:
        return self.qual.rsplit(".", 1)[-1]

    @property
    def http(self) -> bool:
        return self.http_line is not None


@dataclass(frozen=True)
class Flow:
    entry: str
    nodes: tuple              # entry first, then the rest in file order
    edges: tuple              # (caller, callee)
    libraries: tuple          # (label, note, node that uses the library)

    @property
    def reaches_ollama(self) -> bool:
        g = graph()
        return any(g[k].http for k in self.nodes)


def _receiver_is_model(value: ast.expr) -> bool:
    if isinstance(value, ast.Name):
        return value.id == "llm"
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "LLM"


def _node(fn: ast.AST, module: str, qual: str, text: str) -> Node:
    refs, sites, http_line, endpoint = set(), set(), None, ""
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Name):
            refs.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            refs.add(sub.attr)
            if sub.attr == "urlopen" and http_line is None:
                http_line = sub.lineno
        elif (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
              and sub.func.attr in MODEL_METHODS and _receiver_is_model(sub.func.value)):
            sites.add((sub.lineno, f"llm.{sub.func.attr}"))
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and "/api/" in sub.value:
            endpoint = endpoint or sub.value
    return Node(f"{module}.{qual}", module, qual, fn.lineno, ast.get_source_segment(text, fn) or "",
                frozenset(refs), tuple(sorted(sites)), http_line, endpoint)


def _collect(tree: ast.AST, module: str, text: str) -> list[Node]:
    out: list[Node] = []

    def visit(parent: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(parent):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(_node(child, module, prefix + child.name, text))
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return out


@lru_cache(maxsize=1)
def graph() -> dict[str, Node]:
    nodes: dict[str, Node] = {}
    for module in MODULES:
        text = (PKG / f"{module}.py").read_text()
        for node in _collect(ast.parse(text), module, text):
            nodes[node.key] = node
    return nodes


@lru_cache(maxsize=1)
def _edges() -> dict[str, tuple[str, ...]]:
    g = graph()
    by_name: dict[str, list[str]] = defaultdict(list)
    for key, node in g.items():
        by_name[node.name].append(key)
    return {key: tuple(sorted({t for ident in n.refs for t in by_name.get(ident, ()) if t != key}))
            for key, n in g.items()}


@lru_cache(maxsize=1)
def _reaches_ollama() -> frozenset[str]:
    edges, reach = _edges(), {k for k, n in graph().items() if n.http}
    changed = True
    while changed:
        changed = False
        for key, targets in edges.items():
            if key not in reach and any(t in reach for t in targets):
                reach.add(key)
                changed = True
    return frozenset(reach)


def flow(entry: str) -> Flow:
    """Everything reachable from `entry` that can lead to the Ollama request."""
    g, edges, reach = graph(), _edges(), _reaches_ollama()
    seen, queue = {entry}, deque([entry])
    while queue:
        for target in edges.get(queue.popleft(), ()):
            if target not in seen:
                seen.add(target)
                queue.append(target)
    libs = [(k, hint) for k in sorted(seen) for hint in LIBRARY_HINTS if hint in g[k].refs]
    keep = {k for k in seen if k in reach} | {entry} | {k for k, _ in libs}
    ordered = [entry] + sorted(keep - {entry}, key=lambda k: (g[k].module, g[k].line))
    edge_list = tuple((a, b) for a in ordered for b in edges.get(a, ()) if b in keep)
    libraries = tuple((*LIBRARY_HINTS[hint], k) for k, hint in libs)
    return Flow(entry, tuple(ordered), edge_list, libraries)


def label(key: str) -> str:
    n = graph()[key]
    return f"{n.module}.py:{n.line}  {n.qual}"


def source(key: str) -> str:
    return graph()[key].source


def dot(f: Flow) -> str:
    g = graph()
    out = ["digraph {", "rankdir=TB;",
           'node [shape=box, style="rounded,filled", fontsize=10, fontname="Helvetica"];',
           'edge [fontsize=9, color="#546e7a"];']
    by_module: dict[str, list[str]] = defaultdict(list)
    for key in f.nodes:
        by_module[g[key].module].append(key)
    for module, keys in by_module.items():
        out.append(f'subgraph "cluster_{module}" {{ label="{module}.py"; style=dashed; color="#90a4ae";')
        for key in keys:
            n = g[key]
            kind = "entry" if key == f.entry else "http" if n.http else "site" if n.model_sites else "plain"
            lines = [f"{module}.py:{n.line}", n.qual]
            lines += [f"line {ln}: {what}" for ln, what in n.model_sites]
            if n.http:
                lines.append(f"HTTP POST {n.endpoint or '/api/...'} at line {n.http_line}")
            text = "\\n".join(lines)
            out.append(f'"{key}" [label="{text}", fillcolor="{COLOURS[kind]}"];')
        out.append("}")
    if f.reaches_ollama:
        out.append(f'ollama [label="Ollama, local\\n127.0.0.1:11434", shape=cylinder, fillcolor="{COLOURS["http"]}"];')
        out += [f'"{key}" -> ollama [label="HTTP"];' for key in f.nodes if g[key].http]
    for lib_label, note, key in f.libraries:
        out.append(f'"lib_{key}" [label="{lib_label}\\n{note}", shape=note, fillcolor="{COLOURS["library"]}"];')
        out.append(f'"{key}" -> "lib_{key}" [style=dashed];')
    out += [f'"{a}" -> "{b}";' for a, b in f.edges]
    out.append("}")
    return "\n".join(out)


@lru_cache(maxsize=None)
def _lines(module: str) -> tuple[str, ...]:
    return tuple((PKG / f"{module}.py").read_text().splitlines())


def call_sites(f: Flow) -> list[dict]:
    """Every line in this flow that talks to the model, in the order the flow reaches it."""
    g, rows, seen = graph(), [], set()
    for key in f.nodes:
        n = g[key]
        spots = [(ln, f"calls llm.{what.split('.')[-1]}") for ln, what in n.model_sites]
        if n.http:
            spots.append((n.http_line, "sends the HTTP POST to Ollama"))
        for ln, what in spots:
            if (n.module, ln) in seen:
                continue
            seen.add((n.module, ln))
            rows.append({"file": f"{n.module}.py", "line": ln, "function": n.qual, "what happens": what,
                         "code": _lines(n.module)[ln - 1].strip()})
    return rows
