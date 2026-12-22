"""Read-side helpers for experiment folders (used by the dashboard and the CLI).

    python -m lab.report                      list runs
    python -m lab.report <run-dir>            print the summary table
    python -m lab.report <run-A> <run-B>      compare two runs (e.g. local vs aws)
"""

from __future__ import annotations

import json
import os
import sys

from lab.run import RUNS, print_summary


def list_runs(root: str = RUNS) -> list[str]:
    if not os.path.isdir(root):
        return []
    return sorted((os.path.join(root, d) for d in os.listdir(root) if os.path.exists(os.path.join(root, d, "summary.json"))), reverse=True)


def load_summary(run: str) -> dict:
    return json.load(open(os.path.join(run, "summary.json")))


def load_env(run: str) -> dict:
    p = os.path.join(run, "env.json")
    return json.load(open(p)) if os.path.exists(p) else {}


def load_results(run: str) -> list[dict]:
    p = os.path.join(run, "results.jsonl")
    return [json.loads(line) for line in open(p)] if os.path.exists(p) else []


def load_spans(run: str, run_id: str) -> list[dict]:
    p = os.path.join(run, "traces.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    with open(p) as fh:
        for line in fh:
            if run_id in line:
                d = json.loads(line)
                if d["resource"].get("run_id") == run_id:
                    out.append(d)
    return sorted(out, key=lambda s: s["start_time_unix_nano"])


def provenance(run: str) -> dict:
    """What kind of evidence this run is: measured (real model tokens), simulated (scripted stub), or mixed."""
    s = load_summary(run)
    srcs = {t for d in s["subjects"].values() for t in d["metrics"]["token_sources"]}
    return {"token_sources": sorted(srcs), "simulated_model": "simulated" in srcs, "environment": (load_env(run).get("environment") or "local")}


def main() -> None:
    args = sys.argv[1:]
    if not args:
        for r in list_runs():
            print(r)
    elif len(args) == 1:
        print_summary(args[0])
    else:
        for r in args:
            print_summary(r)


if __name__ == "__main__":
    main()
