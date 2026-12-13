"""Ledger of learned bullets: deterministic merges, promotion, decay, budgets and the session brief.

Never lets an LLM rewrite the ledger wholesale (ACE "context collapse"); every change is an itemized op.
"""
from __future__ import annotations

import calendar
import os
import re
import time

from honey import paths
from honey.hashing import sha256
from honey.rsi import signals, store, text

BRIEF_MAX = 1350  # session-start budget (tests/test_hooks.py); the rest match per prompt
JIT_MAX = 2  # learned rules added to one prompt when its words match their WHEN
# Words every WHEN clause uses ("the user asks …"); they say nothing about the situation.
CUE_NOISE = frozenset("user users asks ask asked asking says said wants want tells told request requests message "
                      "session thread agent assistant answer reply earlier this that whether about".split())
CUE_NOISE_STEMS = frozenset(text.stem(w) for w in CUE_NOISE)
_ADVISORY_RECEIPT_COMPLAINT = re.compile(
    r"(?:advisory|receipt|status block|verification).*(?:did not|didn't|does not|doesn't|allowed|not block).*(?:block|stop)"
    r"|(?:did not|didn't|does not|doesn't)\s+block\s+(?:the\s+)?stop", re.I)
MAX_ACTIVE_GLOBAL, MAX_ACTIVE_PROJECT, MAX_SKILL_LINES = 25, 10, 12
STALE_DAYS, ARCHIVE_DAYS, USER_STATED_MULT, CANDIDATE_EXPIRE_DAYS = 30, 90, 2, 45
MATCH = 0.6
BRIEF_HEAD = ('<learned-preferences source="honey-rsi" advisory="true">\n'
              "From your past sessions. Apply when WHEN matches; the user's current instruction always wins.\n")
BRIEF_TAIL = "</learned-preferences>"


def ledger_file() -> str:
    return paths.path("ledger.jsonl")


def load() -> list:
    return store.read_jsonl(ledger_file())


def save(rows: list) -> None:
    store.write_jsonl(ledger_file(), sorted(rows, key=lambda b: b.get("id", "")))


def _days(ts: str, default=0.0) -> float:
    try:
        return (time.time() - calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))) / 86400
    except (ValueError, TypeError, OverflowError):
        return default


def _age(b):
    stamps = (b.get("last_evidence") or b.get("created"), b.get("last_relevant") or "")
    if not all(isinstance(stamp, str) for stamp in stamps):
        return float("inf")
    age = _days(max(stamps), default=float("inf"))
    return age if age >= 0 else float("inf")


def _contradicts(evidence, then):
    """A leading correction marker ('No, ...') is distinct from a negated action."""
    quote = re.sub(r"^no[,!:]\s*", "", evidence.get("q", "").strip(), flags=re.I)
    return text.opposed(quote, then)


def ambiguous_project(b):
    scope = b.get("scope") or ""
    if not scope.startswith("project:"):
        return False
    project = scope.removeprefix("project:")
    return (not project or paths.legacy_project(project)
            or any(p != project for p in (b.get("projects") or [])))


def _opposing_evidence(b):
    # Pre-upgrade merges could combine opposite corrections into one observed rule.
    return b.get("source") == "observed" and any(
        e.get("quarantined") is False and e.get("q") and _contradicts(e, b["then"])
        for e in b.get("evidence", []))


def eligible(b):
    """Check at use time too: a background maintenance pass may not have run yet."""
    if b.get("status") not in ("active", "candidate") or ambiguous_project(b) or _opposing_evidence(b):
        return False
    if b.get("status") == "candidate":
        return not b.get("conflict") and _age(b) <= CANDIDATE_EXPIRE_DAYS
    days = STALE_DAYS * (USER_STATED_MULT if b.get("source") == "user-stated" else 1)
    return bool(b.get("deliveries")) or _age(b) <= days


def score(b: dict) -> float:
    last = b.get("last_evidence") or b.get("created") or text.now()
    return (3 * (b.get("source") == "user-stated") + 2 * b.get("severity", 1) + min(len(b.get("sessions", [])), 5)
            + b.get("helpful", 0) - 2 * b.get("harmful", 0) - _days(last) / 15)


def scope_for(note_scope: str, agent: str, project: str) -> str:
    if project and not paths.legacy_project(project) and note_scope in ("project", "project:" + project):
        return f"project:{project}"
    if note_scope in ("claude", "codex"):
        return f"agent:{note_scope}"
    if note_scope in ("global", "user", "agent:claude", "agent:codex") or re.fullmatch(r"skill:[\w:-]{1,60}", note_scope or ""):
        return note_scope
    return ""


def split_when_then(s: str):
    m = re.match(r"^(?:when|if|before|after|whenever)\s+(.{3,120}?),\s*(?:then\s+)?(.{3,200})$", s.strip(), re.I)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "always", s.strip()


