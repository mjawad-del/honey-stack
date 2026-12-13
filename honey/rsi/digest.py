"""Deterministic session digest for the reflector: a numbered timeline of signals, ≤ DIGEST_MAX chars."""
from __future__ import annotations

import glob
import os
import re

from honey import paths
from honey.rsi import curate, signals, store, text

DIGEST_MAX = 12000
LLM_WORTHY = {"correction", "still", "frustration", "error_paste", "directive"}


def session_files(key: str) -> list:
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return []
    return sorted(glob.glob(paths.path("events", "*", key + ".jsonl")))


def load_events(key: str) -> list:
    rows = []
    for f in session_files(key):
        rows.extend(store.read_jsonl(f))
    return rows


def worth_reflecting(rows: list, min_turns: int = 3) -> bool:
    turns = sum(1 for r in rows if r.get("e") == "prompt" and r.get("origin") == "user")
    sig = any(LLM_WORTHY & set(r.get("sig", [])) for r in rows if r.get("e") == "prompt")
    neg_skill = any(r.get("e") == "skill_outcome" and r.get("outcome") == "neg" for r in rows)
    fails = sum(1 for r in rows if r.get("e") == "tool_fail")
    return turns >= min_turns and (sig or neg_skill or fails >= 3)


def session_projects(rows, state):
    projects = {r["proj"] for r in rows if r.get("e") == "start" and isinstance(r.get("proj"), str) and r["proj"]}
    if isinstance(state.get("project"), str) and state["project"]:
        projects.add(state["project"])
    return projects


def session_project(rows, state):
    """A split batch must never infer an identity from the current working directory."""
    projects = session_projects(rows, state)
    project = next(iter(projects)) if len(projects) == 1 else ""
    return "" if paths.legacy_project(project) else project


def build(key: str, rows: list = None, *, history=None, include_rules=True):
    """(digest_text, {signal_id: event}, meta). Corrections and notes are kept first if truncation is needed."""
    rows = rows if rows is not None else load_events(key)
    agent = key.split("-", 1)[0]
    history = rows if history is None else history
    quarantined = any(r.get("xc") for r in rows)
    turns = sum(1 for r in rows if r.get("e") == "prompt")
    state = store.read_json(paths.path("state", "sessions", key + ".json"), {}) or {}
    projects = session_projects(history, state)
    if len(projects) > 1 or any(paths.legacy_project(p) for p in projects):
        return "Conflicting session projects", {}, {"agent": agent, "project": "", "identity_valid": False,
                                                     "quarantined": True, "project_conflict": True,
                                                     "injected_ids": [], "existing_ids": []}
    project = next(iter(projects), "")
    skills = sorted({r["name"].split(":")[-1] for r in rows if r.get("e") == "skill" and r.get("name")})
    ledger = {b["id"]: b for b in (curate.load() if include_rules else [])
              if curate.in_scope(b.get("scope"), agent, project, skills) and curate.eligible(b)}
    # Replay the prefix to recover the current exposure window, never infer it from cached IDs.
    offset = len(history) - len(rows)
    held, window = False, 0
    exposed, exposure = {}, {}
    lines, ids, priority = [], {}, []
    n = 0
    fails = {}
    last_stop = None
    for index, r in enumerate(history):
        e = r.get("e")
        if e == "start":
            held, window = bool(r.get("holdout")), index + 1
            exposed.clear()
            last_stop = None
        elif e == "inject" and not held and isinstance(r.get("ids"), list):
            for bid in r["ids"]:
                if isinstance(bid, str) and bid in ledger and ledger[bid]["status"] == "active":
                    exposed[bid] = window
        if index < offset:
            continue
        t = r.get("t", 0)
        line = None
        if e == "prompt" and (r.get("sig") or r.get("q")):
            line = f"t{t} user/{'+'.join(r.get('sig', [])) or 'plain'} \"{r.get('q', '')}\""
            if r.get("prev"):
                line += f" | prev-assistant \"{r['prev'][-200:]}\""
            if last_stop and last_stop.get("done") and set(r.get("sig", [])) & (signals.NEGATIVE | {"error_paste"}):
                line += " [after a done-claim]"
        elif e == "skill":
            line = f"t{t} skill {r.get('name')} by={r.get('by')}"
        elif e == "skill_outcome":
            line = f"t{t} skill-outcome {r.get('name')} = {r.get('outcome')}"
        elif e == "tool" and exposed and r.get("cmd") and not r.get("xc"):
            line = f"t{t} command (cite for a command violation) {text.redact(r['cmd'], 160)}"
        elif e == "tool_fail":
            k = (r.get("tool"), (r.get("err") or "")[:60])
            fails[k] = fails.get(k, 0) + 1
            if fails[k] == 1:
                line = f"t{t} tool_fail {r.get('tool')}: \"{r.get('err', '')}\""
        elif e == "guard":
            line = f"t{t} guard {r.get('decision')}: {r.get('reason')}"
        elif e == "receipt_gap":
            line = f"t{t} receipt gap ({r.get('kind')}, advisory, stop not blocked): {r.get('reason', '')}"
        elif e == "receipt_nag":  # legacy events from before the gate became advisory
            line = f"t{t} receipt-gate blocked a stop (legacy event, reason not recorded)"
        elif e == "note":
            line = f"t{t} user note saved {r.get('id')} [{r.get('scope')}]"
        elif e == "stop":
            last_stop = r
            if r.get("ends_q"):
                line = f"t{t} assistant ended with a question"
        elif e == "compact":
            line = f"t{t} context compacted"
        elif e == "cmd":
            line = f"t{t} command {r.get('cmd')}"
        if line:
            n += 1
            sid = f"s{n}"
            ids[sid] = r
            if exposed:
                exposure[sid] = exposed.copy()
                line += " [exposed: " + ", ".join(exposed) + "]"
            lines.append(f"{sid} {line}")
            if e in ("prompt", "note") and set(r.get("sig", [])) & {"correction", "note", "directive"}:
                priority.append(len(lines) - 1)
    for (tool, err), c in fails.items():
        if c > 1:
            lines.append(f"   ({tool} failed {c}× with \"{err}\")")
    head = [f"SESSION {key} project={project} turns={turns} quarantined={'yes' if quarantined else 'no'}"]
    injected_ids = list(dict.fromkeys(bid for seen in exposure.values() for bid in seen))
    if injected_ids:
        head.append("ACTIVE RULES INJECTED: " + " | ".join(
            f"{i} WHEN {curate.clean_when(ledger[i]['when'])} THEN {curate.clean_then(ledger[i]['then'])}" for i in injected_ids if i in ledger))
    kws = set()
    for r in rows:
        kws.update(r.get("kw", []) or [])
    existing = sorted(ledger.values(), key=lambda b: -len(set(b.get("keys", [])) & kws))[:12]
    if existing:
        head.append("EXISTING RULES (update/supersede these by id rather than duplicating): " + " | ".join(
            f"{b['id']} [{b['status']}] WHEN {b['when']} THEN {b['then']}" for b in existing))
    never = [r for r in (store.read_jsonl(paths.path("never.jsonl")) if include_rules else [])
             if curate.in_scope(r.get("scope") or ledger.get(r.get("id"), {}).get("scope"), agent, project, skills)][-20:]
    if never:
        head.append("DO-NOT-PROPOSE: " + " | ".join(text.redact(x.get("text", ""), 120) for x in never))
    head.append("TIMELINE")
    body = "\n".join(head + lines)
    if len(body) > DIGEST_MAX:
        keep = [lines[i] for i in priority]
        rest = [l for i, l in enumerate(lines) if i not in set(priority)]
        budget = DIGEST_MAX - len("\n".join(head + keep)) - 40
        tail = []
        for l in reversed(rest):
            if budget - len(l) - 1 < 0:
                break
            tail.insert(0, l)
            budget -= len(l) + 1
        selected = keep + ["… (earlier events truncated)"] + tail
        body = "\n".join(head + selected)
        remaining = DIGEST_MAX - len("\n".join(head))
        visible = set()
        for line in selected:
            remaining -= len(line) + 1
            if remaining < 0:
                break
            visible.add(line.partition(" ")[0])
        ids = {sid: row for sid, row in ids.items() if sid in visible}
        exposure = {sid: seen for sid, seen in exposure.items() if sid in ids}
    versions = {bid: curate.rule_version(ledger[bid]) for bid in injected_ids}
    return body[:DIGEST_MAX], ids, {"project": project, "identity_valid": bool(project),
                                     "quarantined": quarantined, "turns": turns, "exposure": exposure,
                                     "rule_versions": versions,
                                     "start": len(history) - len(rows), "upto": len(history), "agent": agent, "skills": skills,
                                     "injected_ids": injected_ids, "existing_ids": [b["id"] for b in existing]}


