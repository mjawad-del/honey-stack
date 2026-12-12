"""Out-of-band reflection: digest → headless LLM (no tools) → validated JSON → deterministic curate.

Runs detached after SessionEnd and as catch-up at the next SessionStart. Budgets are checked before every paid call.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile
import time

from honey import paths
from honey.rsi import curate, digest, store, text

HERE = os.path.dirname(os.path.abspath(__file__))
BUDGETS = {"reflection_usd": 0.15, "weekly_usd": 1.50, "monthly_usd": 5.00, "max_reflections_per_day": 8,
           "max_failed_reflections_per_day": 8, "codex_runs_per_week": 20}
MAX_PER_RUN = 3
MAX_FAILURES = 3  # consecutive failed reflections before a session waits for new events
IDLE_HOURS = 6
COOLDOWN_HOURS = 6  # an engine with an account failure (auth, billing, usage limit) goes behind the others
_ACCOUNT_ERRORS = ("authenticate", "oauth", "not logged in", "login", "usage_limit", "usage limit", "weekly limit",
                   "rate limit", "rate_limit", "credit balance", "billing", "subscription", "payment", "quota", "429")


def budgets() -> dict:
    cfg = store.read_json(paths.path("config.json"), {}) or {}
    return dict(BUDGETS, **(cfg.get("budgets") or {}))


def dollar_caps_enabled() -> bool:
    """Only an explicit opt-out removes dollar limits; cadence remains bounded."""
    return budgets().get("enabled") is not False


def _spent(costs, days) -> float:
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    return sum(c.get("usd") or 0 for c in costs if c.get("ts", "") >= cutoff)


def budget_block(engine: str, *, amount=None):
    """Reason string if a paid call now would exceed a cap, else None."""
    b, costs = budgets(), store.read_jsonl(paths.path("costs.jsonl"))
    reserve = b["reflection_usd"] if amount is None else amount
    today = time.strftime("%Y-%m-%d", time.gmtime())
    today_reflects = [c for c in costs if c.get("ts", "").startswith(today) and c.get("job") == "reflect"]
    # Failed calls (e.g. an account error) must not use up the day's successful reflections.
    if sum(1 for c in today_reflects if c.get("ok") is not False) >= b["max_reflections_per_day"]:
        return "daily reflection cap"
    if dollar_caps_enabled() and _spent(costs, 7) + reserve > b["weekly_usd"]:
        return "weekly budget"
    if dollar_caps_enabled() and _spent(costs, 30) + reserve > b["monthly_usd"]:
        return "monthly budget"
    return _provider_block(engine, costs, b)


def _provider_block(engine, costs, b):
    # Jobs reserve different dollar amounts. Share only account-specific limits.
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if sum(1 for c in costs if c.get("job") == "reflect" and c.get("ts", "").startswith(today)
           and c.get("ok") is False and c.get("engine") in (None, engine)) >= b["max_failed_reflections_per_day"]:
        return "daily reflection failure cap"
    if engine == "codex" and _codex_capped(costs, b):
        return "weekly codex run cap"
    return None


def _codex_capped(costs=None, b=None) -> bool:
    costs = store.read_jsonl(paths.path("costs.jsonl")) if costs is None else costs
    b = budgets() if b is None else b
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 86400))
    return sum(1 for c in costs if c.get("engine") == "codex" and c.get("ok") is not False
               and c.get("ts", "") >= since) >= b["codex_runs_per_week"]


def engines() -> list:
    """Installed model CLIs in preference order: [(name, path), ...]."""
    found = []
    for name in ("claude", "codex"):
        for c in (os.path.expanduser(f"~/.local/bin/{name}"), f"/opt/homebrew/bin/{name}", shutil.which(name)):
            if c and os.path.exists(c):
                found.append((name, c))
                break
    return found


def _account_error(error) -> bool:
    msg = str(error).lower()
    return any(k in msg for k in _ACCOUNT_ERRORS)


def healthy_engines() -> list:
    """engines() with any engine that had an account failure in the last COOLDOWN_HOURS moved to the back."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - COOLDOWN_HOURS * 3600))
    cooling = {c.get("engine") for c in store.read_jsonl(paths.path("costs.jsonl"))
               if c.get("err") == "account" and c.get("ts", "") >= cutoff}
    found = engines()
    return [e for e in found if e[0] not in cooling] + [e for e in found if e[0] in cooling]


