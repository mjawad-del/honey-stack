"""Advisory end-of-turn check. Never blocks a stop: it only names a verification or receipt gap for RSI diagnostics."""
from __future__ import annotations

import json
import math
import re
import sys

from honey import metrics, modes, tasks
from honey.hashing import sha256

RECEIPT = re.compile(r"(?im)\bchecks run\b|^\W*skipped:|^\W*risk:|^\W*verdict:")
VERDICT = re.compile(r"(?im)^\W*verdict:\W*(not verified|verified|inconclusive)\b")
STATUS_LINE = re.compile(r"(?im)^\W*(?:verdict|checks run|skipped|risk|shipped|asks?)\W*:.*$")
NOT_DONE = re.compile(r"\bnot\s+(?:yet\s+)?done\b", re.I)
ASKS_DONE = re.compile(r"(?im)^\W*asks?\W*:.*\bdone\b")
DONE = re.compile(r'\b(done|fixed|completed?|implemented|removed|uninstalled|disabled|enabled|configured|all (?:tests|checks) pass(?:ed)?)\b', re.I)
UNRESOLVED = re.compile(r"\b(not (?:yet )?(?:done|fixed|complete)|(?:remains?|still) unverified|unable to|could not|couldn't|verification (?:failed|pending))\b", re.I)
PERF_CLAIM = re.compile(
    r"\b(?:\d+(?:\.\d+)?\s*[x×]\s+(?:faster|speedup|improvement|reduction)|"
    r"\d+(?:\.\d+)?%\s+(?:faster|slower|less|fewer|reduction|smaller)|"
    r"(?:much|significantly|dramatically|order[- ]of[- ]magnitude)\s+(?:faster|smaller|cleaner)|"
    r"(?:sped\s+up|speedup|reduced\s+(?:latency|runtime|time|loc|lines|overhead|allocations)|"
    r"cut\s+(?:runtime|latency|lines|loc|code)\s+by))\b",
    re.I,
)
_UNITS = {
    "latency": ("ns", "us", "µs", "ms", "s"),
    "throughput": ("ops/s", "req/s", "rows/s"),
    "memory": ("bytes", "kb", "mb", "gb", "kib", "mib", "gib"),
    "lines": ("lines", "loc"),
    "allocations": ("allocations", "count"),
}
_UNITS["runtime"] = _UNITS["time"] = _UNITS["duration"] = _UNITS["latency"]
_NUMBER = r"\d+(?:\.\d+)?"
_DELTA = re.compile(
    rf"\b(?P<metric>\w+):?\s+(?:from\s+)?(?P<before>{_NUMBER})\s*(?P<unit>[a-zµ/]+)"
    rf"\s*(?:->|→|to)\s*(?P<after>{_NUMBER})\s*(?P=unit)\b", re.I)
_FACTOR = re.compile(
    rf"\b(?P<number>{_NUMBER})\s*(?P<type>[x×%])(?!\w)"
    r"(?:\s+(?P<claim>faster|speedup|improvement|reduction|less|fewer|smaller|slower)\b)?", re.I)


def _performance_claim(body):
    body = re.sub(rf"\b(faster|speedup)\s+(?:by\s+)?({_NUMBER}\s*[x×%])", r"\2 \1", body, flags=re.I)
    body = re.sub(r"\btenfold\b", "10x improvement", body, flags=re.I)
    if PERF_CLAIM.search(body) or any(d["metric"].lower() in _UNITS for d in _DELTA.finditer(body)):
        return body
    return ""


def measurement(command, output):
    """Parse one benchmark result. Retain a digest, never stdout, arguments or environment details."""
    if not modes.is_baseline_command(command):
        return None
    if isinstance(output, dict):
        if output.get("interrupted") or output.get("backgroundTaskId"):
            return None
        output = output.get("stdout", output.get("output"))
    if not isinstance(output, str) or len(output) > 8192:
        return None
    try:
        row = json.loads(output)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    metric, unit, value = row.get("metric"), row.get("unit"), row.get("value")
    if not isinstance(metric, str) or not isinstance(unit, str) or unit.lower() not in _UNITS.get(metric.lower(), ()):
        return None
    if type(value) not in (int, float) or not 0 < value <= sys.float_info.max:
        return None
    size = row.get("input_size", row.get("input_sizes"))
    sizes = list(size.values()) if isinstance(size, dict) else [size]
    if not sizes or not all(type(n) is int and n > 0 for n in sizes):
        return None
    workload, env = row.get("workload"), row.get("environment")
    if not isinstance(workload, str) or not workload.strip():
        return None
    if not (isinstance(env, str) and env.strip() or isinstance(env, dict) and env
            and all(isinstance(v, str) and v.strip() for v in env.values())):
        return None
    identity = json.dumps([command, workload, size, env, metric, unit], sort_keys=True)
    return dict(fingerprint=sha256(identity.encode()).hexdigest(), metric=metric.lower(), unit=unit.lower(), value=value)