def clean_when(when: str) -> str:
    """The WHEN clause without a repeated leading keyword ("WHEN WHEN the user…")."""
    return re.sub(r"^(?:\s*(?:when|whenever|if)\b[\s:]*)+", "", when or "", flags=re.I).strip() or (when or "").strip()


def clean_then(then: str) -> str:
    """The THEN clause without a leading THEN or a restated "WHEN … THEN" prefix."""
    out = re.sub(r"^\s*when\b.{0,160}?\bthen\b[\s:]*", "", then or "", flags=re.I)
    out = re.sub(r"^(?:\s*then\b[\s:]*)+", "", out, flags=re.I).strip()
    return out or (then or "").strip()


def new_bullet(when, then, scope, kind, source, severity, evidence, status) -> dict:
    when, then = (when if when == "always" else clean_when(when)), clean_then(then)
    ts = text.now()
    return {"id": text.short_id("b"), "when": when[:120], "then": then[:200], "why": "", "kind": kind,
            "scope": scope, "applicability": "", "keys": text.keywords(when + " " + then, 6), "severity": severity,
            "source": source, "evidence": evidence, "sessions": sorted({e["sid"] for e in evidence if e.get("sid")}),
            "projects": [], "helpful": 0, "harmful": 0, "violations": 0, "relevant": 0, "injected": 0,
            "status": status, "supersedes": [], "superseded_by": None, "prev": [], "orig": None,
            "created": ts, "updated": ts, "activated": ts if status == "active" else None, "last_evidence": ts, "last_relevant": None}


def never_hit(when: str, then: str, scope="global") -> bool:
    for n in store.read_jsonl(paths.path("never.jsonl")):
        if text.jaccard(n.get("text", ""), f"{when} {then}") < MATCH:
            continue
        origin = n.get("scope")
        if not origin and n.get("id"):
            origin = (get(n["id"]) or {}).get("scope")
        if origin in (None, "global", "user", scope):
            return True
    return False


NOTE_LOCK_WAIT = 1.5  # seconds; the prompt hook times out at 5 s, background jobs can hold the lock for minutes


def _note_record(note_text: str, note_scope: str, agent: str, sid: str, project: str):
    """Validated note fields, or None if rejected. Raises nothing."""
    clean = text.redact(note_text, 400)
    if text.injection_hit(clean):
        return None
    when, then = split_when_then(clean)
    return {"clean": clean, "when": when, "then": then, "scope": scope_for(note_scope, agent, project), "project": project,
            "ev": {"sid": f"{agent}-{sid}", "ts": text.now(), "q": clean[:300], "quarantined": False}}


def _save_note(rows: list, rec: dict, *, preview=False):
    """Merge or append one note record into ledger rows (caller holds store.lock). Returns (bullet, merged)."""
    clean, when, then, scope, ev = rec["clean"], rec["when"], rec["then"], rec["scope"], rec["ev"]
    match = None
    for b in rows:
        if (b.get("scope") != scope or b.get("status") not in ("active", "candidate", "proposed", "stale")
                or text.clause(b["when"]) != text.clause(when)):
            continue
        if text.opposed(b["then"], then):
            # An explicit note can replace advice, but must not inherit its votes or guards.
            if not preview:
                withdraw_actions(b)
            b.update(status="superseded", updated=text.now())
        elif (b["when"], b["then"]) == (when, then) and not b.get("applicability"):
            match = b
    if match:
        match.update(source="user-stated", orig=clean, status="active", updated=text.now(),
                     last_evidence=text.now(), activated=match.get("activated") or text.now())
        match["evidence"] = (match.get("evidence") or [])[-9:] + [ev]
        match["sessions"] = sorted(set(match.get("sessions", [])) | {ev["sid"]})
        return match, True
    b = new_bullet(when, then, scope, "preference", "user-stated", 2, [ev], "active")
    b["id"] = rec.get("id") or b["id"]  # keep the id already reported for a queued note
    b["orig"] = clean
    if rec.get("project"):
        b["projects"] = [rec["project"]]
    rows.append(b)
    return b, False


def drain_pending_notes() -> int:
    """Save notes queued while the lock was busy. Caller holds store.lock. Returns how many were saved."""
    queue = paths.path("pending-notes.jsonl")
    with store.session_lock(queue):  # appenders wait; delete only after the ledger is saved
        if not os.path.exists(queue):
            return 0
        records = store.read_jsonl(queue)
        if records:
            rows = load()
            for rec in records:
                _save_note(rows, rec)
            save(rows)
        os.remove(queue)
    return len(records)


