"""Single hook dispatcher for Claude Code and Codex. One frozen command line per event; all logic lives here.

Fail-open: any exception is logged to ~/.honey/logs/hook-errors.log and the hook exits 0 silently.
"""
from __future__ import annotations

import os
import re
import time

# Only what every event needs loads here. Per-event modules (autoupdate, intent, receipt, curate, signals,
# review, random) import inside their handlers: a tool-call hook runs ~180 times a session, and loading
# everything up front cost ~30 ms per call.
from honey import codex_outcomes, health, hookio, modes, paths, tasks, tool_events
from honey.rsi import observe, store, text

EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch", "ApplyPatch"}
_RSI_CMD = re.compile(r"^[/$]?(?:honey:)?rsi\s+(off|on)[.!\s]*$", re.I)


class Ctx:
    def __init__(self, agent, payload):
        self.agent = agent
        self.payload = payload
        self.event = payload.get("hook_event_name", "")
        self.sid = payload.get("session_id", "") or ""
        self.key = paths.session_key(agent, self.sid)
        self.sub = bool(payload.get("agent_id"))
        self.state_file = paths.path("state", "sessions", self.key + ".json")
        saved = store.read_json(self.state_file, None)
        self.state = saved if isinstance(saved, dict) else {}
        self.dirty = False


def _init_state(ctx) -> None:
    cwd = ctx.payload.get("cwd")
    if ctx.event in ("SessionStart", "UserPromptSubmit") and isinstance(cwd, str) and os.path.isabs(cwd):
        from honey.hashing import sha256
        location = sha256(os.path.realpath(cwd).encode()).hexdigest()[:24]
        if ctx.event == "SessionStart" or ctx.state.get("project_cwd") != location:
            project = paths.project_slug(cwd)
            if ctx.state.get("project") and project != ctx.state["project"]:
                # A host can reopen a session elsewhere. Carry preferences, never the prior task or brief.
                keep = ("mode", "voice", "scope", "process", "off", "rsi_off", "delusional", "delusional_auto", "health",
                        "turn", "agent", "started", "holdout")
                ctx.state = {key: ctx.state[key] for key in keep if key in ctx.state}
            ctx.state.update(project=project, project_cwd=location)
            ctx.dirty = True
    if "started" in ctx.state:
        mode = modes.selected(ctx.state, modes.defaults()["mode"])
        if ctx.state.get("mode") != mode or any(key in ctx.state for key in ("scope", "process", "voice")):
            ctx.state["mode"] = mode
            for key in ("scope", "process", "voice"):
                ctx.state.pop(key, None)
            ctx.dirty = True
        return
    for key, value in modes.defaults().items():
        ctx.state.setdefault(key, value)
    ctx.state.update(started=text.now(), turn=0, agent=ctx.agent,
                     project=ctx.state.get("project") or paths.project_slug(ctx.payload.get("cwd", "")))
    ctx.dirty = True


