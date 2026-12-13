"""/rsi coach: evidence-only progress map, skill table and suggestions. No LLM; every claim carries n."""
from __future__ import annotations

from collections import Counter, defaultdict
import glob
import json
import os
import re
import time

from honey import __version__, paths
from honey.hashing import sha256
from honey.rsi import curate, review, signals, store, text

DELEGATED_REQUEST = re.compile(
    r"^\s*(?:amcp\s+command\s+delegated\b|"
    r"(?:act(?:\s+as)?|you\s+are)\b[^\n.]{0,100}\b(?:sub-agent|subagent|worker\s+agent)\b)", re.I)

MIN_N = 5
PATCH_MIN_INV, PATCH_NEG_RATE, PATCH_MIN_NEG, DESC_FIX_MIN = 4, 0.4, 2, 2


def _weeks(n_back: int) -> list:
    return [time.strftime("%G-W%V", time.gmtime(time.time() - 7 * 86400 * i)) for i in range(n_back)]


def _sum(weekly: dict, weeks: list) -> dict:
    tot = {}
    for k, w in weekly.items():
        if k.split(":")[0] in weeks:
            for f, v in w.items():
                if type(v) in (int, float):
                    tot[f] = tot.get(f, 0) + v
    return tot


def _rate(tot, f, per="user_turns", scale=10):
    d = tot.get(per, 0)
    return round(scale * tot.get(f, 0) / d, 2) if d else None


def skill_status(c: dict) -> str:
    inv = c.get("inv_user", 0) + c.get("inv_model", 0)
    pos, neg = c.get("pos", 0) + c.get("worked", 0), c.get("neg", 0) + c.get("failed", 0)
    if c.get("misfire", 0) + c.get("missed", 0) >= DESC_FIX_MIN:
        return "desc-fix"
    if inv >= PATCH_MIN_INV and neg >= PATCH_MIN_NEG and neg / max(1, pos + neg) >= PATCH_NEG_RATE:
        return "patch-candidate"
    return "watch" if neg else "ok"


# Status and timing questions ("how much time?", "why is CI so slow?") recur but are not a task a skill could do.
META_WORDS = frozenset("time much long taking take takes took progress status done fucking fuck bro still yet "
                       "going gonna need needed tell know wise percent ".split())
_SKILL_DESC_STOP = frozenset(
    "use when asked not for or and the to in of a an on with before after about that this from into "
    "one two new existing something anything work task question explanatory other only also by it "
    "you your are is be do set up make get run check fix change".split())


def _skill_index(root=None, *, digest=None) -> dict:
    """{skill_name: trigger_stems} read from skills/*/SKILL.md frontmatter."""
    root = os.path.join(root or paths.source_repo(), "skills")
    index = {}
    for fp in sorted(glob.glob(os.path.join(root, "*", "SKILL.md"))):
        name = os.path.basename(os.path.dirname(fp))
        if name == "honey":
            continue
        try:
            with open(fp, "rb") as f:
                raw = f.read() if digest is not None else f.read(1200)
        except OSError:
            continue
        if digest is not None:
            digest.update(name.encode() + b"\0" + sha256(raw).digest())
        head = raw[:1200].decode("utf-8", "replace")
        m = re.search(r'^description:\s*([^\n]+)', head, re.M)
        desc = m.group(1) if m else ""
        stems = (text.stem_tokens(name.replace("-", " ") + " " + desc) - _SKILL_DESC_STOP)
        if stems:
            index[name] = stems
    return index


def match_existing_skill(quotes: list, skill_index: dict | None = None):
    """If repeated asks map to an existing skill's trigger domain, return that skill name, else None."""
    index = _skill_index() if skill_index is None else skill_index
    if not index or not quotes:
        return None
    prompt_stems = set()
    for q in quotes:
        prompt_stems |= (text.stem_tokens(q) - _SKILL_DESC_STOP - META_WORDS)
    if not prompt_stems:
        return None
    best_skill, best_score = None, (0, 0, 0.0)
    for name, triggers in index.items():
        shared = prompt_stems & triggers
        if not shared:
            continue
        exact_name = 1 if text.stem(name) in prompt_stems else 0
        ratio = len(shared) / max(len(prompt_stems), 1)
        if (len(shared) >= 2 and ratio >= 0.3) or (exact_name and len(shared) >= 2):
            rank = (exact_name, len(shared), ratio)
            if rank > best_score:
                best_skill, best_score = name, rank
    return best_skill


_POLITE = re.compile(r"^(?:(?:please|pls|now|also|just|can you|could you|would you|will you)\b[\s,]+)+", re.I)
_IDENTIFY = re.compile(r"^(?:what|how|why|which|where|when|who|is|are|can|could|did|does|do|was|were|"
                       r"should|would|will|have|has|am|tell|explain|show me how|check (?:whether|if))\b", re.I)
_NEGATED = re.compile(r"\b(?:do not|don['’]?t|never|must not|should not|without|not to|avoid|no need to)\b", re.I)
_SHIP = re.compile(
    r"(?:^|[,;.]\s*|\b(?:and|then)\s+)(?:please\s+)?"
    r"(?:(?:open|create|make|raise|submit|prepare|merge|file)\s+(?:(?:a|an|the|new|draft|my|this)\s+)*(?:pr|pull request)\b"
    r"|(?:commit|push|ship)\b(?!\s+(?:message|history|hash|log|status|notification|command)))", re.I)