def add_note(note_text: str, note_scope: str, agent: str, sid: str, project: str):
    """User-stated `remember:` note → active bullet. Returns (bullet, merged?), (bullet, "queued") or (None, reason)."""
    rec = _note_record(note_text, note_scope, agent, sid, project)
    if rec is None:
        return None, "rejected: looks like an instruction injection"
    if not rec["scope"]:
        return None, "rejected: unknown scope or missing project identity"
    with store.lock(timeout=NOTE_LOCK_WAIT) as got:
        if got:
            drain_pending_notes()
            rows = load()
            b, merged = _save_note(rows, rec)
            save(rows)
            return b, merged
    # A background job holds the lock; queue instead of losing the note when the hook times out.
    b = new_bullet(rec["when"], rec["then"], rec["scope"], "preference", "user-stated", 2, [rec["ev"]], "active")
    rec["id"] = b["id"]
    queue = paths.path("pending-notes.jsonl")
    with store.session_lock(queue):
        store.append_jsonl(queue, rec)
    return b, "queued"


def withdraw_actions(b):
    """A manual edit or withdrawal must also retire the previously delivered wording."""
    from honey.rsi import guards
    if b.get("deliveries") or (b.get("status") == "archived" and not b.get("withdrawn")
                               and "[graduated to instructions]" in (b.get("why") or "")):
        from honey.rsi import instructions
        instructions.withdraw(b)
        b["withdrawn"] = text.now()
    guards.retire(b["id"])


def forget(bid: str) -> bool:
    with store.lock():
        rows = load()
        for b in rows:
            if b["id"] == bid:
                withdraw_actions(b)
                b["status"], b["updated"] = "archived", text.now()
                save(rows)
                store.append_jsonl(paths.path("never.jsonl"), {"ts": text.now(), "id": bid,
                                                                 "scope": b["scope"], "text": f"{b['when']} {b['then']}"})
                return True
    return False


def get(bid: str):
    return next((b for b in load() if b.get("id") == bid), None)


def rule_version(b: dict) -> str:
    """Derived actions apply only to the rule wording and scope that produced them."""
    return sha256("\0".join(b.get(k, "") for k in ("id", "scope", "when", "then")).encode()).hexdigest()


def evidence_version(b: dict) -> str:
    """A new violation invalidates replay and any earlier structural check."""
    return sha256(f"{rule_version(b)}:{b.get('violations', 0)}".encode()).hexdigest()


def event_id(key, row):
    """Stable across session slices. No raw command, quote or host tool identifier in the ledger."""
    fields = ("ts", "t", "task", "e", "call", "cmd", "q", "name")
    return sha256((key + "\0" + "\0".join(str(row.get(k, "")) for k in fields)).encode()).hexdigest()[:32]


# ---- enforcers: encode repeated lessons into structure (type > lint > test > guard > prose last) ---------------

ENFORCER_LEVELS = ("type", "lint", "test", "guard", "prose")
ENFORCER_REPEAT = 2  # sessions (or violations) before a learning earns a structural suggestion
_ENFORCER_HINTS = (
    ("guard", re.compile(r"\b(shell|command|commands|bash|zsh|terminal|cli|git|sudo|rm|npm|pnpm|yarn|pip|push|force|script)\b", re.I),
     "Add a honey guard that warns before the command this rule describes."),
    ("test", re.compile(r"\b(tests?|regressions?|broken|breaks?|bug|fail(s|ed|ing)?|crash(es)?)\b", re.I),
     "Add a regression test that fails on the recorded mistake."),
    ("lint", re.compile(r"\b(format(ting)?|style|naming|names?|lint|indent(ation)?|casing|whitespace|imports?)\b", re.I),
     "Add a lint/format check whose error message names the fix."),
)


def enforcer(b: dict) -> dict:
    """The learning's enforcer, normalized. Missing or malformed data is a prose rule.

    Only an observed, version-matched regression, correction and control count as structure.
    The legacy proof string and operator notes are self-reports."""
    e = b.get("enforcer") if isinstance(b.get("enforcer"), dict) else {}
    level = e.get("level") if e.get("level") in ENFORCER_LEVELS else "prose"
    proof = str(e.get("proof") or "").strip()[:200]
    measured = False
    if level != "prose" and b.get("check"):
        from honey.rsi import checks
        measured = checks.proven(b, level)
    return {"level": level, "suggestion": str(e.get("suggestion") or "").strip()[:160], "proof": proof,
            "applied": "structure" if measured else "prose"}


def suggest_enforcer(b: dict) -> dict:
    """Deterministic level for a learning: shell/command → guard, broken behavior → test, style → lint, else prose."""
    blob = f"{b.get('when', '')} {b.get('then', '')} {b.get('why', '')}"
    for level, pattern, suggestion in _ENFORCER_HINTS:
        if pattern.search(blob):
            return {"level": level, "suggestion": suggestion}
    return {"level": "prose", "suggestion": ""}


def repeated(b: dict) -> bool:
    return len(b.get("sessions", [])) >= ENFORCER_REPEAT or b.get("violations", 0) >= ENFORCER_REPEAT


