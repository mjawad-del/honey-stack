"""RSI observer: turns hook payloads into a per-session event log. Deterministic, no LLM, fail-silent."""
from __future__ import annotations

import os
import re
import shlex
import sys
import time

from honey import __version__, metrics, paths
from honey.rsi import store, text

WINDOW = 3  # user turns after a skill fires during which the first signal decides its outcome
QUARANTINE_TOOLS = re.compile(r"^(?:WebFetch|WebSearch|web_search|mcp__.*)$")
SKILL_READ = re.compile(r"/skills/([\w:-]{1,60})/SKILL\.md")


def _signals():
    from honey.rsi import signals  # 18 regexes; most tool calls never need them
    return signals


def events_file(key: str) -> str:
    return paths.path("events", time.strftime("%Y-%m"), f"{key}.jsonl")


def record(ctx, e: str, **fields) -> None:
    if ctx.state.get("off") or ctx.state.get("rsi_off"):
        if e != "cmd":
            return
    row = {"v": 1, "ts": text.now(), "a": ctx.agent, "sid": paths.safe_id(ctx.sid), "t": ctx.state.get("turn", 0), "e": e}
    current = ctx.state.get("task") or {}
    task = current.get("id")
    row["runtime"] = __version__
    if fields.get("task", task) == task and task:
        fields.setdefault("task_revision", metrics.task_revision(current))
        fields.setdefault("mutation", current.get("mutation"))
    if e in ("start", "cmd", "interrupt", "end", "stop"):
        ctx.state.pop("rsi_answer", None)
    if e == "stop" and fields.get("len"):
        ctx.state["rsi_answer"] = {"turn": row["t"], "task": task, "revision": metrics.task_revision(current)}
    if e == "tool_fail":
        from honey import tool_events
        fields["call"] = metrics.call_key(tool_events.normalize(ctx.payload))
    if task and "task" not in fields:
        row["task"] = task
    row.update({k: v for k, v in fields.items() if v not in (None, "", [], {})})
    store.append_jsonl(events_file(ctx.key), row)


def skill_invoked(ctx, name: str, by: str, via: str) -> None:
    name = (name or "").strip().lstrip("/$").split(':')[-1][:80]
    if not name:
        return
    from honey.rsi import revisions
    version = revisions.skill_sha(name)
    record(ctx, "skill", name=name, by=by, via=via, skill_sha=version)
    pend = ctx.state.setdefault("pending_skills", [])
    task = (ctx.state.get("task") or {}).get("id")
    pend[:] = [p for p in pend if (p["name"], p.get("task")) != (name, task)]
    pend.append({"name": name, "t": ctx.state.get("turn", 0), "task": task, "skill_sha": version})
    del pend[:-5]


def attribution(ctx, prompt: str, sig: list, *, task=...) -> dict:
    """A task match is required; explicit skill references may resolve a multi-skill task."""
    kind = _signals().feedback_kind(prompt, sig)
    if task is ...:
        task = (ctx.state.get("task") or {}).get("id")
    turn = ctx.state.get("turn", 0)
    eligible = [p for p in ctx.state.get("pending_skills", [])
                if 1 <= turn - p["t"] <= WINDOW and p.get("task") == task]
    named = [p["name"].split(':')[-1] for p in eligible if _signals().mentions_skill(prompt, p["name"])]
    references = _signals().referenced_skills(prompt)
    choices = set(named if named or references else ([p["name"].split(':')[-1] for p in eligible] if task else []))
    if references - set(named):
        choices = set()
    selected = (next(iter(choices)) if len(choices) == 1 and kind in ("behavior", "accept")
                and not text.injection_hit(prompt) else None)
    version = next((p.get("skill_sha") for p in eligible if p["name"].split(":")[-1] == selected), None)
    return {"feedback_kind": kind, "attributed_skill": selected, "skill_sha": version,
            "attribution": "explicit" if selected and named else "single-task" if selected else "uncertain"}


def attribute(ctx, sig: list, prompt: str = "", feedback=None, *, task=...) -> None:
    """Record uncertainty rather than distributing credit or blame across recent skills."""
    feedback = feedback or attribution(ctx, prompt, sig, task=task)
    turn = ctx.state.get("turn", 0)
    if task is ...:
        task = (ctx.state.get("task") or {}).get("id")
    kind = feedback["feedback_kind"]
    keep = []
    seen = set()
    for p in ctx.state.get("pending_skills", []):
        p = dict(p, name=p['name'].split(':')[-1])
        identity = (p['name'], p.get('task'))
        if identity in seen:
            continue
        seen.add(identity)
        age = turn - p["t"]
        if age < 1:
            keep.append(p)
            continue
        outcome = None
        if age > WINDOW or p.get("task") != task:
            outcome = "neutral"
        elif p["name"] == feedback["attributed_skill"]:
            outcome = "neg" if kind == "behavior" else "pos"
        elif kind not in ("none", "continue") and not feedback["attributed_skill"]:
            outcome = "uncertain"
        elif age == WINDOW:
            outcome = "neutral"
        if outcome:
            record(ctx, "skill_outcome", name=p["name"], outcome=outcome, age=age,
                   skill_sha=p.get("skill_sha"),
                   feedback_kind=kind, attribution=feedback["attribution"],
                   attributed_skill=feedback["attributed_skill"], task=p.get("task"))
        else:
            keep.append(p)
    ctx.state["pending_skills"] = keep


