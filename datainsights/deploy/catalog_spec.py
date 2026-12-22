"""
The semantic layer, compiled into a business catalog for SageMaker Unified
Studio -- ONE derivation for every data product, any schema:

    config/semantic_model.yaml   canonical concepts (what things MEAN)
    config/entities_*.yaml       physical contract (grain, keys, types, notes)
    config/bindings/*.yaml       concept field -> physical column, and joins
    config/marketplace.yaml      domains, data products, consumers, definitions
    config/categories.yaml       the NBA business vocabulary
                  |
                  v
    infra/terraform/stacks/20-data-mesh/catalog_spec.json

What the JSON drives:
  * Terraform (10-foundation): one lake bucket per domain;
  * Terraform (20-data-mesh): glossaries + terms, metadata form types,
    the publisher / subscriber / governance SMUS projects;
  * Terraform (30-agents): the Gateway's grants, from `agent_consumer`'s
    subscriptions;
  * datainsights/deploy/marketplace.py: per-asset README, contract and
    relationship forms, glossary terms on the asset and its columns,
    data products, and the subscribe -> approve loop.

Nothing here is specific to FDM or banking: a new schema is a new
contract + binding pair listed in marketplace.yaml (the onboarding kit
proposes both). Relationships are DERIVED, never hand-typed: from a
binding's joins, and from any concept field named like another concept's
key (Account.party_id -> Party.party_id).

    python -m datainsights.deploy.catalog_spec            # regenerate
    python -m datainsights.deploy.catalog_spec --check    # CI: exit 1 if stale
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

import yaml

from datainsights.deploy.lake_contract import REPO_ROOT

DEFAULT_MARKETPLACE = os.path.join(REPO_ROOT, "config", "marketplace.yaml")
DEFAULT_CATEGORIES = os.path.join(REPO_ROOT, "config", "categories.yaml")
DEFAULT_OUT = os.path.join(REPO_ROOT, "infra", "terraform", "stacks", "20-data-mesh", "catalog_spec.json")

CONCEPT_GLOSSARY = "Banking concepts"
CATEGORY_GLOSSARY = "NBA categories"
README_LIMIT = 2000  # DataZone asset description limit is 2048

FORM_TYPES = {
    # Smithy models for DataZone metadata form types. Plain strings on
    # purpose: the values are generated text, and a string form never
    # fails a revision on a type mismatch.
    "DataProductContract": """structure DataProductContract {
    domain: String
    owner: String
    grain: String
    primaryKey: String
    bitemporal: String
    asOfRule: String
    freshness: String
    provenance: String
    restrictedColumns: String
    contractRef: String
}""",
    "DataRelationships": """structure DataRelationships {
    relationships: String
    joinGuidance: String
}""",
}


def _load(path: str) -> dict:
    with open(path if os.path.isabs(path) else os.path.join(REPO_ROOT, path)) as f:
        return yaml.safe_load(f)


def _columns(entity_spec: dict) -> dict[str, dict]:
    cols = {}
    for nullable_default, block in ((False, "required_columns"), (True, "optional_columns")):
        for name, col in (entity_spec.get(block) or {}).items():
            col = dict(col or {})
            col.setdefault("nullable", nullable_default)
            cols[name] = col
    return cols


def _concept_columns(binding: dict, contract: dict) -> tuple[dict, list]:
    """(entity, column) -> [concept.field, ...] and the join relationships."""
    usage: dict[tuple[str, str], list[str]] = {}
    joins = []

    def use(entity, column, label):
        usage.setdefault((entity, column), []).append(label)

    for concept, b in (binding.get("concepts") or {}).items():
        if not isinstance(b, dict) or b.get("unavailable") or "entity" not in b:
            continue
        base = b["entity"]
        for field, col in (b.get("fields") or {}).items():
            use(base, col, f"{concept}.{field}")
        for field, spec in (b.get("derived") or {}).items():
            if isinstance(spec, dict) and spec.get("from"):
                use(base, spec["from"], f"{concept}.{field}")
        bt = b.get("bitemporal")
        if isinstance(bt, dict):
            use(base, bt["valid_from"], f"{concept}.valid_from")
            use(base, bt["valid_to"], f"{concept}.valid_to")
        seen = [base]
        for j in b.get("joins") or []:
            key = j["on"]
            # the join key lives on the base entity or on an entity joined before it
            left = next((e for e in seen if key in _columns(contract["entities"].get(e, {}))), base)
            joins.append({"from": (j["entity"], key), "to": (left, key),
                          "why": f"{concept} joins {j['entity']} on {key}"})
            for field, col in (j.get("fields") or {}).items():
                use(j["entity"], col, f"{concept}.{field}")
            seen.append(j["entity"])
    return usage, joins


def _key_relationships(model: dict, usage: dict) -> list:
    """A field named like another concept's (single-column) key references it."""
    keys = {c: spec["key"] for c, spec in model["concepts"].items() if isinstance(spec.get("key"), str)}
    owner_of = {}  # concept key field -> (entity, column) that holds the concept's own key
    for (entity, column), labels in usage.items():
        for label in labels:
            concept, field = label.split(".", 1)
            if keys.get(concept) == field:
                owner_of.setdefault(field, (entity, column, concept))
    rels = []
    for (entity, column), labels in sorted(usage.items()):
        for label in labels:
            concept, field = label.split(".", 1)
            target = owner_of.get(field)
            if target and keys.get(concept) != field and (target[0], target[1]) != (entity, column):
                rels.append({"from": (entity, column), "to": (target[0], target[1]),
                             "why": f"{concept}.{field} references {target[2]}"})
    return rels