def attach_enforcer(b: dict) -> None:
    """Suggest an enforcer for a repeated learning that has none; re-apply the proof gate to any stored one."""
    stored = b.get("enforcer") if isinstance(b.get("enforcer"), dict) else None
    unproven_prose = stored is not None and enforcer(b)["level"] == "prose" and not enforcer(b)["proof"]
    if stored is None or unproven_prose:
        if not repeated(b):
            if stored is not None:
                b["enforcer"] = enforcer(b)
            return
        if stored is None or suggest_enforcer(b)["level"] != "prose":
            b["enforcer"] = suggest_enforcer(b)
    b["enforcer"] = enforcer(b)


def record_proof(bid: str, proof: str, level: str = ""):
    """Store self-reported evidence for review. Only the check runner can measure it."""
    proof = text.redact(" ".join((proof or "").split()), 200)
    if not proof:
        return None
    with store.lock():
        rows = load()
        b = next((r for r in rows if r.get("id") == bid), None)
        if b is None:
            return None
        e = enforcer(b) if isinstance(b.get("enforcer"), dict) else suggest_enforcer(b)
        if level in ENFORCER_LEVELS:
            e["level"] = level
        b["enforcer"] = dict(e, proof=proof)
        b["enforcer"] = enforcer(b)
        b["updated"] = text.now()
        save(rows)
        return b["enforcer"]


def enforcer_line(b: dict) -> str:
    """One short display line for review, or "" for a plain prose rule. Never part of the injected brief."""
    e = enforcer(b)
    if e["level"] == "prose" and not e["suggestion"]:
        return ""
    gate = "structure, proof recorded" if e["applied"] == "structure" else (
        "prose rule" if e["level"] == "prose" else "prose until proof")
    return f"enforce: {e['level']} - {e['suggestion'] or '(no check yet)'} ({gate})"


def line(b: dict) -> str:
    when, then = b["when"], clean_then(b["then"])
    return (f"- {then} [{b['id']}]" if when == "always" else f"- WHEN {clean_when(when)} → {then} [{b['id']}]")


def in_scope(scope: str, agent: str, project: str, skills=()) -> bool:
    """Scope is independent of lifecycle: e.g. a matching candidate can still receive evidence."""
    return (scope in ("global", "user") or bool(project and not paths.legacy_project(project) and scope == f"project:{project}")
            or bool(agent and scope == f"agent:{agent}") or any(scope == f"skill:{name}" for name in skills))


def _applies(b: dict, agent: str, project: str) -> bool:
    if b.get("status") != "active" or not in_scope(b.get("scope"), agent, project) or not eligible(b):
        return False
    if b.get("deliveries"):
        from honey.rsi import instructions
        return not instructions.delivered(b, agent)
    return True


def needs_reinforcement(b: dict) -> bool:
    """Active rule violated repeatedly despite being in the ledger; earns just-in-time turn reminders."""
    return (b.get("status") == "active" and b.get("violations", 0) >= 2
            and b.get("violations", 0) > b.get("helpful", 0))


def _prompt_cues(s: str) -> set:
    words = text.stem_tokens(s) - CUE_NOISE_STEMS
    if re.search(r"https?://", s or "", re.I):
        words.add("link")
    return words


def relevant(agent: str, project: str, prompt: str, skip=(), limit: int = JIT_MAX, *,
             reinforce_skip=()) -> list:
    """Active rules whose WHEN matches this prompt (overflow rules once, plus high-violation rules JIT)."""
    words = _prompt_cues(prompt)
    if len(words) < 2:
        return []
    hits = []
    for b in load():
        if b.get("when") == "always" or not _applies(b, agent, project):
            continue
        bid = b.get("id")
        is_reinforced = needs_reinforcement(b)
        if is_reinforced:
            if bid in reinforce_skip:
                continue
        elif bid in skip:
            continue
        cue = _prompt_cues(clean_when(b.get("when", "")))
        if not cue:
            continue
        shared = len(cue & words)
        ratio = shared / max(len(cue), 1)
        if shared >= 3 or (shared >= 2 and (ratio >= 0.4 or len(cue) <= 6)):
            hits.append((1 if is_reinforced else 0, shared, ratio, score(b), b))
    hits.sort(key=lambda h: (h[0], h[1], h[2], h[3]), reverse=True)
    return [b for *_, b in hits[:limit]]


