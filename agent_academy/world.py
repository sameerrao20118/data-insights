"""A tiny invented online shop: the data and tools every demo works on. Nothing here is real."""

from __future__ import annotations

import ast
import math
import operator
import re
from collections import Counter

POLICIES = {
    "returns": "Items can be returned within 30 days of delivery. Opened software cannot be returned.",
    "refunds": "Refunds go to the original payment method within 5 business days. Refunds over 100 EUR need manager approval.",
    "shipping": "Standard shipping takes 3 to 5 business days and is free above 50 EUR. Express shipping costs 12 EUR and takes 1 day.",
    "warranty": "Electronics carry a 2 year warranty against manufacturing faults. Water damage is not covered.",
    "cancellation": "An order can be cancelled free of charge until it has shipped.",
    "privacy": "Customer data is kept for 6 years and is never sold to third parties.",
    "loyalty": "Members earn 1 point per EUR spent. 100 points give a 5 EUR voucher.",
    "damaged": "Report items damaged in transit within 48 hours with a photo to get a free replacement.",
}

ORDERS = {
    "A100": {"customer": "Maya", "item": "Noise-cancelling headphones", "total_eur": 180.0, "status": "delivered", "days_since_delivery": 12},
    "A101": {"customer": "Jon", "item": "Coffee grinder", "total_eur": 45.0, "status": "shipped", "days_since_delivery": None},
    "A102": {"customer": "Priya", "item": "Mechanical keyboard", "total_eur": 95.0, "status": "processing", "days_since_delivery": None},
    "A103": {"customer": "Sam", "item": "Desk lamp", "total_eur": 30.0, "status": "delivered", "days_since_delivery": 41},
}

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.USub: operator.neg}


def _calc(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_calc(node.left), _calc(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_calc(node.operand))
    raise ValueError("only + - * / on numbers is allowed")


def _words(text: str) -> list[str]:
    stop = {"the", "a", "an", "is", "are", "of", "to", "in", "on", "i", "my", "can", "do", "how", "what", "and", "for", "it"}
    return [w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in stop]


def retrieve(query: str, k: int = 2) -> list[tuple[str, float]]:
    """Keyword retrieval (TF-IDF overlap): small, deterministic and easy to inspect."""
    docs = {d: Counter(_words(d + " " + t)) for d, t in POLICIES.items()}
    n = len(docs)
    scores = {}
    for doc, tf in docs.items():
        s = sum((1 + math.log(tf[w])) * math.log(1 + n / sum(w in o for o in docs.values()))
                for w in set(_words(query)) if tf[w])
        scores[doc] = round(s, 2)
    return sorted(((d, s) for d, s in scores.items() if s > 0), key=lambda x: -x[1])[:k]


class Shop:
    """One instance per run, so a refund in one demo never leaks into the next."""

    def __init__(self):
        self.orders = {k: dict(v) for k, v in ORDERS.items()}
        self.refunded: list[str] = []

    def get_order(self, order_id: str) -> dict:
        return self.orders.get(str(order_id).upper().strip(), {"error": f"no order {order_id}"})

    def search_policy(self, query: str) -> dict:
        return {d: POLICIES[d] for d, _ in retrieve(query)} or {"error": "no matching policy"}

    def calculator(self, expression: str) -> dict:
        try:
            return {"result": round(_calc(ast.parse(str(expression), mode="eval").body), 4)}
        except (SyntaxError, ValueError, ZeroDivisionError) as exc:
            return {"error": str(exc)}

    def refund_order(self, order_id: str) -> dict:
        order = self.get_order(order_id)
        if "error" in order:
            return order
        self.refunded.append(str(order_id).upper())
        order["status"] = "refunded"
        return {"refunded_eur": order["total_eur"], "order_id": str(order_id).upper()}

    def call(self, name: str, args: dict) -> dict:
        if name not in TOOL_SPECS:
            return {"error": f"unknown tool {name}"}
        try:
            return getattr(self, name)(**args)
        except TypeError as exc:
            return {"error": f"bad arguments: {exc}"}


def _spec(name: str, description: str, param: str, param_help: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "required": [param],
                       "properties": {param: {"type": "string", "description": param_help}}}}}


TOOL_SPECS = {
    "get_order": _spec("get_order", "Look up one order by its id.", "order_id", "e.g. A100"),
    "search_policy": _spec("search_policy", "Search the shop's policy documents.", "query", "what to look for"),
    "calculator": _spec("calculator", "Evaluate arithmetic.", "expression", "e.g. 180*0.15"),
    "refund_order": _spec("refund_order", "Refund an order. This moves money.", "order_id", "e.g. A100"),
}
READ_ONLY = ("get_order", "search_policy", "calculator")