def scope_audit() -> dict:
    """Read-only impact estimate against today's ledger. Never return user text or project identifiers."""
    ledger = {b['id']: b for b in curate.load() if isinstance(b, dict) and isinstance(b.get('id'), str)}
    result = dict(digests=0, missing_project=0, recoverable_project=0, unresolved_project=0,
                  foreign_references=0, retained_project_references=0, unknown_references=0,
                  affected_digests=0, malformed_digests=0, ambiguous_project_rules=0, legacy_global_graduations=0)
    for b in ledger.values():
        scope = b.get('scope') or ''
        if (scope in ('global', 'user') and b.get('status') == 'archived'
                and '[graduated to instructions]' in (b.get('why') or '')
                and not b.get('deliveries') and not b.get('withdrawn')):
            result['legacy_global_graduations'] += 1
        if curate.ambiguous_project(b):
            result['ambiguous_project_rules'] += 1
    for file in glob.glob(paths.path('digests', '*.json')):
        result['digests'] += 1
        data = store.read_json(file)
        key = os.path.basename(file)[:-5]
        if (not isinstance(data, dict) or not isinstance(data.get('meta'), dict)
                or not isinstance(data.get('digest'), str) or not re.fullmatch(r'[\w-]+', key)):
            result['malformed_digests'] += 1
            continue
        saved = data['meta'].get('project')
        project = session_project(load_events(key), {'project': saved})
        result['missing_project'] += not bool(saved)
        result['recoverable_project'] += not saved and bool(project)
        result['unresolved_project'] += not bool(project)
        header = data['digest'].split('\nTIMELINE', 1)[0]
        before = result['foreign_references']
        for line in header.splitlines():
            if not line.startswith(('EXISTING RULES', 'ACTIVE RULES INJECTED')):
                continue
            for bid in re.findall(r'\bb-(?:[a-f0-9]{6}){1,2}\b', line):
                scope = ledger.get(bid, {}).get('scope', '')
                if not scope or (scope.startswith('project:') and not project):
                    result['unknown_references'] += 1
                elif scope.startswith('project:'):
                    result['retained_project_references' if scope == 'project:' + project else 'foreign_references'] += 1
        result['affected_digests'] += before != result['foreign_references']
    return result