def brief(agent: str, project: str) -> tuple:
    """(text, [ids]) for this agent+project, most important first, ≤ BRIEF_MAX chars. Empty when nothing learned."""
    rows = load()
    queue = paths.path("pending-notes.jsonl")
    if os.path.exists(queue):  # notes queued while a job held the lock count now, not after the next drain
        for rec in store.read_jsonl(queue):
            _save_note(rows, dict(rec), preview=True)  # in memory only until drain_pending_notes()
    active = [b for b in rows if _applies(b, agent, project)]
    # The most specific scopes first: a project rule must never lose its slot to global ones.
    scopes = ((f"project:{project}",), (f"agent:{agent}",), ("global", "user"))
    caps = (5, 5, MAX_ACTIVE_GLOBAL)
    body, ids, size = [], [], len(BRIEF_HEAD) + len(BRIEF_TAIL)
    for group, cap in zip(scopes, caps):
        picked = sorted((b for b in active if b.get("scope") in group), key=score, reverse=True)[:cap]
        for b in picked:
            ln = line(b) + "\n"
            if size + len(ln) > BRIEF_MAX:
                continue  # overflow is matched per prompt by relevant()
            body.append(ln)
            ids.append(b["id"])
            size += len(ln)
    if not body:
        return "", []
    return BRIEF_HEAD + "".join(body) + BRIEF_TAIL, ids


def skill_notes(skill: str) -> str:
    name = skill.split(":")[-1]
    notes = sorted((b for b in load() if b.get("status") == "active" and eligible(b)
                    and b.get("scope") in (f"skill:{name}", f"skill:{skill}")),
                   key=score, reverse=True)[:MAX_SKILL_LINES]
    if not notes:
        return ""
    return f"honey RSI notes for `{name}` (learned from past sessions; the user's instruction wins):\n" + "\n".join(line(b) for b in notes)


def write_brief_md() -> None:
    txt, _ = brief("claude", "")
    store.write_text(paths.path("brief.md"), (txt or "(no active learnings yet)") + "\n")


# ---- reflection merge, promotion, decay (Phase 2) --------------------------------------------------------------

def _scope(raw: str, project: str, agent: str) -> str:
    raw = raw.strip() if isinstance(raw, str) else ""
    if raw in ("project", f"project:{project}"):
        return f"project:{project}" if project else ""
    if raw in ("claude", "codex", "agent:claude", "agent:codex"):
        return "agent:" + agent if raw.split(":")[-1] == agent else ""
    if raw in ("user", "global") or re.fullmatch(r"skill:[a-z][a-z0-9-]{0,59}", raw):
        return raw
    return ""


def _evidence(ids_used, ids_map, key, quarantined):
    ev = []
    for i in ids_used or []:
        r = ids_map.get(i)
        if r:
            quote = r.get("q") or r.get("reason") or r.get("name") or ""
            # An external tool in the session does not taint the user's own
            # correction. Tool output and unknown provenance stay quarantined.
            direct_user = (r.get("e") == "prompt" and r.get("origin") == "user"
                           and not r.get("xc") and not text.injection_hit(quote))
            item = {"sid": key, "ts": r.get("ts", text.now()), "ev": i, "q": text.redact(r.get("q") or r.get("reason") or r.get("name") or "", 300),
                       "quarantined": not direct_user, "sig": r.get("sig", []),
                       "event": r.get("e"), "origin": r.get("origin")}
            item["event_id"] = event_id(key, r)
            for field in ("task", "t", "skill_sha", "feedback_kind", "attribution", "attributed_skill"):
                if field in r:
                    item[field] = r[field]
            ev.append(item)
    return ev


def skill_evidence_matches(evidence: dict, skill: str, outcome: str = "failed") -> bool:
    """Reflection cannot upgrade uncertain observations into confident skill feedback."""
    if (evidence.get("event") != "prompt" or evidence.get("origin") != "user"
            or evidence.get("quarantined") is not False or text.injection_hit(evidence.get("q", ""))):
        return False
    category = "accept" if outcome == "worked" else "behavior"
    name = (skill or "").split(":")[-1]
    if "attribution" in evidence or "feedback_kind" in evidence:
        return (evidence.get("attribution") in ("explicit", "single-task")
                and evidence.get("feedback_kind") == category
                and (evidence.get("attributed_skill") or "").split(":")[-1] == name)
    # Old logs lack task contracts. Only a direct, named assessment is sufficient.
    quote = evidence.get("q", "")
    return signals.mentions_skill(quote, name) and signals.feedback_kind(quote) == category


def revalidate_evidence(evidence: dict, events: dict | None = None) -> bool:
    """Recover legacy provenance only from the exact original user event."""
    quote = evidence.get("q", "")
    if not quote or text.injection_hit(quote):
        return False
    if evidence.get("event") or evidence.get("origin"):
        return (evidence.get("event") == "prompt" and evidence.get("origin") == "user"
                and evidence.get("quarantined") is False)
    key = evidence.get("sid", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key) or not evidence.get("ts"):
        return False
    from honey.rsi import digest
    cache = events if events is not None else {}
    if key not in cache:
        cache[key] = digest.load_events(key)
    for row in cache[key]:
        if (row.get("e") == "prompt" and row.get("origin") == "user" and not row.get("xc")
                and row.get("ts") == evidence["ts"] and not text.injection_hit(row.get("q", ""))
                and text.redact(row.get("q", ""), 300) == quote):
            evidence.update(event="prompt", origin="user", quarantined=False)
            return True
    return False