def _action(prompt):
    """Filter quoted, negated, non-user and informational topics before matching skills."""
    from honey import intent, recall
    if (signals.origin(prompt) != "user" or text.injection_hit(prompt) or DELEGATED_REQUEST.search(prompt)
            or set(signals.classify(prompt)) & {"continue", "accept", "directive", "note"}):
        return ""
    body = recall.action_text(text.strip_attachments(prompt)).strip()
    action = _POLITE.sub("", body)
    if (not action or intent.question_only(body) or intent.status_check(body)
            or _IDENTIFY.match(action) or _NEGATED.search(action)
            or action.lower().startswith(("attached file:", "attached image:"))):
        return ""
    return action


def _route(action, index):
    if not action:
        return None
    if "ship" in index and _SHIP.search(action):
        return "ship"
    direct = re.match(r"^(review|debug|verify|deploy|plan|test-design|triage|research|qa)\b", action, re.I)
    if direct and direct[1].lower() in index:
        return direct[1].lower()
    match = match_existing_skill([action], index)
    # Shared terms such as PR and commit are common in requests to read or explain.
    return None if match == "ship" else match


def route_skill(prompt: str, skill_index: dict | None = None):
    """Return an advisory skill name, never a grant to act. No source checkout required."""
    action = _action(prompt)
    if not action:
        return None
    return _route(action, _skill_index(paths.REPO) if skill_index is None else skill_index)


def new_skill_evidence(proposal, index, routes=None):
    """Keep only clean actions without an existing route. Never change the source quotes."""
    unserved = []
    for ev in proposal.get("evidence") or []:
        if (not isinstance(ev, dict) or ev.get("event") not in (None, "prompt")
                or ev.get("quarantined") or ev.get("xc") or ev.get("origin") != "user"):
            continue
        if not isinstance(ev.get("sid"), str) or not ev["sid"] or not isinstance(ev.get("q"), str):
            continue
        action = _action(ev["q"])
        if not action:
            continue
        skill = _route(action, index)
        if skill:
            if routes is not None:
                routes.setdefault(skill, set()).add((ev["sid"], ev.get("ts"), ev["q"]))
        elif match_existing_skill([action], index) != "ship":
            unserved.append(dict(ev, q=text.redact(text.strip_attachments(ev["q"]), 300)))
    return unserved if len({ev["sid"] for ev in unserved}) >= 2 else []


def assess_demand(proposals, *, save=False):
    """Revisit old requests before publication and drafting, including model refusals.

    A covered finding is terminal for its exact evidence and skill set. Changing
    either permits reconsideration. Local and GitHub decisions take precedence.
    """
    candidates = [p for p in proposals if p.get("type") == "skill_new" and not p.get("child")
                  and p.get("status") in ("pending", "covered")]
    if not candidates:
        return {}, []
    digest = sha256(__version__.encode())
    index = _skill_index(digest=digest)
    eligible, covered = {}, {}
    for pending in candidates:
        row = pending.copy()
        version = digest.copy()
        version.update(json.dumps(row.get("evidence"), sort_keys=True).encode())
        signature = version.hexdigest()
        routes = {}
        unserved = new_skill_evidence(row, index, routes)
        for skill, examples in routes.items():
            covered.setdefault(skill, set()).update(examples)
        if row["status"] == "covered":
            if row.get("coverage", {}).get("signature") == signature:
                continue
            row.pop("coverage", None)
            row.pop("preparation", None)
            row["status"] = "pending"
        skipped = (row.get("preparation") or {}).get("skipped", "")
        if (routes and not unserved) or str(skipped).startswith("no distinct skill"):
            row.update(status="covered", coverage={"signature": signature, "skills": sorted(routes)})
        elif unserved:
            eligible[row["id"]] = unserved
        if save and row != pending:
            store.write_json(paths.path("proposals", row["id"] + ".json"), row)
            pending.clear()
            pending.update(row)
    summary = [{"skill": name, "asks": len(rows), "sessions": len({key[0] for key in rows})}
               for name, rows in sorted(covered.items())]
    return eligible, summary


def _turn(row):
    if row.get("e") == "prompt" and row.get("runtime"):
        return row.get("request_task"), row.get("t")
    return row.get("request_task", row.get("task")), row.get("t")