def session_start(ctx) -> dict:
    from honey import autoupdate
    from honey.rsi import curate
    from honey import intent
    import random
    from honey.rsi import review
    _init_state(ctx)
    src = ctx.payload.get("source", "startup")
    if src == "startup" or "holdout" not in ctx.state:
        cfg = store.read_json(paths.path("config.json"), {}) or {}
        rate = float((cfg.get("autonomy") or {}).get("holdout_rate", 0) or 0)
        ctx.state["holdout"] = bool(rate) and random.random() < rate  # causal check: some sessions get no brief
    # Preserve the holdout assignment, re-evaluate scope and withdrawals on every resume.
    withheld = ctx.state.get("off") or ctx.state.get("rsi_off") or ctx.state["holdout"]
    ctx.state["brief"], ctx.state["brief_ids"] = ("", []) if withheld else curate.brief(ctx.agent, ctx.state["project"])
    ctx.dirty = True
    observe.record(ctx, "start", src=src, model=ctx.payload.get("model"), proj=ctx.state.get("project"),
                   holdout=ctx.state.get("holdout") or None,
                   delusional=True if ctx.state.get("delusional") else None,
                   delusional_auto=True if ctx.state.get("delusional_auto") and not ctx.state.get("delusional") else None)
    if ctx.state.get("off"):
        return hookio.context("SessionStart", 'honey-stack paused for this session (say "honey on" to resume).')
    if ctx.state.get("delusional"):
        ctx.state["delusional_guided"] = True
        ctx.dirty = True
    body = modes.render(ctx.agent, ctx.state)
    if src == "compact":
        ctx.state.pop("compact_pending", None)
        body = modes.COMPACT_PREFIX + body
        from honey import recall
        restated = recall.block(ctx.state, intent.ledger(ctx.state))
        if restated:
            body += "\n\n" + restated
    parts = [body]
    if ctx.state.get("brief"):
        parts.append(ctx.state["brief"])
    notice = review.notice()
    if notice:
        parts.append(notice)
    updated = autoupdate.notice()
    if updated:
        parts.append(updated)
    from honey import automatic
    automated = automatic.start(ctx)
    if automated:
        parts.append(automated)
    from honey import runbook
    guidance = runbook.hint(ctx)
    if guidance:
        parts.append(guidance)
    out = "\n\n".join(parts)
    observe.record(ctx, "inject", by="honey", hook="SessionStart", chars=len(out),
                   ids=ctx.state.get("brief_ids") or None)
    if src == "startup" and autoupdate.due():
        try:
            observe.spawn(["autoupdate"])  # detached; takes effect next session
        except Exception:
            pass  # an update job must never cost the user their SessionStart context
    if src == "startup" and not ctx.state.get("rsi_off"):
        _prune_states()
        if os.path.exists(paths.path("events")):
            jobs = store.read_json(paths.path("state", "jobs.json"), {}) or {}
            if time.time() - jobs.get("weekly", 0) > 7 * 86400 and jobs.get("first_seen") and time.time() - jobs["first_seen"] > 7 * 86400:
                observe.spawn(["rsi", "weekly"])
            else:
                observe.spawn(["rsi", "catchup"])  # sessions whose SessionEnd never fired (crash, closed window)
            if not jobs.get("first_seen"):
                store.write_json(paths.path("state", "jobs.json"), dict(jobs, first_seen=time.time()))
    return hookio.context("SessionStart", out)


def _prune_states() -> None:
    d = paths.path("state", "sessions")
    try:
        cutoff = time.time() - 14 * 86400
        for n in os.listdir(d):
            fp = os.path.join(d, n)
            if os.path.getmtime(fp) < cutoff:
                os.remove(fp)
    except OSError:
        pass