def observe_only(key: str, rows: list, *, history=None) -> None:
    """Record exposure, scorecards and weekly counts even for sessions with no reflection signal."""
    from honey.rsi import accounting
    accounting.observe(key, rows, history)


def _matching_rules(rows, scope, when, then, applicability):
    """Return an exact match and any possible contradictions, never fuzzy support."""
    target, conflicts = None, []
    condition, action, applies = map(text.clause, (when, then, applicability))
    for b in rows:
        if (b.get("scope") != scope or text.clause(b["when"]) != condition
                or not (eligible(b) or b.get("status") == "proposed" and b.get("conflict"))):
            continue
        prior = text.clause(b.get("applicability", ""))
        if prior and applies and prior != applies:
            continue
        if text.opposed(b["then"], then):
            conflicts.append(b)
        elif text.clause(b["then"]) == action and (prior == applies or not prior and not b.get("sessions")):
            # An empty rule can take its first applicability condition, never pool different ones.
            target = b
    return target, conflicts


def apply_reflection(result: dict, key: str, ids_map: dict, meta: dict, *, commit_upto=0) -> dict:
    """Validate the reflector's JSON and merge it as itemized ops. The LLM never edits the ledger directly."""
    from honey.rsi import accounting, review
    agent, project, quar = meta.get("agent", "claude"), meta.get("project", ""), meta.get("quarantined", False)
    stats = {"candidates": 0, "dropped": 0, "labels": 0}
    rows = load()
    by_id = {b["id"]: b for b in rows}
    for c in (result or {}).get("candidates", [])[:5]:
        ev = _evidence(c.get("evidence"), ids_map, key, quar)
        when = clean_when(text.redact(c.get("when", ""), 140))
        then = clean_then(text.redact(c.get("then", ""), 220))
        applicability = text.redact(c.get("applicability", ""), 180)
        scope = _scope(c.get("scope"), project, agent)
        if (not meta.get("identity_valid", True) or not in_scope(scope, agent, project, meta.get("skills", ()))
                or not ev or not (c.get("non_obvious") and c.get("durable") and c.get("material")) or not c.get("counterfactual")
                or c.get("op") not in ("new", "update", "supersede") or not 3 <= len(when) <= 120 or not 3 <= len(then) <= 200
                or text.injection_hit(when + " " + then) or never_hit(when, then, scope)):
            stats["dropped"] += 1
            continue
        ident = c.get("target_id") or ""
        explicit = by_id.get(ident)
        clean = any(not e["quarantined"] for e in ev)
        if c["op"] == "new":
            if ident:
                stats["dropped"] += 1
                continue
        elif (not explicit or explicit.get("scope") != scope or not eligible(explicit)
              or ident not in meta.get("existing_ids", by_id) or not clean
              or explicit.get("source") == "user-stated" or explicit.get("deliveries")):
            stats["dropped"] += 1
            continue

        target, conflicts = _matching_rules(rows, scope, when, then, applicability)
        wrong_update = c["op"] == "update" and explicit is not target and explicit not in conflicts
        protected = any(b and b.get("source") == "user-stated" for b in (target, *conflicts))
        if (wrong_update or protected or (target or conflicts) and not clean
                or target and target.get("status") == "proposed"
                or any(not e["quarantined"] and _contradicts(e, then) for e in ev)):
            stats["dropped"] += 1
            continue
        sev = max(1, min(3, int(c.get("severity", 1))))
        if target:
            past = target.get("evidence") or []
            seen = {e.get("event_id") for e in past}
            fresh = [e for e in ev if e["event_id"] not in seen]
            if not fresh:
                continue
            target["sessions"] = sorted(set(target.get("sessions", [])) | {key})
            target["evidence"] = (past + fresh[:2])[-10:]
            target["severity"] = max(target.get("severity", 1), sev)
            target["last_evidence"] = target["updated"] = text.now()
            target["applicability"] = applicability
            if project and project not in target.get("projects", []):
                target["projects"] = target.get("projects", []) + [project]
        else:
            b = new_bullet(when, then, scope, c.get("kind", "pattern"), "observed", sev, ev, "candidate")
            b["applicability"] = applicability
            b["why"] = text.redact(c.get("counterfactual", ""), 180)
            b["projects"] = [project] if project else []
            if explicit and not conflicts and c["op"] == "supersede":
                explicit.update(status="superseded", superseded_by=b["id"])
                b["supersedes"] = [explicit["id"]]
            rows.append(b)
            by_id[b["id"]] = b
            target = b
        if conflicts:
            for rule in [target, *conflicts]:
                rule.update(status="proposed", conflict=True, updated=text.now())
        proposed = c.get("enforcer") if isinstance(c.get("enforcer"), dict) else {}
        if proposed.get("level") in ENFORCER_LEVELS and repeated(target) and not isinstance(target.get("enforcer"), dict):
            suggestion = text.redact(str(proposed.get("suggestion") or ""), 160)
            if not text.injection_hit(suggestion):  # the reflector proposes; it can never supply proof
                target["enforcer"] = enforcer({"enforcer": {"level": proposed["level"], "suggestion": suggestion}})
        attach_enforcer(target)
        stats["candidates"] += 1
    order = {sid: int(sid[1:]) if re.fullmatch(r"s[0-9]+", sid) else i for i, sid in enumerate(ids_map, 1)}
    exposure = meta.get("exposure", {})
    for lab in (result or {}).get("bullet_labels", [])[:25]:
        b = by_id.get(lab.get("id", ""))
        evidence = [e for e in _evidence(lab.get("evidence"), ids_map, key, quar)
                    if lab.get("id") in exposure.get(e["ev"], {})]
        if (not b or not meta.get("identity_valid", True) or b.get("status") != "active" or not eligible(b)
                or not in_scope(b.get("scope"), agent, project, meta.get("skills", ()))
                or meta.get("rule_versions", {}).get(b["id"]) != rule_version(b)
                or not any(not e["quarantined"] for e in evidence)):
            continue
        field = {"helpful": "helpful", "violated": "violations", "harmful": "harmful"}.get(lab.get("label"))
        if field:
            source = next(e for e in evidence if not e["quarantined"])
            ident = event_id(key, ids_map[source["ev"]])
            seen = b.setdefault("label_events", [])
            if ident in seen:
                continue
            seen.append(ident)
            del seen[:-64]
            if field == "violations":
                entries = b.setdefault("violation_evidence", [])
                commands = [ids_map[e["ev"]] for e in evidence if e["event"] == "tool"
                            and exposure[e["ev"]][b["id"]] == exposure[source["ev"]][b["id"]]
                            and order[e["ev"]] < order[source["ev"]] and e.get("task") == source.get("task")]
                linked = [{"id": event_id(key, row), "kind": row.get("command_kind", "shell")}
                          for row in commands if row.get("cmd") and not row.get("xc")
                          and row.get("command_kind", "shell") == "shell"]
                entries.append(dict(sid=key, source=ident, version=rule_version(b), commands=linked))
                del entries[:-40]
            b[field] = b.get(field, 0) + 1
            b["relevant"] = b.get("relevant", 0) + 1
            b["last_relevant"] = text.now()
            stats["labels"] += 1
    save(rows)
    feedback = (result or {}).get("skill_feedback", [])[:8]
    feedback_file = paths.path("skill-feedback.jsonl")
    seen = {(r.get("skill"), r.get("event_id")) for r in store.read_jsonl(feedback_file)} if feedback else set()
    for f in feedback:
        ev = [ev for ev in _evidence(f.get("evidence"), ids_map, key, quar)
              if skill_evidence_matches(ev, f.get("skill", ""), f.get("outcome"))]
        if ev and f.get("outcome") in ("worked", "failed", "misfired", "missed"):
            skill = text.redact(f.get("skill", "").split(":")[-1], 60)
            ident = accounting.outcome_id(key, ev[0])
            if (skill, ident) in seen:
                continue
            seen.add((skill, ident))
            accounting.score(key, ev[0], skill, {"misfired": "misfire"}.get(f["outcome"], f["outcome"]))
            store.append_jsonl(feedback_file, {
                "ts": text.now(), "sid": key, "skill": skill, "event_id": ident, "skill_sha": ev[0].get("skill_sha", ""),
                "outcome": f["outcome"], "issue": text.redact(f.get("issue", ""), 180), "evidence": ev})
    for m in (result or {}).get("toolkit_misfires", [])[:4]:
        ev = _evidence(m.get("evidence"), ids_map, key, quar)
        issue = text.redact(m.get("issue", ""), 180)
        comp = text.redact(m.get("component", ""), 60)
        if ev and issue and not text.injection_hit(issue) and not _ADVISORY_RECEIPT_COMPLAINT.search(f"{comp} {issue}"):
            proposal = review.add(1, "toolkit_fix", f"{comp}: {issue}"[:100], issue,
                                  "Investigate the component; propose a minimal fix in /rsi review.", ev,
                                  "misfire:" + m.get("component", "") + issue[:60])
            if isinstance(proposal, dict) and external_tool(f"{m.get('component', '')} {issue}") and not proposal.get("external"):
                proposal["external"] = True  # stays in /rsi review; never filed against honey-stack
                store.write_json(paths.path("proposals", proposal["id"] + ".json"), proposal)
    prof = store.read_json(paths.path("profile.json"), {}) or {}
    for p in (result or {}).get("progress", [])[:6]:
        ev = _evidence(p.get("evidence"), ids_map, key, quar)
        if ev and p.get("direction", "new") in ("growing", "repeating", "new"):
            d = prof.setdefault("domains", {}).setdefault(text.redact(p.get("domain", "misc"), 40).lower(), {"growing": 0, "repeating": 0, "new": 0, "sessions": []})
            if ev[0]["event_id"] in d.setdefault("events", []):
                continue
            d["events"] = (d["events"] + [ev[0]["event_id"]])[-80:]
            d[p.get("direction", "new")] = d.get(p.get("direction", "new"), 0) + 1
            d["sessions"] = (d.get("sessions", []) + [key])[-20:]
            d["last"] = text.now()
    if commit_upto:
        # Recover a completed batch even if the subsequent processed.log append fails.
        prof.setdefault("reflected", {})[accounting.session_id(key)] = commit_upto
    store.write_json(paths.path("profile.json"), prof, sort=True)
    return stats