def engine() -> tuple:
    found = healthy_engines()
    if not found:
        return None, None
    costs, b = store.read_jsonl(paths.path("costs.jsonl")), budgets()
    # If all are blocked, leave the caller an actual engine for the cap reason.
    return next((e for e in found if not _provider_block(e[0], costs, b)), found[0])


def _child_env() -> dict:
    return dict(os.environ, RSI_CHILD="1", HONEY_OFF="1", HONEY_DISABLE="1")


def call_llm(system: str, user: str, schema: dict, max_usd: float, model: str = "haiku", only: str = None):
    """(structured_output dict, usd, engine). Tries each healthy engine in order (or just `only`).

    Every RSI job shares this failover: an engine whose account fails (expired sign-in, billing,
    usage limit) is recorded so it moves behind the others for COOLDOWN_HOURS. Raises the last error.
    """
    if os.environ.get("HONEY_FAKE_LLM"):  # tests: canned reflector output, no paid call
        with open(os.environ["HONEY_FAKE_LLM"], encoding="utf-8") as f:
            return json.load(f), 0.0, "fake"
    found = [e for e in healthy_engines() if only in (None, e[0])]
    if not found:
        raise RuntimeError(f"no {only or 'claude or codex'} CLI found")
    last = None
    costs, b = store.read_jsonl(paths.path("costs.jsonl")), budgets()
    for name, exe in found:
        blocked = _provider_block(name, costs, b)
        if blocked:
            last = last or RuntimeError(blocked)
            continue
        if only:
            return _call_engine(name, exe, system, user, schema, max_usd, model)
        try:
            return _call_engine(name, exe, system, user, schema, max_usd, model)
        except Exception as e:
            last = e
            if _account_error(e):
                store.append_jsonl(paths.path("costs.jsonl"), {"ts": text.now(), "job": "engine", "engine": name,
                                                               "usd": None, "ok": False, "err": "account"})
    raise last


def _call_engine(name, exe, system, user, schema, max_usd, model):
    if name == "claude":
        cmd = [exe, "-p", "--model", model, "--tools", "", "--settings", '{"disableAllHooks":true}',
               "--no-session-persistence", "--strict-mcp-config", "--system-prompt", system,
               "--output-format", "json", "--json-schema", json.dumps(schema)]
        if dollar_caps_enabled():
            cmd += ["--max-budget-usd", str(max_usd)]
        r = subprocess.run(cmd, input=user, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, env=_child_env(), cwd=paths.home())
        out = json.loads(r.stdout or "{}")
        if r.returncode != 0 or out.get("is_error"):
            raise RuntimeError(f"claude -p failed: {(r.stderr or r.stdout)[-300:]}")
        so = out.get("structured_output")
        if so is None:
            so = json.loads(out.get("result") or "{}")
        return so, out.get("total_cost_usd"), "claude"
    with tempfile.TemporaryDirectory() as d:
        sf, of = os.path.join(d, "schema.json"), os.path.join(d, "out.json")
        with open(sf, "w", encoding="utf-8") as f:
            json.dump(schema, f)
        cmd = [exe, "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--disable", "hooks",
               "-s", "read-only", "-C", d, "--output-schema", sf, "-o", of, "-"]
        r = subprocess.run(cmd, input=system + "\n\n---\n\n" + user, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240, env=_child_env())
        if r.returncode != 0 or not os.path.exists(of):
            raise RuntimeError(f"codex exec failed: {(r.stderr or r.stdout)[-300:]}")
        with open(of, encoding="utf-8") as f:
            return json.loads(f.read()), None, "codex"