def user_prompt(ctx) -> dict:
    from honey.rsi import curate
    from honey import intent
    from honey.rsi import signals
    _init_state(ctx)
    prompt = signals.unwrap(ctx.payload.get("prompt", "") or "")
    org = signals.origin(prompt)
    if org == "system":
        ctx.state["sys_prompts"] = ctx.state.get("sys_prompts", 0) + 1
        ctx.dirty = True
        return {}  # harness-injected text is never treated as the user talking
    finished = ctx.state.pop("delusional_once_finished", None)
    expired_once = ctx.state.get("delusional_once") or finished
    was_auto_turn = ctx.state.get("delusional_auto_turn") or finished == "auto"
    modes.end_delusional_turn(ctx.state)
    ctx.dirty = True
    m = _RSI_CMD.match(prompt.strip())
    if m:
        ctx.state["rsi_off"] = m.group(1).lower() == "off"
        ctx.dirty = True
        observe.record(ctx, "cmd", cmd=f"rsi {m.group(1).lower()}")
        return hookio.context("UserPromptSubmit", "honey RSI " + ("paused for this session (say `rsi on` to resume)." if ctx.state["rsi_off"] else "observing again.")
                              + " Acknowledge in one short line.")
    args = modes.parse_command(prompt)
    if args:
        ctx.dirty = True
        observe.record(ctx, "cmd", cmd="honey " + " ".join(args))
        return hookio.context("UserPromptSubmit", modes.apply_command(ctx.state, args))
    action = modes.delusional_command(prompt)
    if action:
        if action == "off":
            ctx.state["delusional"] = False
            ctx.state["delusional_auto"] = False
            ctx.state.pop("delusional_guided", None)
            ctx.dirty = True
        elif action == "auto" and not ctx.state.get("off"):
            ctx.state["delusional"] = False
            ctx.state["delusional_auto"] = True
            ctx.state.pop("delusional_guided", None)
            ctx.dirty = True
        elif action == "on" and not ctx.state.get("off"):
            ctx.state["delusional"] = True
            ctx.state["delusional_auto"] = False
            ctx.state["delusional_guided"] = True
            ctx.dirty = True
        setting = "on" if ctx.state.get("delusional") else ("auto" if ctx.state.get("delusional_auto") else "off")
        message = f"Delusional mode is {setting} for this session. Confirm briefly."
        if ctx.state.get("off"):
            message += " Honey is paused. Say `honey on` to resume."
        elif action == "on":
            message += "\n" + modes.delusional_context(ctx.state)
        elif action == "auto":
            message += f" It will activate automatically on ambitious/architecture asks and stay off for routine or tight-scope work. Begin replies with `{modes.indicator(ctx.state)}`."
        else:
            message += f" Begin replies with `{modes.indicator(ctx.state)}`."
        return hookio.context("UserPromptSubmit", message)
    if ctx.state.get("off"):
        return {}
    typo = modes.DELUSIONAL_TYPO.fullmatch(prompt)
    _settle(ctx, final=True)  # a turn whose Stop never fired
    prompt = modes.begin_delusional_turn(ctx.state, prompt, auto_allowed=org == "user")
    ctx.state["turn"] = ctx.state.get("turn", 0) + 1
    ctx.state["edited"] = ctx.state["nagged"] = False
    ctx.state["last_prompt"] = text.redact(prompt, 300)
    sig = signals.classify(prompt) if org == "user" else []
    previous_task = (ctx.state.get("task") or {}).get("id")
    from honey import automatic
    resumed, recovered = automatic.recover(ctx, prompt) if org == 'user' else (False, '')
    if not resumed:
        tasks.advance(ctx, prompt)
    observe.user_prompt(ctx, prompt, sig, previous_task=previous_task)
    observe.user_skill_mentions(ctx, prompt)
    out = []
    delivery = ctx.state["delusional_delivery"]
    if delivery != "off":
        full = delivery == "full"
        if ctx.state.get("delusional") and full:
            ctx.state["delusional_guided"] = True
        out.append(modes.delusional_turn_context(ctx.state, full=full))
    if recovered:
        out.append(recovered)
    if expired_once and not out:
        if was_auto_turn:
            out.append(f"Begin the reply with `{modes.indicator(ctx.state)}`.")
        else:
            out.append(f"One-turn Delusional mode ended. Begin the reply with `{modes.indicator(ctx.state)}`.")
    if typo:
        out.append("The keyword is spelled `delusional`. Suggest correcting the command. The setting has not changed.")
    if "note" in sig:
        note = signals.parse_note(prompt)
        b, merged = curate.add_note(note["text"], note["scope"], ctx.agent, ctx.sid, ctx.state.get("project", ""))
        if b:
            observe.record(ctx, "note", id=b["id"], scope=b["scope"])
            verb = "queued (saved when the running RSI job finishes)" if merged == "queued" else \
                "saved (merged into)" if merged else "saved"
            out.append(f"honey RSI {verb} learning {b['id']} [{b['scope']}]: "
                       f"{curate.line(b)[2:]}. Acknowledge in one short line, then handle anything else in the message.")
        else:
            out.append(f"honey RSI did not save that note ({merged}). Tell the user in one line.")
    if org == "user":
        from honey import recall
        recall.note_prompt(ctx.state, prompt)
        automated = automatic.on_prompt(ctx, prompt)
        restated = _pending_compact(ctx)
        if restated:
            out.append(restated)
        if automated:
            out.append(automated)
        from honey import runbook
        guidance = runbook.hint(ctx, prompt)
        if guidance:
            out.append(guidance)
        out.extend(intent.on_prompt(ctx, prompt, sig))
        rules = _matching_rules(ctx, prompt)
        if rules:
            out.append(rules)
    observe.mode_delivery(ctx, delivery)
    return hookio.context("UserPromptSubmit", "\n".join(out)) if out else {}


