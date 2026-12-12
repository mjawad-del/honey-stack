"""Tier 1: proposals that edit ~/.claude/CLAUDE.md or ~/.codex/AGENTS.md. Applied after evidence validation under the configured review policy.

Additions go inside a managed block; removals of the user's own lines must match the line exactly. Every apply stores the
file's previous text in the proposal so `honey rsi revert <id>` restores it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from honey import paths
from honey.rsi import curate, review, store, text

BEGIN, END = "<!-- honey:rsi:begin -->", "<!-- honey:rsi:end -->"
HERE = os.path.dirname(os.path.abspath(__file__))
GRADUATE_DAYS, GRADUATE_HELPFUL = 30, 3


def target(which: str) -> str:
    if which not in ("claude", "codex"):
        raise ValueError("instruction target must be claude or codex")
    return os.path.join(paths.codex_dir(), "AGENTS.md") if which == "codex" else os.path.join(paths.claude_dir(), "CLAUDE.md")


def _read(fp):
    try:
        with open(fp, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def add_to_block(doc: str, line: str) -> str:
    if BEGIN in doc and END in doc:
        head, rest = doc.split(BEGIN, 1)
        body, tail = rest.split(END, 1)
        lines = [l for l in body.strip("\n").splitlines() if l.strip()]
        if line not in lines:
            lines.append(line)
        return head + BEGIN + "\n" + "\n".join(lines) + "\n" + END + tail
    sep = "" if doc.endswith("\n") or not doc else "\n"
    return doc + sep + f"\n## Learned by honey RSI\n{BEGIN}\n{line}\n{END}\n"


def _managed_index(doc, line):
    lines = doc.splitlines()
    if lines.count(BEGIN) != 1 or lines.count(END) != 1:
        return None
    matches = [i for i in range(lines.index(BEGIN) + 1, lines.index(END)) if lines[i] == line]
    return matches[0] if len(matches) == 1 else None


def delivered(b, agent):
    rec = (b.get("deliveries") or {}).get(agent)
    return bool(rec and rec.get("version") == curate.rule_version(b)
                and _managed_index(_read(target(agent)), rec.get("line")) is not None)


def _legacy_delivery(b):
    """Reconstruct a pre-versioning insertion only when the saved before/after pair proves origin."""
    deliveries = {}
    for proposal in review.all_proposals():
        e, before = proposal.get("edit") or {}, proposal.get("before")
        if (not isinstance(e, dict) or e.get("bullet") != b["id"] or e.get("action") != "add"
                or proposal.get("status") != "applied" or not isinstance(before, str)
                or not isinstance(e.get("line"), str) or e.get("file") not in ("claude", "codex")):
            continue
        line = "- " + e["line"].lstrip("- ")
        if line in before.splitlines():
            continue
        after = add_to_block(before, line)
        if hashlib.sha256(after.encode()).hexdigest() == proposal.get("after_sha"):
            deliveries[e["file"]] = dict(line=line, inserted=True)
    return deliveries


def withdraw(b):
    """Remove only an unchanged line this proposal inserted into the managed block."""
    for host, rec in (b.get("deliveries") or _legacy_delivery(b)).items():
        if not rec.get("inserted") or host not in ("claude", "codex"):
            continue
        fp = target(host)
        doc = _read(fp)
        index = _managed_index(doc, rec.get("line"))
        if index is not None:
            lines = doc.splitlines(keepends=True)
            del lines[index]
            if _read(fp) != doc:
                raise ValueError("instruction file changed during withdrawal")
            store.write_text(fp, "".join(lines))
    b.pop("deliveries", None)


def graduate() -> list:
    """Long-proven bullets → proposal to make them permanent instructions (frees brief budget)."""
    out, proposals = [], review.all_proposals()
    for b in curate.load():
        if (b.get("status") == "active" and b.get("helpful", 0) >= GRADUATE_HELPFUL and b.get("severity", 1) >= 2
                and b.get("activated") and curate._days(b["activated"]) >= GRADUATE_DAYS and b.get("scope") in ("global", "user", "agent:claude", "agent:codex")):
            which = "codex" if b["scope"] == "agent:codex" else "claude"
            if b["scope"] in ("global", "user") and not os.path.isfile(target("claude")) and os.path.isfile(target("codex")):
                which = "codex"
            if b.get("deliveries", {}).get(which):
                continue  # a removed or altered instruction is not silently reinstalled
            if any(p.get("status") == "never" and (p.get("edit") or {}).get("bullet") == b["id"]
                   and p["edit"].get("file") == which for p in proposals):
                continue
            line = curate.line(b).split(" [b-")[0]
            version = curate.rule_version(b)
            out.append(review.add(1, "instr_line", f"Make permanent in {os.path.basename(target(which))}: {b['then'][:60]}",
                                  f"Active {int(curate._days(b['activated']))} days, helpful {b['helpful']}×, never harmful > helpful.",
                                  f"Add the line to the managed block of {target(which)}; the brief then drops it.",
                                  b.get("evidence", [])[-2:], f"graduate:{which}:{version}", proposals=proposals))
            p = out[-1]
            if "edit" not in p:
                p.update(edit={"file": which, "action": "add", "line": line, "bullet": b["id"], "version": version})
                store.write_json(paths.path("proposals", p["id"] + ".json"), p)
    return out


def llm_audit() -> list:
    """Weekly: find instruction lines that active learnings contradict or that keep drawing corrections."""
    from honey.rsi import reflect
    active = [b for b in curate.load() if b.get("status") == "active" and
              b.get("scope") in ("global", "user", "agent:claude", "agent:codex")]
    docs = {w: _read(target(w)) for w in ("claude", "codex")}
    if not active or not any(docs.values()) or reflect.budget_block(reflect.engine()[0] or "", amount=0.05):
        return []
    schema = {"type": "object", "additionalProperties": False, "required": ["items"], "properties": {"items": {"type": "array", "maxItems": 5, "items": {
        "type": "object", "additionalProperties": False, "required": ["file", "action", "line", "replacement", "reason", "bullet_ids"],
        "properties": {"file": {"type": "string", "enum": ["claude", "codex"]}, "action": {"type": "string", "enum": ["remove", "edit"]},
                       "line": {"type": "string", "maxLength": 400}, "replacement": {"type": "string", "maxLength": 400},
                       "reason": {"type": "string", "maxLength": 240}, "bullet_ids": {"type": "array", "maxItems": 4, "items": {"type": "string"}}}}}}}
    with open(os.path.join(HERE, "prompts", "audit.md"), encoding="utf-8") as f:
        system = f.read()
    user = "ACTIVE LEARNINGS:\n" + "\n".join(f"{b['id']} WHEN {b['when']} THEN {b['then']} (helpful {b.get('helpful',0)}, violations {b.get('violations',0)})" for b in active)
    for w, d in docs.items():
        user += f"\n\nFILE {w}:\n" + d[:12000]
    with store.unlocked():
        result, _, _ = reflect.reflect_call(system, user, schema, 0.05, job="audit")
    current = {b["id"]: curate.rule_version(b) for b in curate.load() if b.get("status") == "active"}
    out, proposals = [], review.all_proposals()
    for it in (result or {}).get("items", []):
        bullet_ids = it.get("bullet_ids") or []
        versions = {b["id"]: curate.rule_version(b) for b in active if curate.in_scope(b.get("scope"), it.get("file"), "")}
        if (not bullet_ids or any(ident not in versions or versions[ident] != current.get(ident) for ident in bullet_ids)
                or it.get("file") not in docs or docs[it["file"]] != _read(target(it["file"]))):
            continue
        line = it.get("line", "").rstrip("\n")
        doc = docs.get(it.get("file"), "")
        if not line or doc.count(line) != 1 or text.injection_hit(it.get("replacement", "")):
            continue  # must quote one exact existing line
        legacy = hashlib.sha1(f"audit:{it['file']}:{line}".encode()).hexdigest()[:12]
        if any(p.get("status") == "never" and (p.get("fp") == legacy or
               ((p.get("edit") or {}).get("file") == it["file"] and p["edit"].get("line") == line))
               for p in proposals):
            continue
        edit = {"file": it["file"], "action": it["action"], "line": line, "replacement": it.get("replacement", "")}
        selected = {ident: versions[ident] for ident in bullet_ids}
        identity = json.dumps([edit, selected], sort_keys=True)
        p = review.add(1, "instr_" + it["action"], f"{it['action'].title()} a line in {os.path.basename(target(it['file']))}",
                       text.redact(it.get("reason", ""), 240), f"{it['action']}: \"{line[:120]}\"" + (f" → \"{it['replacement'][:120]}\"" if it["action"] == "edit" else ""),
                       [{"q": f"contradicted by {', '.join(bullet_ids)}"}], "audit:" + identity, proposals=proposals)
        if p.get("status") == "pending" and "edit" not in p:
            p["edit"] = edit
            p["bullet_ids"] = bullet_ids
            p["bullet_versions"] = selected
            store.write_json(paths.path("proposals", p["id"] + ".json"), p)
        out.append(p)
    return out


def in_managed_block(p: dict) -> bool:
    """True only if the quoted line sits inside honey's own managed block (never a user-written line)."""
    e = p.get("edit") if isinstance(p, dict) else None
    if not isinstance(e, dict) or e.get("file") not in ("claude", "codex"):
        return False
    inside = False
    for raw in _read(target(e["file"])).splitlines():
        if raw == BEGIN:
            inside = True
        elif raw == END:
            inside = False
        elif raw == e.get("line"):
            return inside
    return False