def _sessions(days):
    """Monthly fragments share a host-prefixed session key. Clip each event separately."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    now = text.now()
    sessions, modes, prompts = {}, {}, {}
    for fp in sorted(glob.glob(paths.path("events", "*", "*.jsonl"))):
        key = os.path.basename(fp)[:-6]
        for row in store.read_jsonl(fp):
            if not isinstance(row, dict) or not isinstance(row.get("ts"), str) or row["ts"] > now:
                continue
            if row.get("e") == "start":
                modes[key] = row.get("delusional")
            if row["ts"] < cutoff:
                continue
            if row.get("e") == "prompt" and row.get("origin") == "user":
                if "runtime" not in row:
                    row.setdefault("delusional", modes.get(key))
                if row.get("t") is not None:
                    identity = (key, _turn(row))
                    if identity in prompts:
                        first = prompts[identity]
                        if any(first.get(k) != row.get(k) for k in
                               ("q", "task", "delusional", "request_revision", "reply_to", "sig", "feedback_kind")):
                            first["ambiguous"] = True
                        continue
                    prompts[identity] = row
            sessions.setdefault(key, []).append(row)
    return sessions


def _collect_clusters(days: int = 30, *, sessions=None, unobserved=None) -> tuple:
    """Group repeated action requests. An unsupported tool makes a turn inconclusive."""
    index = _skill_index()
    asks = []
    missed_by_skill = {}
    for sid, rows in (sessions if sessions is not None else _sessions(days)).items():
        skill_turns = {}
        for row in rows:
            if row.get("e") == "skill":
                name = str(row.get("name") or "").strip().split(":")[-1]
                skill_turns.setdefault(_turn(row), set()).add(name)
        unknown = {_turn(r) for r in rows if r.get("coverage") is False}
        for r in rows:
            turn = _turn(r)
            if r.get("e") != "prompt" or r.get("origin") != "user" or r.get("xc") or r.get("ambiguous"):
                continue
            quote = text.strip_attachments(r.get("q", ""))
            action = _action(quote)
            if not action:
                continue
            existing = _route(action, index)
            used = skill_turns.get(turn)
            if used and (not existing or existing in used or "" in used):
                continue
            if turn in unknown:
                if existing and unobserved is not None:
                    bucket = unobserved.setdefault(existing, {"n": 0, "sessions": set()})
                    bucket["n"] += 1
                    bucket["sessions"].add(sid)
                continue
            evidence = {"sid": sid, "ts": r["ts"], "q": text.redact(quote, 300),
                        "event": "prompt", "origin": "user", "quarantined": False}
            if existing:
                bucket = missed_by_skill.setdefault(existing, {"skill": existing, "n": 0, "sessions": set(), "evidence": []})
                bucket["n"] += 1
                if sid not in bucket["sessions"] and len(bucket["evidence"]) < 5:
                    bucket["evidence"].append(evidence)
                bucket["sessions"].add(sid)
            else:
                keywords = set(text.keywords(action))
                if len(keywords - META_WORDS) >= 3 and match_existing_skill([action], index) != "ship":
                    asks.append((sid, keywords, text.stem_tokens(action) - META_WORDS, evidence))
    clusters = []
    for sess, kw, stems, evidence in asks:
        for c in clusters:
            raw_j = len(kw & c["kw"]) / max(len(kw | c["kw"]), 1)
            stem_j = len(stems & c["stems"]) / max(len(stems | c["stems"]), 1) if stems and c["stems"] else 0.0
            if raw_j >= 0.5 or stem_j >= 0.5:
                c["n"] += 1
                if sess not in c["sessions"]:
                    c["evidence"].append(evidence)
                c["sessions"].add(sess)
                c["kw"] &= kw if len(c["kw"] & kw) >= 2 else c["kw"]
                c["stems"] &= stems if len(c["stems"] & stems) >= 2 else c["stems"]
                break
        else:
            clusters.append({"kw": set(kw), "stems": set(stems), "n": 1, "sessions": {sess}, "evidence": [evidence]})
    qualified = sorted((c for c in clusters if c["n"] >= 3 and len(c["sessions"]) >= 2), key=lambda c: -c["n"])
    unserved = []
    for c in qualified:
        quotes = [ev.get("q", "") for ev in c["evidence"]]
        skill = match_existing_skill(quotes, index)
        if skill == "ship":
            continue  # Never infer delivery by combining unrelated prompt fragments.
        if skill:
            bucket = missed_by_skill.setdefault(skill, {"skill": skill, "n": 0, "sessions": set(), "evidence": []})
            bucket["n"] += c["n"]
            bucket["sessions"] |= c["sessions"]
            for ev in c["evidence"]:
                if len(bucket["evidence"]) < 5 and ev not in bucket["evidence"]:
                    bucket["evidence"].append(ev)
        elif len(c["kw"] - META_WORDS) >= 3:
            unserved.append({"kw": c["kw"], "n": c["n"], "sessions": c["sessions"], "evidence": c["evidence"]})
    missed = sorted((m for m in missed_by_skill.values() if m["n"] >= 3 and len(m["sessions"]) >= 2),
                    key=lambda m: -m["n"])
    return unserved[:5], missed[:5]


def request_clusters(days: int = 30) -> list:
    """Repeated asks with no skill invoked (excluding asks already covered by an existing skill)."""
    return _collect_clusters(days)[0]


def missed_skill_clusters(days: int = 30) -> list:
    """Repeated asks that matched an existing skill's trigger domain when no skill fired."""
    return _collect_clusters(days)[1]


