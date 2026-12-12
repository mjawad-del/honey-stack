"""/rsi bootstrap: seed RSI from what the user's agents already know. Everything lands as *proposed* for one review."""
from __future__ import annotations

import glob
import json
import os
import re
import time

from honey import paths
from honey.rsi import curate, review, signals, store, text

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_USD = 0.25


def claude_memories() -> list:
    out = []
    cwd = os.path.realpath(os.getcwd())
    identities = {paths.project_slug(cwd), re.sub(r"[^A-Za-z0-9]", "-", cwd)}
    for fp in sorted(glob.glob(os.path.join(paths.claude_dir(), "projects", "*", "memory", "*.md"))):
        proj = os.path.basename(os.path.dirname(os.path.dirname(fp)))
        if proj not in identities or os.path.basename(fp) == "MEMORY.md":
            continue
        try:
            with open(fp, encoding="utf-8") as handle:
                s = handle.read()
        except OSError:
            continue
        m = re.search(r"^\s*type:\s*(\w+)", s, re.M)
        if not m or m.group(1) not in ("feedback", "user"):
            continue
        desc = re.search(r'^description:\s*"?(.*?)"?\s*$', s, re.M)
        body = s.split("---", 2)[-1].strip()
        out.append({"src": f"claude-memory:{proj}/{os.path.basename(fp)}", "project": proj, "type": m.group(1),
                    "text": text.redact((desc.group(1) if desc else "") + " — " + body, 700)})
    return out


def codex_memories() -> list:
    fp = os.path.join(paths.codex_dir(), "memories", "memory_summary.md")
    try:
        with open(fp, encoding="utf-8") as handle:
            s = handle.read()
    except OSError:
        return []
    m = re.search(r"^## User preferences\s*\n(.*?)(?=^## |\Z)", s, re.M | re.S)
    if not m:
        return []
    return [{"src": "codex-memory:memory_summary.md", "project": "codex", "type": "feedback", "text": text.redact(l.lstrip("- ").strip(), 500)}
            for l in m.group(1).splitlines() if l.strip().startswith("-")]


def history_baseline() -> dict:
    """Deterministic regex baseline over both prompt histories: signals per distinct week, top slash commands."""
    weeks, slash = {}, {}
    sources = [(os.path.join(paths.claude_dir(), "history.jsonl"), "display", "timestamp", 1000),
               (os.path.join(paths.codex_dir(), "history.jsonl"), "text", "ts", 1)]
    for fp, field, tsf, div in sources:
        for r in store.read_jsonl(fp):
            p = str(r.get(field) or "")
            ts = r.get(tsf) or 0
            wk = time.strftime("%G-W%V", time.gmtime(ts / div)) if ts else "unknown"
            w = weeks.setdefault(wk, {"prompts": 0, "correction": 0, "still": 0, "frustration": 0, "accept": 0})
            w["prompts"] += 1
            if p.startswith("/"):
                name = p.split()[0]
                days = slash.setdefault(name, set())
                days.add(time.strftime("%Y-%m-%d", time.gmtime(ts / div)) if ts else "?")
                continue
            for s in signals.classify(p):
                if s in w:
                    w[s] += 1
    top = sorted(((k, len(v)) for k, v in slash.items()), key=lambda x: -x[1])[:10]
    return {"weeks": dict(sorted(weeks.items())[-26:]), "slash_distinct_days": top}


def _sources():
    # Codex exposes a personal preference section. Claude memory directories
    # are workspace-specific. Never put another workspace into this import.
    visible, size = [], 0
    for it in claude_memories() + codex_memories():
        line = f"[{len(visible)}] ({it['src']}) {it['text']}"
        if size + len(line) > 40000:
            break
        visible.append(it)
        size += len(line) + 1
    return visible


def run(dry: bool = False) -> int:
    with store.job_lock():
        return _run(dry)


def _run(dry):
    with store.unlocked():
        items = _sources()
        base = history_baseline()
    found = [] if dry else review.audit()
    projects = {i["project"] for i in items}
    print(f"Sources: {len(items)} memory items from {len(projects)} projects, "
          f"{sum(w['prompts'] for w in base['weeks'].values())} prompts of history, {len(found)} toolkit findings.")
    if dry:
        print("Top slash commands by distinct days:", ", ".join(f"{k}×{n}" for k, n in base["slash_distinct_days"][:6]))
        print(f"Would make one consolidation call (≤${MAX_USD}) and queue up to 30 proposed learnings for /rsi review.")
        return 0
    prof = store.read_json(paths.path("profile.json"), {}) or {}
    prof["baseline"] = base
    store.write_json(paths.path("profile.json"), prof, sort=True)
    if not items:
        print("No memories to consolidate.")
        return 0
    from honey.rsi import reflect
    blocked = reflect.budget_block(reflect.engine()[0] or "", amount=MAX_USD)
    if blocked:
        print(f"Skipped consolidation: {blocked}.")
        return 1
    with open(os.path.join(HERE, "prompts", "consolidate.md"), encoding="utf-8") as f:
        system = f.read()
    with open(os.path.join(HERE, "schemas", "consolidate.schema.json"), encoding="utf-8") as f:
        schema = json.load(f)
    user = "\n".join(f"[{i}] ({it['src']}) {it['text']}" for i, it in enumerate(items))[:40000]
    with store.unlocked():
        result, usd, eng = reflect.reflect_call(system, user, schema, MAX_USD, job="bootstrap")
        unchanged = items == _sources()
    if not unchanged:
        print("Memory sources changed during consolidation. No proposals added.")
        return 1
    added = 0
    rows = curate.load()
    for r in (result or {}).get("rules", [])[:30]:
        when, then = text.redact(r.get("when", ""), 120), text.redact(r.get("then", ""), 200)
        indices = r.get("sources", [])
        scope = {"global": "global", "claude": "agent:claude", "codex": "agent:codex"}.get(r.get("scope"))
        if not scope or not indices or any(type(i) is not int or not 0 <= i < len(items) for i in indices):
            continue
        srcs = [items[i] for i in indices]
        if len(then) < 3 or text.injection_hit(when + " " + then) or curate.never_hit(when, then, scope):
            continue
        if any(b.get("scope") == scope and text.jaccard(b["when"] + " " + b["then"], when + " " + then) >= curate.MATCH
               for b in rows):
            continue
        ev = [{"sid": s["src"], "ts": text.now(), "q": s["text"][:300], "quarantined": False} for s in srcs[:5]]
        b = curate.new_bullet(when, then, scope, "preference", "bootstrap", int(r.get("severity", 2)), ev, "proposed")
        b["projects"] = sorted({s["project"] for s in srcs})
        rows.append(b)
        added += 1
    curate.save(rows)
    store.git_commit(f"rsi: bootstrap (+{added} proposed)")
    usage = "cost unknown" if usd is None else f"${usd:.4f}"
    print(f"Queued {added} proposed learnings ({usage} via {eng}). Next: /rsi review.")
    return 0