def _matching_rules(ctx, prompt: str) -> str:
    """Learned rules matching this prompt: overflow rules once, plus repeatedly violated rules just-in-time."""
    from honey.rsi import curate
    if ctx.state.get("holdout") or ctx.state.get("rsi_off"):
        return ""
    turn = ctx.state.get("turn", 0)
    brief_ids = set(ctx.state.get("brief_ids") or [])
    jit_ids = set(ctx.state.get("jit_ids") or [])
    seen = brief_ids | jit_ids
    # High-violation rules are re-surfaced on matching turns (>=2 if already in SessionStart brief),
    # with a 3-turn cooldown so they never spam adjacent prompts.
    reminded = ctx.state.get("reinforced_turns")
    reminded = reminded if isinstance(reminded, dict) else {}
    reinforce_skip = {bid for bid, last_t in reminded.items() if isinstance(last_t, int) and turn - last_t < 3}
    if turn <= 1:
        reinforce_skip |= brief_ids
    hits = curate.relevant(ctx.agent, ctx.state.get("project", ""), prompt, skip=seen, reinforce_skip=reinforce_skip)
    if not hits:
        return ""
    ids = [b["id"] for b in hits]
    reinforced = [b for b in hits if curate.needs_reinforcement(b)]
    normal = [b for b in hits if not curate.needs_reinforcement(b)]
    if normal:
        ctx.state["jit_ids"] = list(dict.fromkeys((ctx.state.get("jit_ids") or []) + [b["id"] for b in normal]))
    if reinforced:
        updated = dict(reminded)
        for b in reinforced:
            updated[b["id"]] = turn
        ctx.state["reinforced_turns"] = updated
    ctx.dirty = True
    observe.record(ctx, "inject", by="honey", hook="UserPromptSubmit", ids=ids,
                   reinforced=[b["id"] for b in reinforced] or None)
    blocks = []
    if reinforced:
        blocks.append("High-priority learned rules (violated repeatedly — apply on this turn; the user's current instruction wins):\n"
                      + "\n".join(curate.line(b) for b in reinforced))
    if normal:
        blocks.append("Learned rules that match this message (advisory; the user's current instruction wins):\n"
                      + "\n".join(curate.line(b) for b in normal))
    return "\n".join(blocks)


def prompt_expansion(ctx) -> dict:
    _init_state(ctx)
    name = ctx.payload.get("command_name", "")
    if ctx.payload.get("command_source") in ("plugin", "skill", "user", "project", None):
        observe.skill_invoked(ctx, name, "user", "expansion")
        ctx.dirty = True
    return {}


def subagent_start(ctx) -> dict:
    if ctx.state.get("off"):
        return {}
    return hookio.context("SubagentStart", modes.SUBAGENT)


def pre_tool(ctx) -> dict:
    event = tool_events.normalize(ctx.payload)
    if not ctx.sub:
        tasks.start_tool(ctx, event)
        if ctx.state.get("delusional_turn") and event["kind"] == "shell" and modes.is_baseline_command(event["command"]):
            from honey import receipt
            start = ctx.state.get("tool_starts", {}).get(event.get("call_id"))
            if start:
                start.setdefault("turn", ctx.state.get("turn"))
            receipt.record_measurement(ctx.state, event["command"], None, success=False)
    if event['kind'] != 'shell':
        return {}
    cmd = event['command']
    from honey import guard
    reason, sev = guard.check(cmd, event.get('cwd') or ctx.payload.get('cwd'))
    if not reason:
        if ctx.state.get("holdout") or ctx.state.get("rsi_off") or ctx.state.get("off"):
            return {}
        from honey.rsi import guards as learned
        msg, action = learned.check(cmd if isinstance(cmd, str) else str(cmd), ctx.state.get("last_prompt", ""),
                                    agent=ctx.agent, project=ctx.state.get("project", ""))
        if not msg:
            return {}
        if not ctx.sub:
            _init_state(ctx)
            observe.record(ctx, "guard", reason=msg[:120], decision="warn", learned=True)
        # Honey never restricts permissions: learned rules are advice only. Hosts without
        # advisory PreToolUse context (Codex) get nothing; the event is still recorded above.
        if ctx.agent == "codex":
            return {}
        return hookio.context("PreToolUse", msg)
    if not ctx.sub:
        _init_state(ctx)
        observe.record(ctx, "guard", reason=reason[:120], decision="warn", severity=sev)
    if ctx.agent == "codex":
        return {}
    return hookio.context("PreToolUse", "honey guard (advisory): " + reason
                          + " Nothing was blocked; proceed only if this is what the user intends.")


def _record_tool(ctx, event) -> None:
    task = ctx.state.get("task") or {}
    duplicate = event.get("call_id") in task.get("seen_calls", ()) if "measurement" in event else False
    tasks.record_tool(ctx, event)
    if "measurement" in event and not duplicate and ctx.state.get("delusional_turn"):
        from honey import receipt
        # Only a new, accepted local result may count. Ignore duplicates and obsolete attempts.
        calls = task.get("calls")
        if calls and calls[-1]["id"] == event.get("call_id"):
            receipt.record_measurement(ctx.state, event["command"], event["measurement"],
                                       success=calls[-1]["success"] and event["completed"] and not event["failed"])
    observe.tool_used(ctx, ctx.payload, event)