def report(weeks: int = 4) -> str:
    prof = store.read_json(paths.path("profile.json"), {}) or {}
    weekly = prof.get("weekly", {})
    cur, prev = _sum(weekly, _weeks(weeks)), _sum(weekly, _weeks(2 * weeks)[weeks:])
    out = [f"# honey RSI coach — last {weeks} weeks vs the {weeks} before"]
    n = cur.get("sessions", 0)
    out.append(f"\n## Headline (sessions n={n}, previous n={prev.get('sessions', 0)})")
    if n < MIN_N:
        out.append(f"Insufficient data: {n} observed sessions (need {MIN_N}). Keep working normally; RSI is still collecting.")
    else:
        for f, label in (("correction", "corrections"), ("still", "'still broken'"), ("frustration", "frustration"),
                         ("false_done", "done-claims followed by behavior feedback"), ("unneeded_q", "questions answered with just 'continue'")):
            a, b = _rate(cur, f), _rate(prev, f)
            trend = "" if b is None or a is None else (" ↓ lower" if a < b * 0.7 else " ↑ higher" if a > b * 1.3 else " → flat")
            out.append(f"- {label}: {a} per 10 turns (was {b}){trend}")
        failures = _rate(cur, "eff_failed_calls", "sessions", 1) if cur.get("eff_completed_calls") else "unknown"
        out.append(f"- observed tool failures: {failures} per session; compactions: {_rate(cur, 'compact', 'sessions', 1)} per session")
        out.append(f"- acceptance ('perfect', 'lgtm'…): {_rate(cur, 'accept')} per 10 turns. Read corrections together with this: fewer corrections and fewer acceptances can mean you stopped bothering.")
    out.append("\n## Tool observations")
    calls, completed = cur.get("eff_tool_calls", 0), cur.get("eff_completed_calls", 0)
    if calls:
        out.append(f"- completed tool calls: {completed}/{calls}; unknown results: {max(0, calls - completed)}/{calls}")
        out.append(f"- failed calls: {cur.get('eff_failed_calls', 0)}/{completed} completed calls")
        out.append(f"- repeated reads: {cur.get('eff_repeated_reads', 0)}/{cur.get('eff_read_calls', 0)} completed reads; "
                   f"repeated checks: {cur.get('eff_repeated_checks', 0)}/{cur.get('eff_check_calls', 0)} completed checks")
        out.append(f"- reported duration: {cur.get('eff_duration_ms', 0):g} ms across {cur.get('eff_duration_samples', 0)} "
                   f"of {completed} completed calls")
    else:
        out.append("- No tool result metrics observed yet.")
    out.append("These are observations, not a speedup measurement. Repeated reads/checks can be necessary; "
               "fingerprints reset after mutations and task changes. Missing durations and hook events are not estimated.")
    doms = prof.get("domains", {})
    grow = sorted((k for k, d in doms.items() if d.get("growing", 0) >= 2 and d.get("growing", 0) > d.get("repeating", 0)), key=lambda k: -doms[k]["growing"])
    rep = sorted((k for k, d in doms.items() if d.get("repeating", 0) >= 3), key=lambda k: -doms[k]["repeating"])
    out.append("\n## Where you're growing")
    out += [f"- {k}: improving in {doms[k]['growing']} sessions (repeating in {doms[k].get('repeating', 0)})" for k in grow[:5]] or ["- Not enough evidence yet."]
    out.append("\n## Where mistakes repeat")
    out += [f"- {k}: the same class came up in {doms[k]['repeating']} sessions" for k in rep[:5]] or ["- Nothing repeated ≥3 times."]
    led = curate.load()
    viol = sorted((b for b in led if b.get("status") == "active" and b.get("violations", 0) >= 2), key=lambda b: -b["violations"])
    for b in viol[:3]:
        mode = "JIT prompt-reinforced on matching turns" if curate.needs_reinforcement(b) else "candidate for an enforced guard (Tier 3)"
        out.append(f"- rule {b['id']} keeps being violated ({b['violations']}× of {b.get('relevant', 0)} relevant, injected {b.get('injected', 0)}×): \"{b['then'][:90]}\" → {mode}")
    sc = store.read_json(paths.path("scorecards.json"), {}) or {}
    out.append("\n## Skills")
    if sc:
        out.append("| skill | uses | ✓ | ✗ | uncertain | misfire/missed | status |\n|---|---|---|---|---|---|---|")
        for name, c in sorted(sc.items(), key=lambda kv: -(kv[1].get("inv_user", 0) + kv[1].get("inv_model", 0))):
            out.append(f"| {name} | {c.get('inv_user', 0) + c.get('inv_model', 0)} | {c.get('pos', 0) + c.get('worked', 0)} | "
                       f"{c.get('neg', 0) + c.get('failed', 0)} | {c.get('uncertain', 0)} | "
                       f"{c.get('misfire', 0)}/{c.get('missed', 0)} | {skill_status(c)} |")
        out.append("Versioned feedback counts one outcome per turn. Uncertain records do not count toward patch candidates.")
    else:
        out.append("- No skill use observed yet.")
    unknown = {}
    unserved, missed = _collect_clusters(unobserved=unknown)
    for name, row in sorted(unknown.items()):
        out.append(f"- Invocation coverage unknown for {name} on {row['n']} asks in {len(row['sessions'])} sessions.")
    sugg = []
    for m in missed:
        sample = (m["evidence"][0].get("q", "")[:60] if m["evidence"] else "")
        sugg.append(f"No `{m['skill']}` invocation recorded on {m['n']} matching asks across {len(m['sessions'])} sessions "
                    f"(e.g. \"{sample}\"). Check trigger coverage before changing the description.")
    proposals = review.all_proposals()
    queued = []
    for c in unserved:
        proposal = review.add(2, "skill_new", f"New skill for repeated ask: {' '.join(sorted(c['kw'])[:5])}",
                   f"{c['n']} asks across {len(c['sessions'])} sessions with no skill invoked.",
                   "Draft it with the write-skill skill, plus a should-fire eval from these asks.",
                   c["evidence"], "cluster:" + ",".join(sorted(c["kw"])), proposals=proposals)
        if proposal.get("status") in ("pending", "covered") and proposal.get("evidence") != c["evidence"][:5]:
            proposal["evidence"] = c["evidence"][:5]
            store.write_json(paths.path("proposals", proposal["id"] + ".json"), proposal)
        queued.append((proposal, c))
    eligible, covered = assess_demand(proposals, save=True)
    for row in covered:
        out.append(f"- {row['skill']} covers {row['asks']} saved requests in {row['sessions']} sessions. Review routing first.")
    for proposal, c in queued:
        if proposal["id"] in eligible:
            sugg.append(f"You asked for \"{' '.join(sorted(c['kw'])[:6])}\" {c['n']}× across {len(c['sessions'])} sessions with no skill helping → "
                        "a small dedicated skill could make that one step (proposal queued).")
    for name, c in sc.items():
        st = skill_status(c)
        if st in ("patch-candidate", "desc-fix"):
            sugg.append(f"`{name}` is {st} ({c.get('neg', 0) + c.get('failed', 0)} bad outcomes, {c.get('misfire', 0)} misfires, "
                        f"{c.get('missed', 0)} missed) → the weekly job drafts an eval-gated patch for /rsi review.")
    base = prof.get("baseline", {}).get("slash_distinct_days", [])
    bd = dict((k, v) for k, v in base)
    if bd.get("/model", 0) + bd.get("/effort", 0) >= 20:
        sugg.append(f"You switch /model ({bd.get('/model', 0)} days) and /effort ({bd.get('/effort', 0)} days) often → set per-task defaults "
                    "(e.g. complex investigations on opus/high, quick fixes on sonnet) instead of switching by hand.")
    if bd.get("/usage", 0) >= 10:
        sugg.append(f"You check /usage on {bd['/usage']} distinct days → a rate-limit segment in the statusline would save the round-trip.")
    if cur.get("unneeded_q", 0) >= 3:
        sugg.append(f"The agent asked {cur['unneeded_q']} questions you answered with just 'continue'. "
                    "Review whether permission was already granted; the count alone does not establish unnecessary blocking.")
    out.append("\n## Suggestions")
    out += [f"{i}. {s}" for i, s in enumerate(sugg[:3], 1)] or ["- None with enough evidence yet."]
    out.append("\n## RSI itself")
    by = {}
    for b in led:
        by[b.get("status")] = by.get(b.get("status"), 0) + 1
    decided = [p for p in proposals if p.get("status") in ("applied", "skipped", "never")]
    manual = [p for p in decided if p.get("decision_source") == "human"]
    automatic = sum(p.get("decision_source") == "automatic" for p in decided)
    accepted = sum(p["status"] == "applied" for p in manual)
    costs = [c for c in store.read_jsonl(paths.path("costs.jsonl")) if c.get("ts", "").startswith(text.now()[:7])]
    spend, unknown = _costs(costs)
    out.append(f"- learnings {by or 'none'}. Human review acceptance {accepted}/{len(manual)}, "
               f"automatic {automatic}, unknown source {len(decided) - len(manual) - automatic}. "
               f"Known spend this month ${spend:.3f} ({unknown} unknown costs).")
    prec = precision()
    if prec:
        out.append("- learning precision by source (applied / decided): " + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in prec.items()))
    hosts = {key.partition(":")[2] for key in weekly if key.partition(":")[0] in _weeks(weeks)}
    for host in sorted(hosts):
        totals = _sum({k: w for k, w in weekly.items() if k.partition(":")[2] == host}, _weeks(weeks))
        held, exposed = totals.get("holdout_turns", 0), totals.get("exposed_turns", 0)
        h_corr, e_corr = totals.get("holdout_correction", 0), totals.get("exposed_correction", 0)
        other = totals.get("user_turns", 0) - held - exposed
        o_corr = totals.get("correction", 0) - h_corr - e_corr
        if not (0 <= h_corr <= held and 0 <= e_corr <= exposed and 0 <= o_corr <= other):
            out.append(f"- {host} holdout inconclusive. Inconsistent exposure counts.")
            continue
        out.append(f"- {host or 'unspecified'} corrections/turns: holdout {h_corr}/{held}, "
                   f"exposed {e_corr}/{exposed}, other {o_corr}/{other}. "
                   "Causal effect inconclusive without matched trials.")
    # Old profile counters attributed feedback to the incoming prompt.
    out.append("- For per-host delivery and answer-linked corrections, run `honey rsi analyze`.")
    last_imp = store.read_json(paths.path("state", "improvement-last.json"), {}) or {}
    imp_err = (last_imp.get("result") or {}).get("error") if isinstance(last_imp.get("result"), dict) else None
    if imp_err:
        out.append(f"- warning: last improvement pass errored: {str(imp_err)[:140]}")
    txt = "\n".join(out)
    store.write_text(paths.path("coach", time.strftime("%G-W%V") + ".md"), txt + "\n")
    return txt