def user_prompt(ctx, prompt: str, sig: list, *, previous_task=...) -> None:
    if ctx.state.get("off") or ctx.state.get("rsi_off"):
        return
    origin = _signals().origin(prompt)
    if origin == "system":
        return
    q = text.redact(text.strip_attachments(prompt), 300) if origin == "user" else None
    prev = ctx.state.get("tail") if sig and set(sig) & (_signals().NEGATIVE | {"error_paste"}) else None
    # Feedback refers to the answer just received. Tools serve the incoming request.
    request_task = (ctx.state.get("task") or {}).get("id")
    if previous_task is ...:
        previous_task = request_task
    feedback = attribution(ctx, prompt, sig, task=previous_task)
    requested = ("auto" if ctx.state.get("delusional_auto_turn") else "once" if ctx.state.get("delusional_once")
                 else "on" if ctx.state.get("delusional") else "off")
    delu = ctx.state.get("delusional_turn", requested != "off")
    answer = ctx.state.pop("rsi_answer", {})
    if answer.get("turn") != ctx.state.get("turn", 0) - 1 or answer.get("task") != previous_task:
        answer = {}
    record(ctx, "prompt", task=previous_task, request_task=request_task,
           request_revision=metrics.task_revision(ctx.state.get("task") or {}),
           reply_to=answer.get("turn"), reply_revision=answer.get("revision"),
           origin=origin, len=len(prompt or ""), sig=sig, q=q, prev=prev,
           kw=text.keywords(q or ""), xc=True if origin == "user" and text.injection_hit(prompt) else None,
           delusional=delu, requested_mode=requested, **feedback)
    attribute(ctx, sig, prompt, feedback, task=previous_task)


def mode_delivery(ctx, delivered: str) -> None:
    """The dispatcher emitted this guidance. This cannot establish model uptake."""
    if delivered == "off" and ctx.state.get("delusional_suppressed") == "veto":
        delivered = "veto"
    record(ctx, "mode_delivery", delivered=delivered)


def user_skill_mentions(ctx, prompt: str) -> None:
    """Record explicit invocations after the dispatcher advances the current task."""
    if ctx.state.get("off") or ctx.state.get("rsi_off") or _signals().origin(prompt) == "system":
        return
    for m in re.finditer(r"(?:^|\s)\$([a-z][\w-]{1,40})\b", prompt or ""):
        if ctx.agent == "codex":
            skill_invoked(ctx, m.group(1), "user", "mention")


def tool_used(ctx, payload: dict, event=None) -> None:
    if ctx.state.get("off") or ctx.state.get("rsi_off"):
        return
    from honey import tool_events
    event = tool_events.normalize(payload) if event is None else event
    tool, cmd = event["tool"], event["command"]
    delta = metrics.record(ctx.state, event)
    if not delta:
        return
    call = metrics.call_key(event)
    origin = ctx.state["metrics"].get("seen", {}).get(call, {})
    origin_task = origin.get("task", event.get("task_id", (ctx.state.get("task") or {}).get("id")))
    fields = {"tool": tool[:60], "metrics": delta, "coverage": event["supported"],
              "task": origin_task, "call": call}
    if origin:
        fields.update(t=origin["turn"], task_revision=origin["revision"])
    current = ctx.state.get("task") or {}
    loaded = (event["supported"] and event["completed"] and not event["failed"]
              and origin_task == current.get("id")
              and (not origin or (origin["turn"] == ctx.state.get("turn", 0)
                                  and origin["revision"] == metrics.task_revision(current))))
    if QUARANTINE_TOOLS.match(tool):
        ctx.state["quarantined"] = True
        fields["xc"] = True
    if loaded and event["kind"] == "skill" and event.get("skill"):
        skill_invoked(ctx, event["skill"], "model", "Skill")
    if isinstance(cmd, str) and cmd:
        fields["cmd"] = text.redact(cmd, 160)
        fields["command_kind"] = event["kind"]
        if loaded and event.get('exit_code') == 0 and ctx.agent == 'codex':
            # Printed paths or failed reads do not load skill instructions.
            try:
                args = shlex.split(cmd) if not any(c in cmd for c in (';', '|', '&', '>', '<', '$', '`', '\n')) else []
            except ValueError:
                args = []
            if args and os.path.basename(args[0]) in ('cat', 'head', 'tail'):
                for arg in args[1:]:
                    match = SKILL_READ.search(arg)
                    if match:
                        skill_invoked(ctx, match.group(1), 'model', 'skill_md')
        if ctx.state.get("pending_skills") and _signals().REVERT_CMD.search(cmd):
            record(ctx, "signal", sig=["revert"])
            attribute(ctx, ["revert"])
    fp = event.get("path")
    if fp:
        fields["ext"] = os.path.splitext(fp)[1][:10]
        match = SKILL_READ.search(fp)
        if loaded and event["kind"] == "read" and match:
            skill_invoked(ctx, match.group(1), "model", "skill_md")
    record(ctx, "tool", **fields)


def spawn(args: list) -> None:
    """Fire-and-forget child in its own session so it outlives the hook (SessionEnd has a ~1.5 s budget)."""
    import subprocess
    env = dict(os.environ, RSI_CHILD="1", HONEY_OFF="1")
    log = open(store.ensure_dir(paths.path("logs")) + "/jobs.log", "ab")
    subprocess.Popen([sys.executable, os.path.join(paths.REPO, "bin", "honey"), *args], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=log, close_fds=True, start_new_session=True, env=env, cwd=paths.home(),
                     # Windows: detach so the job survives the hook and opens no console window
                     creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                    | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0)