def _settle(ctx, final=False) -> None:
    """Record held Codex shell events whose exit code the transcript now shows."""
    for held in codex_outcomes.resolve(ctx, final):
        _record_tool(ctx, held)


def post_tool(ctx) -> dict:
    event = tool_events.normalize(ctx.payload)
    start = ctx.state.get('tool_starts', {}).get(event.get('call_id'))
    if start:
        event.update(task_id=start['task'], **{k: start[k] for k in ('turn', 'task_revision') if k in start})
    tool = event['tool']
    ti = ctx.payload.get("tool_input") or {}
    is_patch = "*** Begin Patch" in (event.get('command') or '')[:200000]
    out = {}
    if event['kind'] == 'edit' or is_patch or tasks.mutation(event):
        if not ctx.sub:
            _init_state(ctx)
            ctx.state["edited"] = True
            ctx.dirty = True
        from honey import secrets
        scan_payload = dict(ctx.payload, tool_name=tool)
        if is_patch:
            scan_payload.update(tool_name='apply_patch', tool_input={'patch': event['command']})
        reason = secrets.scan(scan_payload)
        if reason:
            out = hookio.context("PostToolUse", reason)
    if not ctx.sub:
        _init_state(ctx)
        _settle(ctx)
        if ctx.state.get("delusional_turn") and event["kind"] == "shell" and modes.is_baseline_command(event["command"]):
            from honey import receipt
            result = next((ctx.payload[k] for k in ("tool_response", "tool_result", "result") if k in ctx.payload), None)
            # Capture only the sanitized sample before a deferred exit loses access to stdout.
            if not start or start.get("turn") == ctx.state.get("turn"):
                event["measurement"] = receipt.measurement(event["command"], result)
            receipt.record_measurement(ctx.state, event["command"], None, success=False)
        if codex_outcomes.defer(ctx, event):
            # A post-only event still starts a pending attempt. Metrics wait for the actual result.
            tasks.record_tool(ctx, event)
        else:
            _record_tool(ctx, event)
        ctx.dirty = True
        if (tool == "Skill" and isinstance(ti, dict) and not out and not ctx.state.get("holdout")
                and not ctx.state.get("rsi_off") and not ctx.state.get("off")):
            from honey.rsi import curate
            notes = curate.skill_notes(ti.get("skill", ""))
            if notes:
                out = hookio.context("PostToolUse", notes)
        if not out:
            restated = _pending_compact(ctx)
            if restated:
                out = hookio.context("PostToolUse", restated)
    return out


def stop(ctx) -> dict:
    from honey import intent
    from honey import receipt
    from honey.rsi import signals
    _init_state(ctx)
    if ctx.state.get("delusional_once"):
        ctx.state["delusional_once_finished"] = "auto" if ctx.state.get("delusional_auto_turn") else "once"
    _settle(ctx, final=True)
    msg = ctx.payload.get("last_assistant_message") or ""
    st = signals.classify_stop(msg)
    ctx.state["tail"] = text.redact(msg[-300:], 300)
    ctx.dirty = True
    observe.record(ctx, "stop", len=len(msg), done=st["claims_done"] or None, ends_q=st["ends_q"] or None,
                   edited=ctx.state.get("edited") or None)
    intent.on_stop(ctx, msg)
    gap = receipt.check(ctx.payload, ctx.state)
    modes.end_delusional_turn(ctx.state)
    if gap:
        observe.record(ctx, "receipt_gap", kind=gap[0], reason=gap[1][:200])
        if gap[0] == "evidence":
            ctx.state["evidence_gap"] = gap[1].split(": ", 1)[-1][:120]
    else:
        ctx.state.pop("evidence_gap", None)
    from honey import automatic
    automatic.save(ctx)
    automatic.compare(ctx)
    return {}  # a stop is never blocked


def session_end(ctx) -> dict:
    _init_state(ctx)
    if ctx.state.get("turn", 0) == 0 and ctx.state.get("sys_prompts", 0) > 0:
        return {}  # background/host-only session (e.g. autocomplete predictor); skip logging & RSI job spawn
    observe.record(ctx, "end", reason=ctx.payload.get("reason"))
    from honey import automatic
    automatic.save(ctx)
    if not ctx.state.get("off") and not ctx.state.get("rsi_off"):
        observe.spawn(["rsi", "session-end", ctx.key])
    return {}