def _costs(rows):
    # An outstanding reservation is a budget commitment, not a known charge.
    known = [r["usd"] for r in rows if not r.get("estimated") and type(r.get("usd")) in (float, int)]
    return round(sum(known), 4), len(rows) - len(known)


_ON, _OFF = "delusional_on", "delusional_off"


def _arm():
    return dict(sessions=0, turns=0, corrections=0, tight_scope=0, receipt_gaps=0,
                tool_calls=0, completed_calls=0, tool_fails=0, normalized_failures=0)


def _coverage():
    return dict(linked=0, unsupported=0, missing=0, ambiguous=0)


def _host():
    return {"delivery": dict(full=0, reminder=0, off=0, tight=0, veto=0, unknown=0, ambiguous=0),
            "runtime": {}, "answers": _coverage(), "tools": _coverage(), "feedback": _coverage(), "receipts": _coverage(),
            "results": dict(completed=0, failed=0, unknown=0, checks=0, failed_checks=0),
            "evidence_gaps": dict(failed_check=0, check_without_evidence=0, incomplete_capture=0,
                                  unrecognized_command=0, no_observed_check=0),
            _ON: _arm(), _OFF: _arm()}


def _rates(arm):
    for name in ("corrections", "receipt_gaps"):
        arm[name + "_per_10"] = _rate(arm, name, "turns")
    arm["tight_scope_pct"] = round(100 * arm["tight_scope"] / arm["turns"], 1) if arm["turns"] else None
    arm["tool_fail_pct"] = _rate(arm, "normalized_failures", "completed_calls", 100)