def _processing_log():
    try:
        with open(paths.path("processed.log"), encoding="utf-8") as lines:
            for line in lines:
                yield line.rstrip("\n").split("\t")
    except FileNotFoundError:
        return


def _processed() -> dict:
    done = {}
    for parts in _processing_log():
        if len(parts) >= 4 and parts[3].isdigit():
            done[parts[1]] = int(parts[3])
    return done


def _failures() -> dict:
    """Consecutive failed reflections per session; deferrals neither count nor reset."""
    out = {}
    for parts in _processing_log():
        if len(parts) >= 3 and not parts[2].startswith("deferred:"):
            out[parts[1]] = out.get(parts[1], 0) + 1 if parts[2].startswith(("failed:", "error:")) else 0
    return out


def _mark(key, status, upto, n_cand=0, usd=None) -> None:
    store.ensure_dir(paths.home())
    with open(paths.path("processed.log"), "a", encoding="utf-8") as f:
        f.write(f"{text.now()}\t{key}\t{status}\t{upto}\t{n_cand}\t{usd if usd is not None else ''}\n")


def _signature(files):
    """Monthly fragments. A growing session must be checked even if its old fragment ended."""
    out = []
    for file in sorted(files):
        try:
            st = os.stat(file)
        except FileNotFoundError:
            continue
        out.append([os.path.basename(os.path.dirname(file)), st.st_ino, st.st_size, st.st_mtime_ns])
    return out


def _disabled(key):
    state = store.read_json(paths.path("state", "sessions", key + ".json"), {}) or {}
    return state.get("off") or state.get("rsi_off")


def due_sessions() -> list:
    return [(key, rows) for key, rows, _ in _due_batches()]


def _due_batches() -> list:
    """Index changed sessions and affected skills without copying prompts or commands."""
    index = paths.path("state", "reflection-index.json")
    cached = store.read_json(index, {})
    if not isinstance(cached, dict):
        cached = {}
    done, failures = _processed(), _failures()
    groups, updated, due = {}, {}, []
    for fp in glob.glob(paths.path("events", "*", "*.jsonl")):
        groups.setdefault(os.path.basename(fp)[:-6], []).append(fp)
    for key, files in groups.items():
        signature = _signature(files)
        if not signature:
            continue
        last = max(s[-1] for s in signature)
        idle = time.time() - last / 1e9 > IDLE_HOURS * 3600
        saved = cached.get(key)
        if (isinstance(saved, dict) and saved.get("files") == signature and type(saved.get("count")) is int
                and type(saved.get("ended")) is bool and isinstance(saved.get("negative_skills"), list)):
            updated[key] = saved
            if saved["count"] <= done.get(key, 0) or not (idle or saved["ended"]):
                continue
        if _disabled(key):
            continue
        rows = digest.load_events(key)
        if signature != _signature(digest.session_files(key)):
            continue  # racing append, leave uncached
        ended = any(r.get("e") == "end" for r in rows)
        negatives = {r["name"].split(":")[-1] for r in rows if r.get("e") == "skill_outcome"
                     and r.get("outcome") in ("neg", "misfire") and isinstance(r.get("name"), str)}
        updated[key] = {"files": signature, "count": len(rows), "ended": ended, "negative_skills": sorted(negatives)}
        if (ended or idle) and len(rows) > done.get(key, 0):
            due.append((failures.get(key, 0), last, key, rows, signature))
    if updated != cached:
        store.write_json(index, updated)
    return [(key, rows, signature) for _, _, key, rows, signature in sorted(due)]


class BudgetExceeded(RuntimeError):
    """All providers are capped, so this batch should be deferred without a failed attempt."""


class SessionPaused(RuntimeError):
    """The user paused learning before the next provider call."""