def compile_spec(marketplace_path: str = DEFAULT_MARKETPLACE, categories_path: str = DEFAULT_CATEGORIES) -> dict:
    mp = _load(marketplace_path)
    model = _load(mp["semantic_model"])
    restricted = {r["column"]: r for r in mp.get("restricted") or []}

    assets, relationships = {}, []
    for src in mp["sources"]:
        contract, binding = _load(src["contract"]), _load(src["binding"])
        usage, joins = _concept_columns(binding, contract)
        rels = joins + _key_relationships(model, usage)
        tables = {e: s["physical_table"].lower() for e, s in contract["entities"].items()}
        # a join and a key reference often describe the same pair: one
        # undirected relationship per column pair, every reason kept
        merged: dict[tuple, dict] = {}
        for r in rels:
            if r["from"][0] not in tables or r["to"][0] not in tables:
                continue
            ends = sorted([(tables[r["from"][0]], r["from"][1].lower(), contract["entities"][r["from"][0]]["domain"]),
                           (tables[r["to"][0]], r["to"][1].lower(), contract["entities"][r["to"][0]]["domain"])])
            rel = merged.setdefault(tuple(ends), {
                "from": f"{ends[0][0]}.{ends[0][1]}", "to": f"{ends[1][0]}.{ends[1][1]}",
                "from_domain": ends[0][2], "to_domain": ends[1][2], "reasons": set()})
            rel["reasons"].add(r["why"])
        relationships += [{**{k: v for k, v in r.items() if k != "reasons"}, "why": "; ".join(sorted(r["reasons"]))}
                          for r in merged.values()]
        for entity, spec in contract["entities"].items():
            domain, table = spec["domain"], spec["physical_table"].lower()
            cols = _columns(spec)
            columns, concepts = {}, set()
            for name, col in cols.items():
                labels = sorted(usage.get((entity, name), []))
                concepts |= {lab.split(".")[0] for lab in labels}
                desc = [f"{col.get('type', 'string')}{'' if col['nullable'] else ', required'}"]
                if col.get("allowed"):
                    desc.append("values: " + ", ".join(map(str, col["allowed"])))
                if col.get("format"):
                    desc.append(str(col["format"]))
                if labels:
                    desc.append("means: " + ", ".join(labels))
                key = f"{entity}.{name}"
                if key in restricted:
                    desc.append("RESTRICTED: " + restricted[key]["reason"])
                columns[name.lower()] = {"description": "; ".join(desc), "terms": sorted({lab.split(".")[0] for lab in labels}),
                                         "restricted": key in restricted}
            bitemporal = {"EFFECTIVE_START_DT", "EFFECTIVE_END_DT"} <= set(cols)
            assets[f"{domain}.{table}"] = {
                "domain": domain, "table": table, "entity": entity,
                "description": spec.get("grain", ""),
                "terms": sorted(concepts),
                "columns": columns,
                "contract": {
                    "domain": domain,
                    "owner": mp["domains"][domain]["owner"],
                    "grain": spec.get("grain", ""),
                    "primaryKey": ", ".join(c.lower() for c in spec.get("primary_key", [])),
                    "bitemporal": "yes" if bitemporal else "no",
                    "asOfRule": ("valid at date D: effective_start_dt <= D AND (effective_end_dt IS NULL OR effective_end_dt > D)"
                                 if bitemporal else "not versioned"),
                    "freshness": mp["domains"][domain].get("freshness", ""),
                    "provenance": "invented table shape (synthetic)" if str(spec.get("note", "")).startswith("Invented")
                                  else "contracted columns",
                    "restrictedColumns": ", ".join(k.split(".", 1)[1].lower() for k in restricted if k.startswith(entity + ".")),
                    "contractRef": src["contract"],
                },
            }

    for domain, d in mp["domains"].items():
        for table, a in (d.get("assets") or {}).items():
            assets[f"{domain}.{table}"] = {
                "domain": domain, "table": table, "entity": None, "description": a["description"],
                "terms": [], "columns": {},
                "contract": {"domain": domain, "owner": d["owner"], "grain": a.get("grain", ""),
                             "primaryKey": ", ".join(a.get("primary_key", [])),
                             "bitemporal": "yes" if a.get("bitemporal") else "no", "asOfRule": "not versioned",
                             "freshness": d.get("freshness", ""), "provenance": "declared in config/marketplace.yaml",
                             "restrictedColumns": "", "contractRef": "config/marketplace.yaml"},
            }

    # relationships + README per asset
    for key, a in assets.items():
        mine = [r for r in relationships if r["from"].split(".")[0] == a["table"] or r["to"].split(".")[0] == a["table"]]
        lines = sorted({f"{r['from']} = {r['to']} ({r['why']})" for r in mine})
        cross = sorted({"<->".join(sorted([r["from_domain"], r["to_domain"]])) for r in mine
                        if r["from_domain"] != r["to_domain"]})
        a["relationships"] = {"relationships": "\n".join(lines) or "none declared",
                              "joinGuidance": ("Join only on the relationships listed. " +
                                               ("Cross-domain: " + ", ".join(cross) + ". " if cross else "") +
                                               ("Bi-temporal: apply the as-of rule to every versioned side of a join."
                                                if a["contract"]["bitemporal"] == "yes" else ""))}
        a["readme"] = _readme(a, lines)

    # data products
    products = {}
    for name, p in mp["data_products"].items():
        tables = p.get("tables") or sorted(a["table"] for a in assets.values() if a["domain"] == p["domain"])
        has_restricted = any(assets[f"{p['domain']}.{t}"]["contract"]["restrictedColumns"] for t in tables)
        allowed = sorted({c for r in restricted.values() for c in r["allowed"]}) if has_restricted else None
        products[name] = {"domain": p["domain"], "description": p["description"], "terms": p.get("terms", []),
                          "assets": tables, "restricted_to": allowed}

    consumers = mp["consumers"]
    for c, spec in consumers.items():
        for prod in spec["subscribes"]:
            if prod not in products:
                raise ValueError(f"consumer {c} subscribes to unknown data product {prod!r}")
            if products[prod]["restricted_to"] is not None and c not in products[prod]["restricted_to"]:
                raise ValueError(f"consumer {c} may not subscribe to {prod}: it carries restricted columns")

    producers, governance, agent_consumer = _project_layout(mp)

    concept_terms = {c: mp["concept_definitions"].get(c, f"Canonical concept {c}.")
                     for c, s in model["concepts"].items()}
    categories = _load(categories_path)["categories"]
    category_terms = {v["label"]: v["description"] for v in categories.values()}

    return {
        "generated_from": sorted({os.path.relpath(p, REPO_ROOT) if os.path.isabs(p) else p for p in
                                  [marketplace_path, categories_path, mp["semantic_model"]] +
                                  [s[k] for s in mp["sources"] for k in ("contract", "binding")]}),
        "governance_project": governance,
        "producers": producers,
        "agent_consumer": agent_consumer,
        "consumers": {c: {"description": v["description"], "subscribes": v["subscribes"]} for c, v in consumers.items()},
        "auto_approve": bool(mp.get("auto_approve", False)),
        "glossaries": {CONCEPT_GLOSSARY: concept_terms, CATEGORY_GLOSSARY: category_terms},
        "form_types": FORM_TYPES,
        "data_products": products,
        "assets": assets,
    }


PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def project_name(name: str) -> str:
    """The SMUS project name for a domain / consumer / governance key."""
    return name.replace("_", "-")


def _project_layout(mp: dict) -> tuple[dict, str, str]:
    """Which SMUS project publishes each domain, plus the governance and agent projects.

    Publisher, subscriber and governance roles stay distinct: a project
    may publish and govern, but never publish (or govern) and subscribe.
    """
    producers = {d: {"owner": v["owner"], "description": v["description"],
                     "project": project_name(v.get("publisher_project") or d)}
                 for d, v in mp["domains"].items()}
    consumers = {project_name(c) for c in mp["consumers"]}
    if consumers != set(mp["consumers"]):
        raise ValueError("consumer names must be SMUS project names (hyphens, not underscores)")
    governance = project_name(mp["governance_project"])
    publishers = {p["project"] for p in producers.values()}
    for name in publishers | consumers | {governance}:
        if not PROJECT_NAME.match(name):
            raise ValueError(f"{name!r} is not a valid SMUS project name ([a-z0-9-], at most 64 characters)")
    if publishers & consumers:
        raise ValueError(f"project(s) {sorted(publishers & consumers)} both publish and subscribe -- keep the roles apart")
    if governance in consumers:
        raise ValueError(f"governance project {governance!r} is also a subscriber")
    agent_consumer = mp.get("agent_consumer", "")
    if agent_consumer and agent_consumer not in mp["consumers"]:
        raise ValueError(f"agent_consumer {agent_consumer!r} is not one of the consumers")
    return producers, governance, agent_consumer