def _link(row, prompts):
    key = _turn(row)
    prompt = prompts.get(key)
    if not prompt or type(key[1]) is not int or not key[0]:
        return "missing"
    rev = prompt.get("request_revision")
    if prompt.get("ambiguous") or rev is not None and row.get("task_revision") != rev:
        return "ambiguous"
    return "unsupported" if row.get("coverage") is False else "linked"


def _gap(observed):
    # Only earlier results in the same request count. Command text is never proof.
    if observed["failed_checks"]:
        return "failed_check"
    if observed["checks"]:
        return "check_without_evidence"
    if observed["unknown"] or observed["unsupported"]:
        return "incomplete_capture"
    if observed["unrecognized"]:
        return "unrecognized_command"
    return "no_observed_check"


def _session_modes(rows, host, arms, summary):
    from honey import intent

    prompts, delivery, answers = {}, defaultdict(set), defaultdict(list)
    feedback = []
    previous = None
    for r in rows:
        event = r.get("e")
        if event in ("start", "cmd", "end", "interrupt"):
            previous = None
        if event == "stop" and r.get("len"):
            answers[_turn(r)].append(r)
        if event == "mode_delivery":
            delivery[_turn(r)].add((r.get("delivered"), r.get("task_revision")))
        if event != "prompt":
            continue
        q = text.strip_attachments(r.get("q") or "")
        if not q or r.get("origin") != "user" or signals.origin(q) != "user" or DELEGATED_REQUEST.search(q):
            summary["noise_prompts"] += 1
            previous = None
            continue
        key = _turn(r)
        prompts[key] = r
        if set(r.get("sig") or []) & signals.NEGATIVE or r.get("feedback_kind") in ("behavior", "requirement"):
            # Earlier clients have no reply field. Require exact consecutive turns
            # and an unchanged answer task, never search for a nearby match.
            feedback.append((r, previous))
        previous = key

    if prompts:
        summary["real"] += 1
    buckets, seen = defaultdict(list), set()
    for key, r in prompts.items():
        stops = answers[key]
        status = _link(stops[0], prompts) if len(stops) == 1 else "ambiguous" if stops else "missing"
        host["answers"][status] += 1
        version = r.get("runtime")
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}", version):
            version = "unknown"
        host["runtime"][version] = host["runtime"].get(version, 0) + 1
        choices = delivery[key]
        delivered, rev = next(iter(choices), (None, None))
        if r.get("ambiguous") or len(choices) > 1 or choices and rev != r.get("request_revision"):
            delivered = "ambiguous"
        elif delivered not in ("full", "reminder", "tight", "veto", "off"):
            delivered = "unknown"
        host["delivery"][delivered] += 1
        mode = _ON if delivered in ("full", "reminder") else _OFF if delivered == "off" else None
        if mode:
            buckets[key].append(host[mode])
        elif delivered == "unknown" and not r.get("runtime") and type(r.get("delusional")) is bool:
            # Preserve the historical descriptive series, never count it as delivery.
            mode = _ON if r["delusional"] else _OFF
        if mode:
            buckets[key].append(arms[mode])
        for arm in buckets[key]:
            arm["sessions"] += id(arm) not in seen
            seen.add(id(arm))
            arm["turns"] += 1
            arm["tight_scope"] += bool(intent.tight_scope(r["q"]))

    for r, prior in feedback:
        turn = r.get("t")
        reply = r.get("reply_to", turn - 1 if not r.get("runtime") and type(turn) is int else None)
        if not prior or not reply or not r.get("task"):
            status = "missing"
        elif (len(answers[prior]) > 1 or r.get("ambiguous") or prompts[prior].get("ambiguous") or prior != (r["task"], reply)
              or type(turn) is not int or reply != turn - 1
              or r.get("reply_revision") != prompts[prior].get("request_revision")):
            status = "ambiguous"
        elif not buckets[prior]:
            status = "unsupported"
        else:
            status = "linked"
            for arm in buckets[prior]:
                arm["corrections"] += 1
        host["feedback"][status] += 1

    _session_tools(rows, prompts, host, buckets, summary)