def reflect_call(system: str, body: str, schema: dict, max_usd: float, key: str = "", *, job="reflect", model="haiku"):
    """Try only eligible providers. Account for the actual attempt, even if the result goes stale."""
    candidates, last = healthy_engines() or [(None, None)], None
    attempt = 0
    for name, _ in candidates:
        if key and _disabled(key):
            raise SessionPaused('session paused')
        blocked = budget_block(name or "", amount=max_usd)
        if blocked:
            continue
        attempt += 1
        start = time.monotonic()
        row = {"job": job, "attempt": attempt, "engine": name, "usd": None, "sid": key, "ok": False}
        try:
            result, usd, engine_name = call_llm(system, body, schema, max_usd, model=model, only=name)
            row.update(ok=True, engine=engine_name, usd=usd, model=model)
            return result, usd, engine_name
        except Exception as e:
            last = e
            if _account_error(e):
                row["err"] = "account"
        finally:
            row.update(ts=text.now(), duration_ms=int(1000 * (time.monotonic() - start)))
            store.append_jsonl(paths.path("costs.jsonl"), row)
    raise last or BudgetExceeded(blocked)


def reflect_session(key: str, rows: list, *, signature=None) -> str:
    from honey.rsi import accounting
    before = _signature(digest.session_files(key))
    if signature is not None and before != signature:
        return "deferred"  # another session changed while a preceding provider was running
    upto = len(rows)
    prev = _processed().get(key, 0)
    profile = store.read_json(paths.path("profile.json"), {}) or {}
    committed = profile.get("reflected", {}).get(accounting.session_id(key), 0)
    if prev < committed <= upto:
        prev = committed
        _mark(key, "recovered", prev)
    if prev >= upto or _disabled(key):
        return "skipped"
    new_rows = rows[prev:]
    if not digest.worth_reflecting(new_rows):
        curate.observe_only(key, new_rows, history=rows)
        _mark(key, "skipped:no-signal", upto)
        return "skipped"
    body, ids, meta = digest.build(key, new_rows, history=rows)
    if meta.get("project_conflict"):
        _mark(key, "skipped:conflicting projects", upto)
        return "skipped"
    name, _ = engine()
    blocked = budget_block(name or "")
    if blocked:
        _mark(key, f"deferred:{blocked}", prev)
        return "deferred"
    store.write_json(paths.path("digests", key + ".json"), {"digest": body, "meta": meta})
    with open(os.path.join(HERE, "prompts", "reflector.md"), encoding="utf-8") as f:
        system = f.read()
    with open(os.path.join(HERE, "schemas", "reflection.schema.json"), encoding="utf-8") as f:
        schema = json.load(f)
    try:
        with store.unlocked():
            result, usd, _ = reflect_call(system, body, schema, budgets()["reflection_usd"], key)
    except (BudgetExceeded, SessionPaused) as exc:
        _mark(key, f"deferred:{exc}", prev)
        return "deferred"
    except Exception as e:
        reason = str(e)[:60].replace("\t", " ").replace("\n", " ")
        if _failures().get(key, 0) + 1 >= MAX_FAILURES:
            _mark(key, "retired:failed:" + reason, upto)  # wait for new events instead of retrying forever
        else:
            _mark(key, "failed:" + reason, prev)
        return "failed"
    if (_disabled(key) or before != _signature(digest.session_files(key))
            or digest.build(key, new_rows, history=rows) != (body, ids, meta)):
        _mark(key, "deferred:inputs changed", prev)
        return "deferred"
    curate.observe_only(key, new_rows, history=rows)
    stats = curate.apply_reflection(result, key, ids, meta, commit_upto=upto)
    _mark(key, "ok", upto, stats.get("candidates", 0), usd)
    return "ok"


def run_pending() -> None:
    with store.job_lock(blocking=False) as got:
        if not got:
            return
        curate.drain_pending_notes()
        for key, rows, signature in _due_batches()[:MAX_PER_RUN]:
            try:
                reflect_session(key, rows, signature=signature)
            except Exception as e:  # one bad session must not block the rest
                _mark(key, "error:" + type(e).__name__, _processed().get(key, 0))
        curate.maintain()
        from honey.rsi import autonomy, improve
        improve.run()
        autonomy.run()
        curate.write_brief_md()
        store.git_commit("rsi: reflect + curate")