def _readme(a: dict, rel_lines: list[str]) -> str:
    c = a["contract"]
    parts = [f"## {a['table']} ({a['domain']})", a["description"] or "",
             f"**Owner:** {c['owner']}  **Freshness:** {c['freshness']}",
             f"**Grain:** {c['grain']}  **Key:** {c['primaryKey'] or 'n/a'}",
             f"**As-of:** {c['asOfRule']}"]
    if a["terms"]:
        parts.append("**Business concepts:** " + ", ".join(a["terms"]))
    if rel_lines:
        parts.append("**Joins to:**\n" + "\n".join(f"- {line}" for line in rel_lines))
    if c["restrictedColumns"]:
        parts.append(f"**Restricted columns:** {c['restrictedColumns']} -- suppression only; never select, rank or display.")
    parts.append(f"_Generated from {c['contractRef']} by datainsights/deploy/catalog_spec.py. Synthetic data._")
    text = "\n\n".join(p for p in parts if p)
    return text if len(text) <= README_LIMIT else text[: README_LIMIT - 20] + "\n\n_(truncated)_"


def render(marketplace_path: str = DEFAULT_MARKETPLACE) -> str:
    return json.dumps(compile_spec(marketplace_path), indent=2, sort_keys=True) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--marketplace", default=DEFAULT_MARKETPLACE)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--check", action="store_true", help="exit 1 if --out is stale")
    args = ap.parse_args()
    text = render(args.marketplace)
    if args.check:
        current = open(args.out).read() if os.path.exists(args.out) else ""
        sys.exit(0 if current == text else 1)
    with open(args.out, "w") as f:
        f.write(text)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