def _scope(state):
    task = state.get("task") or {}
    return [state.get("turn"), task.get("id"), metrics.task_revision(task), task.get("cwd")]


def _baseline(state):
    sample = state.get("delusional_baseline")
    if isinstance(sample, dict) and sample.get("scope") == _scope(state):
        return sample
    return None


def record_measurement(state, command, sample, *, success):
    """A new attempt withdraws earlier credit even if it fails or never completes."""
    if not state.get("delusional_turn") or not modes.is_baseline_command(command):
        return
    task = state.get("task") or {}
    valid = success is True and sample and task.get("id")
    fingerprint = sha256(command.encode()).hexdigest()
    before = _baseline(state)
    if before and before["command"] != fingerprint and (state.get("edited") or not valid):
        return
    if not state.get("edited"):
        state.pop("delusional_baseline", None)
        if valid:
            state["delusional_baseline"] = dict(sample, command=fingerprint, scope=_scope(state), mutation=task["mutation"])
        return
    if before:
        before.pop("after", None)
        if valid and sample["fingerprint"] == before["fingerprint"] and task["mutation"] > before["mutation"]:
            before["after"] = dict(value=sample["value"], mutation=task["mutation"])


def _matches_delta(body, before, task):
    after = before.get("after")
    if not after or after["mutation"] != task.get("mutation"):
        return False
    deltas = list(_DELTA.finditer(body))
    if len(deltas) != 1:
        return False
    delta = deltas[0]
    a, b = before["value"], after["value"]
    if (delta["metric"].lower() != before["metric"] or delta["unit"].lower() != before["unit"]
            or float(delta["before"]) != a or float(delta["after"]) != b):
        return False
    higher = before["metric"] == "throughput"
    ratio = b / a if higher else a / b
    if ratio <= 1 or not math.isfinite(ratio):
        return False
    for factor in _FACTOR.finditer(body):
        if not factor["claim"] and factor["type"] == "%":
            continue
        claim = (factor["claim"] or "improvement").lower()
        speed = claim in ("faster", "speedup")
        if higher and claim in ("reduction", "less", "fewer", "smaller"):
            return False
        if claim == "slower" or speed and before["metric"] in ("memory", "lines", "allocations"):
            return False
        expected = ratio
        if factor["type"] == "%":
            expected = 100 * (ratio - 1 if higher or speed else 1 - b / a)
        # Allow rounding at the precision actually reported, e.g. 412/11 reported as 37x.
        precision = len(factor["number"].partition(".")[2])
        if abs(float(factor["number"]) - expected) > 0.5 * 10 ** -precision:
            return False
    return True


def check(payload: dict, state: dict):
    """(kind, reason) for a gap in this turn's completion report, or None. Reports at most once per turn."""
    if state.get("off") or state.get("nagged"):
        return None
    msg = (payload.get("last_assistant_message") or "").strip()
    if not state.get("edited") and (state.get("task") or {}).get("operation") not in ("uninstall", "startup"):
        return None  # Q&A and step-by-step answers are never judged
    missing = tasks.missing(state)
    if msg and DONE.search(msg) and not UNRESOLVED.search(msg) and missing:
        state['nagged'] = True
        return "evidence", "completion claimed without fresh observed evidence for: " + ", ".join(missing)
    if not state.get("edited") or not msg or msg.rstrip("*_ `").endswith("?"):
        return None
    if RECEIPT.search(msg):
        verdict = VERDICT.search(msg)
        body = STATUS_LINE.sub("", msg)  # the block's own words ("Risk: removed …") are not claims
        claimed = ASKS_DONE.search(NOT_DONE.sub("", msg)) or (DONE.search(body) and not UNRESOLVED.search(body))
        if verdict and verdict.group(1).lower() != "verified" and claimed:
            state["nagged"] = True
            return "verdict", f"claimed done while the status block says Verdict: {verdict.group(1).upper()}"
        performance = _performance_claim(body) if state.get("delusional_turn") else ""
        if performance and not UNRESOLVED.search(body):
            before = _baseline(state)
            if not before:
                state["nagged"] = True
                return "delusional_baseline", "Delusional turn claimed a measurable improvement without an observed pre-edit baseline"
            if not _matches_delta(performance, before, state["task"]):
                state["nagged"] = True
                return "delusional_delta", "Delusional turn claimed a measurable improvement without matching before -> after measurements for the same benchmark"
        return None
    state["nagged"] = True
    return "receipt", "edit turn ended without the status block (`Verdict: …`, `Checks run: … Skipped: … Risk: …`)"