# Another product's tool failed (a host's browser preview, an MCP server, Playwright): not a honey-stack defect.
EXTERNAL_TOOL = re.compile(r"\bmcp__|\bpreview[_ ](?:evaluate|snapshot|dialog|wait_for|act|open|navigate)|\bplaywright\b"
                           r"|\bt3[ -]?code\b|\bMCP (?:server|tool)\b|\bwaitFor\b", re.I)


def external_tool(s: str) -> bool:
    return bool(EXTERNAL_TOOL.search(s or ""))


def min_sessions() -> int:
    """Default 2; tightened to 3 when reviews show observed learnings are mostly rejected (precision < .3 over ≥10)."""
    cfg = store.read_json(paths.path("config.json"), {}) or {}
    base = int((cfg.get("autonomy") or {}).get("min_sessions", 2))
    gold = [g for g in store.read_jsonl(paths.path("golden.jsonl")) if g.get("source") == "observed"]
    if len(gold) >= 10 and sum(g.get("decision") in ("apply", "edit") for g in gold) / len(gold) < 0.3:
        return max(base, 3)
    return base


def maintain() -> dict:
    """Promotion, demotion, decay and budgets. Deterministic; run after every reflection batch."""
    rows, now = load(), text.now()
    need = min_sessions()
    moved = {"activated": 0, "stale": 0, "archived": 0, "demoted": 0}
    events = {}
    for b in rows:
        st = b.get("status")
        if b.get("when") and b["when"] != "always" and clean_when(b["when"]) != b["when"]:
            b["when"] = clean_when(b["when"])
        if b.get("then") and clean_then(b["then"]) != b["then"]:
            b["then"] = clean_then(b["then"])
        if st in ("active", "candidate") and (ambiguous_project(b) or _opposing_evidence(b)):
            b.update(status="proposed", conflict=True, updated=now)
            moved["demoted"] += 1
            continue
        if st in ("active", "candidate", "proposed", "stale"):
            attach_enforcer(b)
        age = _age(b)
        user = b.get("source") == "user-stated"
        if st == "candidate":
            if age > CANDIDATE_EXPIRE_DAYS or never_hit(b.get("when", ""), b.get("then", ""), b.get("scope")):
                b.update(status="archived", updated=now)
                moved["archived"] += 1
                continue
            # Count only distinct sessions with attributable user evidence. A high
            # severity or a stale sessions list cannot replace independent agreement.
            support = {e["sid"] for e in b.get("evidence", []) if e.get("sid")
                       and revalidate_evidence(e, events) and not _contradicts(e, b["then"])}
            if (eligible(b) and (user or len(support) >= need)
                    and b.get("helpful", 0) >= b.get("harmful", 0)):
                b.update(status="active", activated=now, updated=now)
                moved["activated"] += 1
        elif st == "active":
            if b.get("deliveries"):
                continue  # a permanent instruction still needs its brief on uncovered hosts
            if b.get("harmful", 0) > b.get("helpful", 0) + 1:
                b.update(status="proposed", updated=now)
                moved["demoted"] += 1
            elif age > STALE_DAYS * (USER_STATED_MULT if user else 1):
                b.update(status="stale", updated=now)
                moved["stale"] += 1
        elif st == "stale" and age > ARCHIVE_DAYS:
            b.update(status="archived", updated=now)
            moved["archived"] += 1
    for group, cap in ((("global", "user"), MAX_ACTIVE_GLOBAL),):
        act = sorted((b for b in rows if b.get("status") == "active" and b.get("scope") in group), key=score, reverse=True)
        for b in act[cap:]:
            b.update(status="stale", updated=now)
            moved["stale"] += 1
    projects = {b["scope"] for b in rows if b.get("scope", "").startswith("project:")}
    for pscope in projects:
        act = sorted((b for b in rows if b.get("status") == "active" and b.get("scope") == pscope), key=score, reverse=True)
        for b in act[MAX_ACTIVE_PROJECT:]:
            b.update(status="stale", updated=now)
            moved["stale"] += 1
    save(rows)
    return moved