def apply(p: dict) -> str:
    if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]+", p["id"]):
        raise ValueError("instruction proposal has no valid id")
    e = p.get("edit")
    if not isinstance(e, dict) or e.get("action") not in ("add", "edit", "remove"):
        raise ValueError("proposal has no supported instruction edit")
    fp = target(e.get("file"))
    versions = dict(p.get("bullet_versions") or {})
    if e.get("bullet"):
        versions[e["bullet"]] = e.get("version")
    if versions:
        rows = curate.load()
        sources = {b["id"]: b for b in rows if b["status"] == "active" and curate.in_scope(b.get("scope"), e["file"], "")}
        for bid, version in versions.items():
            if bid not in sources or curate.rule_version(sources[bid]) != version:
                raise ValueError("instruction source changed, missing or out of scope")
    line = e.get("line")
    if not isinstance(line, str) or not line.strip() or "\n" in line or "\r" in line or line in (BEGIN, END):
        raise ValueError("instruction must quote a nonempty single line")
    replacement = e.get("replacement")
    if e["action"] == "edit" and (not isinstance(replacement, str) or not replacement.strip()
                                  or "\n" in replacement or "\r" in replacement):
        raise ValueError("instruction replacement must be a nonempty single line")
    if text.injection_hit(line if e["action"] == "add" else replacement or ""):
        raise ValueError("instruction rejected by injection scan")
    current = _read(fp)
    doc = p.get("before", current)
    if not isinstance(doc, str):
        raise ValueError("invalid saved instruction text")
    if e["action"] == "add":
        if not line.lstrip("- ").strip():
            raise ValueError("instruction bullet must have text")
        if doc.count(BEGIN) != doc.count(END) or doc.count(BEGIN) > 1 or (BEGIN in doc and doc.index(END) < doc.index(BEGIN)):
            raise ValueError("instruction managed block is malformed")
        new = add_to_block(doc, "- " + line.lstrip("- "))
    else:
        lines = doc.splitlines(keepends=True)
        matches = [i for i, existing in enumerate(lines) if existing.rstrip("\r\n") == line]
        if len(matches) != 1:
            raise ValueError(f"the line no longer appears exactly once in {fp}; skipping")
        i = matches[0]
        ending = lines[i][len(line):]
        lines[i] = replacement + ending if e["action"] == "edit" else ""
        new = "".join(lines)
    after = hashlib.sha256(new.encode("utf-8")).hexdigest()
    if current not in (doc, new) or ("before" in p and p.get("after_sha") != after):
        raise ValueError("instruction file or proposal changed since the edit was prepared")
    # Persist the original text before touching the file. A retry can finish the
    # ledger update after a crash without taking ownership of an existing line.
    if "before" not in p:
        p.update(before=doc, after_sha=after)
        store.write_json(paths.path("proposals", p["id"] + ".json"), p)
    if current != new:
        if _read(fp) != current:
            raise ValueError("instruction file changed during application")
        store.write_text(fp, new)
    if e.get("bullet"):
        b = sources[e["bullet"]]
        managed = "- " + line.lstrip("- ")
        b.setdefault("deliveries", {})[e["file"]] = dict(proposal=p["id"], version=e["version"],
                                                       line=managed, inserted=_managed_index(doc, managed) is None)
        b["updated"] = text.now()
        curate.save(rows)
    return f"updated {fp}"


def revert(pid: str) -> str:
    fp_p = paths.path("proposals", pid + ".json")
    p = store.read_json(fp_p)
    if not p or "before" not in p:
        raise SystemExit(f"{pid} has nothing to revert")
    fp = target((p.get("edit") or {}).get("file"))
    if not p.get("after_sha") or hashlib.sha256(_read(fp).encode("utf-8")).hexdigest() != p["after_sha"]:
        p["revert_conflict"] = {"ts": text.now(), "reason": "instruction file changed after application"}
        store.write_json(fp_p, p)
        raise ValueError(f"{fp} changed after {pid}; refusing to overwrite later edits")
    store.write_text(fp, p["before"])
    edit = p.get("edit") or {}
    if edit.get("bullet"):
        rows = curate.load()
        for b in rows:
            rec = (b.get("deliveries") or {}).get(edit["file"]) or {}
            if b["id"] == edit["bullet"] and rec.get("proposal") == pid:
                del b["deliveries"][edit["file"]]
                curate.save(rows)
                break
    p.update(status="reverted", decided=text.now())
    store.write_json(fp_p, p)
    return f"restored {fp} to its text before {pid}"