def _session_tools(rows, prompts, host, buckets, summary):
    """Join once by attempt and use the evidence visible at each warning."""
    observed = defaultdict(Counter)
    attempts, results, receipts, injected, notifications = {}, set(), set(), set(), set()
    normalized, conflicts, outcomes = set(), set(), {}
    for row in rows:
        if row.get("e") != "tool":
            continue
        delta = row.get("metrics") or {}
        call = row.get("call")
        if "failed_calls" in delta:
            normalized.add(_turn(row))
        if call and delta.get("completed_calls"):
            result = delta.get("failed_calls")
            if outcomes.setdefault(call, result) != result:
                conflicts.add(call)
    for r in rows:
        event, key = r.get("e"), _turn(r)
        if event not in ("tool", "tool_fail", "receipt_gap", "inject"):
            continue
        status = _link(r, prompts)
        # Old, taskless logs can still feed the legacy descriptive series.
        legacy = not key[0] and key in prompts and not prompts[key].get("runtime") and not r.get("runtime")
        linked = buckets[key] if status == "linked" or legacy else ()
        if event == "inject":
            if status == "linked" and r.get("hook") == "UserPromptSubmit" and key not in injected:
                injected.add(key)
                summary["jit_rule_injections"] += 1
            continue
        if event == "receipt_gap":
            if key in receipts:
                continue
            receipts.add(key)
            host["receipts"][status] += 1
            for arm in linked:
                arm["receipt_gaps"] += 1
            if status == "linked" and r.get("kind") == "evidence":
                host["evidence_gaps"][_gap(observed[key])] += 1
            continue
        call = r.get("call")
        if call in conflicts:
            if call not in results:
                host["tools"]["ambiguous"] += 1
                host["results"]["unknown"] += 1
                results.add(call)
            observed[key]["unsupported"] += 1
            continue
        if event == "tool_fail":
            # Only the legacy series uses notifications in lieu of result metrics.
            notification = call or (key, r.get("tool"), r.get("ts"))
            if (linked and not r.get("runtime") and key not in normalized
                    and call not in outcomes and notification not in notifications):
                notifications.add(notification)
                for arm in linked:
                    arm["tool_fails"] += 1
            continue
        delta = r.get("metrics") or {}
        calls = delta.get("tool_calls", 0 if "completed_calls" in delta else 1)
        completed = delta.get("completed_calls", 0)
        if call:
            if call in attempts:
                key, status, linked = attempts[call]
                calls = 0
            elif calls:
                attempts[call] = (key, status, linked)
            if call in results:
                continue
            if completed:
                results.add(call)
        if not calls and not (call and call in attempts):
            # A completion outside its attempt window has no safe denominator.
            host["tools"]["missing"] += completed
            continue
        host["tools"][status] += calls
        failed = delta.get("failed_calls", 0)
        checks = delta.get("check_calls", 0)
        failed_checks = delta.get("failed_checks", int(bool(checks and failed and completed == 1)))
        counters_for_result = [host["results"]]
        if status == "linked":
            counters_for_result.append(observed[key])
        for counters in counters_for_result:
            for field, value in (("completed", completed), ("failed", failed), ("unknown", calls - completed),
                                 ("checks", checks), ("failed_checks", failed_checks)):
                counters[field] += value
        observed[key]["unsupported"] += status != "linked"
        # Older adapters retained a truncated command. A line break suffices
        # to show the classifier rejected it, never that a test ran.
        multiline = (not r.get("runtime") and r.get("command_kind") == "shell"
                     and "\n" in (r.get("cmd") or "") and not checks)
        observed[key]["unrecognized"] += delta.get("unrecognized_commands", int(multiline))
        for arm in linked:
            arm["tool_calls"] += calls
            arm["completed_calls"] += completed
            arm["tool_fails"] += failed
            arm["normalized_failures"] += failed


def _mode_analysis(sessions):
    summary = dict(total=len(sessions), real=0, noise_prompts=0, jit_rule_injections=0)
    arms = {_ON: _arm(), _OFF: _arm()}
    hosts = {}
    for key, rows in sessions.items():
        agent = key.split("-", 1)[0]
        if agent not in ("codex", "claude"):
            agent = "unknown"
        if agent not in hosts:
            hosts[agent] = _host()
        _session_modes(rows, hosts[agent], arms, summary)
    summary["filtered_noise"] = len(sessions) - summary["real"]
    for arm in arms.values():
        _rates(arm)
    for name, host in hosts.items():
        for mode in (_ON, _OFF):
            _rates(host[mode])
        ready = (name != "unknown" and len(host["runtime"]) == 1 and "unknown" not in host["runtime"]
                 and all(host[m]["turns"] >= 30 and host[m]["sessions"] >= 15 for m in arms)
                 and not any(host["delivery"][k] for k in ("unknown", "ambiguous"))
                 and not any(host[group][k] for group in ("answers", "feedback", "tools", "receipts")
                             for k in ("missing", "ambiguous", "unsupported"))
                 and not host["results"]["unknown"])
        host["verdict"] = "comparable" if ready else "inconclusive"
    verdict = ("comparable" if hosts and all(h["verdict"] == "comparable" for h in hosts.values())
               else "inconclusive (need complete coverage and >=15 sessions & >=30 turns per arm per host)")
    return summary, {"verdict": verdict, "by_host": hosts,
                     "basis": "Top-level arms include legacy settings. Host arms require observed delivery.", **arms}