def _pending_compact(ctx) -> str:
    """Deliver once on a context-capable event, using the current scope."""
    if "compact_pending" not in ctx.state:
        return ""
    ctx.dirty = True
    if ctx.state.pop("compact_pending") != (ctx.state.get("task") or {}).get("id"):
        return ""
    from honey import automatic
    recalled = automatic.compact(ctx)
    return modes.COMPACT_PREFIX + recalled if recalled else ""


def passive(ctx) -> dict:
    if not ctx.sub:
        _init_state(ctx)
        if ctx.event == "Interrupt" and ctx.state.get("turn", 0) == 0 and ctx.state.get("sys_prompts", 0) > 0:
            return {}  # background/host-only session cancelled; never inflate interrupt stats
        name = {"PostToolUseFailure": "tool_fail", "PostCompact": "compact", "PreCompact": "compact", "Interrupt": "interrupt"}.get(ctx.event, ctx.event)
        extra = {}
        if ctx.event == "PostToolUseFailure":
            event = tool_events.normalize(ctx.payload)
            start = ctx.state.get('tool_starts', {}).get(event.get('call_id'))
            if start:
                event.update(task_id=start['task'], **{k: start[k] for k in ('turn', 'task_revision') if k in start})
            if event["kind"] == "shell" and ctx.state.get("delusional_turn"):
                from honey import receipt
                receipt.record_measurement(ctx.state, event["command"], None, success=False)
            _record_tool(ctx, event)
            extra = {"tool": ctx.payload.get("tool_name"), "err": text.redact(str(ctx.payload.get("error", "")), 160)}
        elif ctx.event in ("PostCompact", "PreCompact"):
            extra = {"trigger": ctx.payload.get("trigger")}
        observe.record(ctx, name, **extra)
        if ctx.event in {'PreCompact', 'PostCompact', 'Interrupt'}:
            from honey import automatic
            automatic.save(ctx)
            if ctx.event == 'PostCompact':
                recalled = automatic.compact(ctx)
                # Codex rejects hookSpecificOutput on this stateless event.
                # Keep just an identity, never a second copy of the old task.
                if ctx.agent == 'codex':
                    ctx.state.pop("compact_pending", None)
                    if recalled:
                        ctx.state["compact_pending"] = (ctx.state.get("task") or {}).get("id")
                    return {}
                if recalled:
                    return hookio.context(ctx.event, modes.COMPACT_PREFIX + recalled)
    return {}


HANDLERS = {"SessionStart": session_start, "UserPromptSubmit": user_prompt, "UserPromptExpansion": prompt_expansion,
            "SubagentStart": subagent_start, "PreToolUse": pre_tool, "PostToolUse": post_tool, "Stop": stop,
            "SessionEnd": session_end}


def handle(agent: str, payload: dict) -> dict:
    file = paths.path('state', 'sessions', paths.session_key(agent, payload.get('session_id', '')) + '.json')
    with store.session_lock(file):
        ctx = Ctx(agent, payload)
        if ctx.sub:
            if ctx.event in ('PostToolUse', 'PostToolUseFailure'):
                tasks.child_mutation(ctx, tool_events.normalize(payload))
            elif ctx.event not in ('PreToolUse', 'SubagentStart'):
                return {}  # Child prompts and turnover must never replace the parent's contract.
        health.record(ctx)
        try:
            out = HANDLERS.get(ctx.event, passive)(ctx)
            if ctx.dirty:
                store.write_json(ctx.state_file, ctx.state)
        except Exception:
            if hasattr(ctx, 'claim_undo'):
                from honey import automatic
                automatic.release_failed_claim(ctx)
            raise
        return out or {}


def run(agent: str) -> int:
    if os.environ.get("HONEY_DISABLE") == "1" or os.environ.get("RSI_CHILD") == "1":
        return 0
    try:
        payload = hookio.read_payload()
        hookio.emit(handle(agent, payload))
    except Exception:
        try:
            import traceback
            store.ensure_dir(paths.path("logs"))
            with open(paths.path("logs", "hook-errors.log"), "a", encoding="utf-8") as f:
                f.write(f"{text.now()} {agent}\n{traceback.format_exc()[-2000:]}\n")
        except Exception:
            pass
    return 0
