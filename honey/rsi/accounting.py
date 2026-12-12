"""Per-session learning counters. Count a source turn once, in its own week and exposure arm."""
from __future__ import annotations

from datetime import date

from honey import metrics, paths
from honey.hashing import sha256
from honey.rsi import curate, digest, revisions, store, text


def session_id(key):
    return sha256(key.encode()).hexdigest()[:24]


def outcome_id(key, row):
    """A prompt and its observer outcome are two views of one event."""
    if row.get("t") is not None:
        return sha256(f"{key}:{row.get('task', '')}:{row['t']}".encode()).hexdigest()[:32]
    return row.get("event_id") or curate.event_id(key, row)


def score(key, row, skill, field):
    revisions.bump(skill, field, key.split("-", 1)[0], version=row.get("skill_sha", ""),
                   event_id=outcome_id(key, row), ts=row.get("ts", ""))


def _week(ts):
    try:
        day = date.fromisoformat(ts[:10])
    except (TypeError, ValueError):
        day = date.fromisoformat(text.now()[:10])
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02}"


def _observe_skill(key, row):
    if row.get("e") == "skill":
        score(key, row, row.get("name", ""), "inv_user" if row.get("by") == "user" else "inv_model")
    elif row.get("e") == "skill_outcome":
        outcome = row.get("outcome", "neutral")
        if outcome not in ("pos", "neg", "neutral", "cont", "uncertain"):
            return
        if outcome in ("pos", "neg") and (row.get("attribution") not in ("explicit", "single-task")
                or row.get("feedback_kind") != ("accept" if outcome == "pos" else "behavior")):
            outcome = "uncertain"
        score(key, row, row.get("name", ""), outcome)


def _exposures(key, history):
    if not any(r.get("e") == "inject" and r.get("ids") for r in history):
        return {}
    state = store.read_json(paths.path("state", "sessions", key + ".json"), {}) or {}
    project = digest.session_project(history, state)
    skills = {r["name"].split(":")[-1] for r in history if r.get("e") == "skill" and r.get("name")}
    return {b["id"]: b for b in curate.load()
            if curate.in_scope(b.get("scope"), key.split("-", 1)[0], project, skills)}


def _count_injections(token, injected):
    if not injected:
        return
    ledger, touched = curate.load(), False
    for b in ledger:
        if b.get("id") not in injected:
            continue
        recent = b.setdefault("injection_sessions", [])
        if token not in recent:
            recent.append(token)
            del recent[:-128]
            b["injected"] = b.get("injected", 0) + 1
            touched = True
    if touched:
        curate.save(ledger)


def observe(key: str, rows: list, history=None) -> None:
    history = history if history is not None else rows
    agent, token = key.split("-", 1)[0], session_id(key)
    prof = store.read_json(paths.path("profile.json"), {}) or {}
    observed = prof.setdefault("observed", {})
    start = max(len(history) - len(rows), observed.get(token, 0))
    if start >= len(history):
        return
    ledger = _exposures(key, history)
    held = exposed = initial_mode = False
    last_stop, seen, injected = None, set(), set()
    weekly = prof.setdefault("weekly", {})
    for offset, r in enumerate(history):
        e = r.get("e")
        if e == "start":
            held, initial_mode = bool(r.get("holdout")), bool(r.get("delusional"))
            exposed = False
            last_stop = None
        if e == "inject" and isinstance(r.get("ids"), list):
            ids = [i for i in r["ids"] if isinstance(i, str) and i in ledger]
            if ids:
                exposed = True
                injected.update(ids)
        elif e == "stop":
            last_stop = r
        user = e == "prompt" and r.get("origin") == "user"
        mode = "delusional" if r.get("delusional", initial_mode) else "plain"
        arms = [mode] if user else []
        if user and held != exposed:
            arms.append("holdout" if held else "exposed")
        bucket = f"{_week(r.get('ts'))}:{agent}"
        # Walk the prefix to recover mode, injection and session membership after
        # a resume or a month rollover. Only the suffix changes saved counters.
        if user or e in ("tool", "skill", "note"):
            for field in ["sessions"] + [arm + "_sessions" for arm in arms]:
                if (bucket, field) not in seen:
                    seen.add((bucket, field))
                    if offset >= start:
                        w = weekly.setdefault(bucket, {})
                        w[field] = w.get(field, 0) + 1
        if offset < start:
            continue
        _observe_skill(key, r)
        w = weekly.setdefault(bucket, {})
        for counter in ("sessions", "user_turns", "correction", "still", "frustration", "accept",
                        "continue", "false_done", "unneeded_q", "tool_fail", "compact", "notes"):
            w.setdefault(counter, 0)
        if user:
            sig = set(r.get("sig", []))
            w["user_turns"] += 1
            for s in ("correction", "still", "frustration", "accept", "continue"):
                w[s] += s in sig
            for arm in arms:
                w[arm + "_turns"] = w.get(arm + "_turns", 0) + 1
                w[arm + "_correction"] = w.get(arm + "_correction", 0) + ("correction" in sig)
            if (last_stop and last_stop.get("done") and sig & {"correction", "still", "error_paste"}
                    and r.get("feedback_kind", "behavior") == "behavior"):
                w["false_done"] += 1
            if last_stop and last_stop.get("ends_q") and "continue" in sig:
                w["unneeded_q"] += 1
        elif e in ("tool_fail", "compact", "note"):
            w["notes" if e == "note" else e] += 1
        elif e == "tool":
            for field, value in (r.get("metrics") or {}).items():
                if field in metrics.FIELDS and type(value) in (int, float) and value >= 0:
                    name = "eff_" + field
                    w[name] = w.get(name, 0) + value
    _count_injections(token, injected)
    observed[token] = len(history)
    store.write_json(paths.path("profile.json"), prof, sort=True)