def analyze(days: int = 30) -> dict:
    """Noise-filtered session, Delusional-mode, rule-effectiveness, and RSI pipeline diagnostic report."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    sessions = _sessions(days)
    summary, modes = _mode_analysis(sessions)
    led = curate.load()
    active_rules = [b for b in led if b.get("status") == "active"]
    rules_summary = []
    _, brief_ids = curate.brief("claude", "")
    brief_set = set(brief_ids)
    for b in sorted(active_rules, key=lambda x: (-x.get("violations", 0), -x.get("relevant", 0), -curate.score(x))):
        mode = "jit-reinforced" if curate.needs_reinforcement(b) else ("brief" if b["id"] in brief_set else "jit")
        rules_summary.append({"id": b["id"], "scope": b.get("scope"), "mode": mode, "injected": b.get("injected", 0),
                              "relevant": b.get("relevant", 0), "helpful": b.get("helpful", 0),
                              "violations": b.get("violations", 0), "when": b.get("when", "")[:80]})
    unobserved = {}
    unserved, missed = _collect_clusters(days, sessions=sessions, unobserved=unobserved)
    props = review.all_proposals()
    _, covered = assess_demand(props)
    prop_counts = {}
    blocked_props = []
    for p in props:
        st_p = p.get("status", "unknown")
        prop_counts[st_p] = prop_counts.get(st_p, 0) + 1
        if st_p == "pending" and (p.get("attempt_state") == "blocked" or (p.get("preparation") or {}).get("error")):
            blocked_props.append({"id": p["id"], "type": p.get("type"), "title": p.get("title", "")[:70],
                                  "error": (p.get("preparation") or {}).get("error") or p.get("last_error", "")})
    now = text.now()
    costs = [c for c in store.read_jsonl(paths.path("costs.jsonl")) if cutoff <= (c.get("ts") or "") <= now]
    cost_ok = sum(1 for c in costs if c.get("ok") is not False)
    cost_fail = sum(1 for c in costs if c.get("ok") is False)
    cost_usd, unknown = _costs(costs)
    return {
        "days": days,
        "sessions": summary,
        "delusional": modes,
        "rules": {"active": len(active_rules), "total": len(led), "top": rules_summary[:10]},
        "covered_skills": covered,
        "unobserved_skills": [{"skill": name, "asks": m["n"], "sessions": len(m["sessions"])}
                              for name, m in sorted(unobserved.items())],
        "missed_skills": [{"skill": m["skill"], "asks": m["n"], "sessions": len(m["sessions"]),
                           "example": m["evidence"][0].get("q", "")[:80] if m["evidence"] else ""} for m in missed],
        "unserved_clusters": [{"keywords": sorted(c["kw"])[:5], "asks": c["n"], "sessions": len(c["sessions"])} for c in unserved],
        "rsi_health": {"proposals": prop_counts, "blocked": blocked_props[:8],
                       "llm_calls": {"ok": cost_ok, "failed": cost_fail, "usd": cost_usd, "unknown": unknown}},
    }


def format_analysis(data: dict) -> str:
    s = data["sessions"]
    d = data["delusional"]
    h = data["rsi_health"]
    lines = [
        f"# honey RSI analysis (last {data['days']} days)",
        f"\n## Sessions & Signal",
        f"- real user sessions: {s['real']} of {s['total']} ({s['filtered_noise']} host/background noise sessions filtered; {s['noise_prompts']} noise prompts ignored)",
        f"- JIT rule injections (UserPromptSubmit): {s['jit_rule_injections']}",
        "\n## Observation coverage by host",
        "Delivery records guidance emitted by Honey. Legacy settings do not establish delivery. "
        "Failures use completed attempts only. Evidence warnings use earlier checks on the same request.",
    ]
    for name, host in sorted(d.get("by_host", {}).items()):
        lines.append(f"\n### {name}")
        for group in ("runtime", "delivery", "answers", "feedback", "tools", "results", "receipts", "evidence_gaps"):
            values = ", ".join(f"{k}={v}" for k, v in host[group].items())
            lines.append(f"- {group.replace('_', ' ')}: {values or 'unknown'}")
    lines.append(f"\n## Delusional Mode Impact ({d['verdict']})")
    for name, host in sorted(d.get("by_host", {}).items()):
        lines.extend([
            f"\n### {name} · observed delivery ({host['verdict']})",
            "| arm | sessions | turns | corrections/10 | tight-scope % | receipt-gaps/10 | tool-fail % |",
            "|---|---|---|---|---|---|---|",
        ])
        for label, key in (("ON", _ON), ("OFF", _OFF)):
            arm = host[key]
            values = [arm[k] for k in ("sessions", "turns", "corrections_per_10", "tight_scope_pct",
                                       "receipt_gaps_per_10", "tool_fail_pct")]
            lines.append(f"| {label} | " + " | ".join("unknown" if v is None else str(v) for v in values) + " |")
    lines.append(f"\n## Active Rules ({data['rules']['active']} active / {data['rules']['total']} total)")
    if data["rules"]["top"]:
        lines.append("| id | mode | inj | rel | help | viol | when |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in data["rules"]["top"]:
            lines.append(f"| {r['id']} | {r['mode']} | {r['injected']} | {r['relevant']} | {r['helpful']} | {r['violations']} | {r['when'][:55]} |")
    else:
        lines.append("- No active rules yet.")
    if data.get("covered_skills"):
        lines.append("\n## Saved Requests Covered by Existing Skills")
        for m in data["covered_skills"]:
            lines.append(f"- {m['skill']} covers {m['asks']} asks across {m['sessions']} sessions. Review routing first.")
    if data["missed_skills"]:
        lines.append("\n## Missed Existing Skill Triggers")
        for m in data["missed_skills"]:
            lines.append(f"- No `{m['skill']}` invocation recorded for {m['asks']} asks across {m['sessions']} sessions (e.g. \"{m['example']}\")")
    if data.get("unobserved_skills"):
        lines.append("\n## Unknown Invocation Coverage")
    for m in data.get("unobserved_skills", []):
        lines.append(f"- `{m['skill']}` unknown invocation coverage for {m['asks']} asks in {m['sessions']} sessions")
    if data["unserved_clusters"]:
        lines.append("\n## Genuine New-Skill Candidates")
        for c in data["unserved_clusters"]:
            lines.append(f"- {' '.join(c['keywords'])}: {c['asks']} asks across {c['sessions']} sessions")
    lines.append("\n## RSI Pipeline Health")
    lines.append(f"- proposals: {h['proposals'] or 'none'}")
    lines.append(f"- LLM calls ({data['days']}d): {h['llm_calls']['ok']} ok, {h['llm_calls']['failed']} failed, ${h['llm_calls']['usd']:.4f} known spend, {h['llm_calls'].get('unknown', 0)} unknown costs")
    for b in h["blocked"]:
        lines.append(f"- blocked [{b['id']}] ({b['type']}): {b['title']} — {str(b['error'])[:120]}")
    return "\n".join(lines)


def precision() -> dict:
    out = {}
    for g in store.read_jsonl(paths.path("golden.jsonl")):
        s = g.get("source", "?")
        a, n = out.get(s, (0, 0))
        out[s] = (a + (g.get("decision") in ("apply", "edit")), n + 1)
    return out
