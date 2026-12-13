"""Bounded, descriptive tool metrics. Repetition is a review signal, not proof of waste."""
from __future__ import annotations

import math

from honey.hashing import sha256

MAX_SEEN = 128
MAX_FINGERPRINTS = 64
FIELDS = ("tool_calls", "completed_calls", "failed_calls", "duration_samples", "duration_ms",
          "read_calls", "check_calls", "failed_checks", "unrecognized_commands", "repeated_reads", "repeated_checks")


def _hash(value):
    return sha256(value.encode("utf-8", "replace")).hexdigest()[:24]


def task_revision(task):
    return task.get("scope_revision", task.get("revision"))


def call_key(event):
    call = event.get("call_id")
    return _hash(str(call)) if call else None


def _category(event):
    if event.get("kind") == "read":
        return "read"
    if event.get("kind") != "shell":
        return "mutation" if event.get("kind") in ("edit", "opaque") else None
    cmd = event.get("command") or ""
    if not cmd.strip():
        return None
    from honey import tasks
    kind = tasks.command_kind(cmd)
    if kind is None:
        return "unrecognized"
    if kind in ("read", "check"):
        return kind
    return "mutation"


def record(state: dict, event: dict) -> dict:
    """Record one normalized PostToolUse event; return an aggregatable counter delta."""
    data = state.setdefault("metrics", {})
    task = state.get("task") or {}
    task_id = task.get("id")
    revision = task_revision(task)
    if data.get("task_id") != task_id or data.get("task_revision") != revision or "task" not in data:
        data.update(task_id=task_id, task_revision=revision, task={}, fingerprints={})
    generation = task.get("mutation", 0)
    if data.get("mutation") != generation:
        data.update(mutation=generation, fingerprints={})
    code = event.get("exit_code")
    completed = event.get("completed") is True or type(code) is int
    failed = event.get("failed") is True or type(code) is int and code != 0
    complete_level = 2 if completed else 1
    seen = data.setdefault("seen", {})
    identity = call_key(event)
    previous = seen.get(identity, {}) if identity else {}
    prior = previous.get("level", 0)
    origin_task = previous.get("task", event.get('task_id', task_id))
    if prior >= complete_level:
        return {}
    origin_revision = previous.get("revision", event.get("task_revision", revision if task_id == origin_task else None))
    current = origin_task == task_id and origin_revision == revision
    if identity:
        seen[identity] = {"level": complete_level, "task": origin_task, "revision": origin_revision,
                          "turn": previous.get("turn", event.get("turn", state.get("turn", 0)))}
        while len(seen) > MAX_SEEN:
            del seen[next(iter(seen))]
    delta = {"tool_calls": 1} if prior == 0 else {}
    if completed:
        delta["completed_calls"] = 1
        delta["failed_calls"] = int(failed)
        duration = event.get("duration_ms")
        if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0:
            delta.update(duration_samples=1, duration_ms=duration)
    category = _category(event)
    if category == "unrecognized" and not prior:
        delta["unrecognized_commands"] = 1
    if category in ("mutation", "unrecognized"):
        data["fingerprints"] = {}
    elif category in ("read", "check") and completed:
        plural = "reads" if category == "read" else "checks"
        delta[category + "_calls"] = 1
        if category == "check" and failed:
            delta["failed_checks"] = 1
        if current:
            key = _hash(str((task_id, event.get("cwd"), event.get("tool"), event.get("path"), event.get("command"))))
            fingerprints = data.setdefault("fingerprints", {}).setdefault(category, [])
            if key in fingerprints:
                delta["repeated_" + plural] = 1
                fingerprints.remove(key)
            fingerprints.append(key)
            del fingerprints[:-MAX_FINGERPRINTS]
    buckets = [data.setdefault("session", {})]
    if current:
        buckets.append(data["task"])
    for bucket in buckets:
        for field, value in delta.items():
            bucket[field] = bucket.get(field, 0) + value
    return delta


def report(state: dict) -> dict:
    """Expose counters only; omit internal hashed identifiers and fingerprints."""
    data = state.get("metrics") or {}
    task = state.get("task") or {}
    task_id = task.get("id")
    current = task_id == data.get("task_id") and task_revision(task) == data.get("task_revision")
    result = {"task_id": task_id}
    for name in ("session", "task"):
        bucket = {} if name == "task" and not current else data.get(name) or {}
        result[name] = {field: bucket.get(field, 0) for field in FIELDS}
        result[name]["unknown_results"] = bucket.get("tool_calls", 0) - bucket.get("completed_calls", 0)
    return result
