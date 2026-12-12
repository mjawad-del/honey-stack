"""Reflector golden cases, rebuilt from scoped evidence without telling the model the answer."""
from __future__ import annotations

import json
import os
import re

from honey import paths
from honey.rsi import curate, digest, reflect, store, text

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_CASES, MAX_USD = 20, 0.05


def _input(g, key):
    """Old saved digests can contain foreign rules. Use only their window metadata."""
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key) or reflect._disabled(key):
        return None
    source = curate.get(g.get("id"))
    if not source or source.get("scope") != g.get("scope", source.get("scope")):
        return None
    saved = store.read_json(paths.path("digests", key + ".json"))
    if not isinstance(saved, dict) or not isinstance(saved.get("meta"), dict):
        return None
    rows, old = digest.load_events(key), saved["meta"]
    start, end = old.get("start", 0), old.get("upto", len(rows))
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(rows):
        return None
    body, ids, meta = digest.build(key, rows[start:end], history=rows, include_rules=False)
    if (not ids or not meta["project"] or old.get("project") and old["project"] != meta["project"]
            or not curate.in_scope(source.get("scope"), meta["agent"], meta["project"], meta["skills"])):
        return None
    return body


def run(dry: bool = False) -> str:
    gold = [g for g in store.read_jsonl(paths.path("golden.jsonl")) if g.get("decision") in ("apply", "edit", "never")]
    cases = []
    for g in gold:
        for key in g.get("sessions", []):
            if _input(g, key):
                cases.append((g, key))
                break
        if len(cases) == MAX_CASES:
            break
    if not cases:
        return "No eligible golden cases with recoverable scoped evidence."
    if dry:
        return f"{len(cases)} eligible golden cases. Estimated usage ${0.002 * len(cases):.3f}."
    with open(os.path.join(HERE, "prompts", "reflector.md"), encoding="utf-8") as f:
        system = f.read()
    with open(os.path.join(HERE, "schemas", "reflection.schema.json"), encoding="utf-8") as f:
        schema = json.load(f)
    ok = attempted = 0
    for g, key in cases:
        if reflect.budget_block(reflect.engine()[0] or "", amount=MAX_USD):
            break
        body = _input(g, key)
        if not body:
            continue
        try:
            with store.unlocked():
                res, _, _ = reflect.reflect_call(system, body, schema, MAX_USD, key, job="golden")
        except (reflect.SessionPaused, reflect.BudgetExceeded):
            continue
        if reflect._disabled(key) or body != _input(g, key):
            continue
        attempted += 1
        hit = any(text.jaccard(c.get("when", "") + " " + c.get("then", ""), g["when"] + " " + g["then"]) >= 0.4
                  for c in res.get("candidates", []))
        ok += hit == (g["decision"] != "never")
    return f"golden: {ok}/{attempted} decisions reproduced ({len(cases) - attempted} deferred)"
