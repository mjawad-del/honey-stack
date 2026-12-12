"""A skill's current scorecard, separate from its historical regression examples."""
from __future__ import annotations

import os
import re

from honey import paths
from honey.hashing import sha256
from honey.rsi import store, text


def skill_sha(name: str, root: str | None = None) -> str:
    """Hash the actual host copy at observation time or the target checkout at draft time."""
    name = name.split(":")[-1]
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,59}", name):
        return ""
    try:
        with open(os.path.join(root or paths.REPO, "skills", name, "SKILL.md"), "rb") as f:
            return sha256(f.read()).hexdigest()
    except OSError:
        return ""


def reset(skill: str, root: str) -> None:
    """Only called after the evaluated revision has been merged and synced."""
    fp = paths.path("scorecards.json")
    cards = store.read_json(fp, {}) or {}
    cards[skill] = {"agents": {}, "patched_at": text.now(), "skill_sha": skill_sha(skill, root)}
    store.write_json(fp, cards, sort=True)


def eligible(card: dict, current: str, event: dict) -> bool:
    """An old timestamp cannot become fresh by being reflected again today."""
    if event.get("skill_sha") and event["skill_sha"] != current:
        return False
    cutoff = card.get("patched_at")
    if cutoff:
        return bool(current and event.get("skill_sha") == current
                    and isinstance(event.get("ts"), str) and event["ts"] >= cutoff)
    return not card.get("skill_sha") or bool(event.get("skill_sha"))


def bump(skill: str, field: str, agent: str, *, version="", event_id="", ts="") -> None:
    name = skill.split(":")[-1]
    if not name:
        return
    fp = paths.path("scorecards.json")
    cards = store.read_json(fp, {}) or {}
    card = cards.get(name) or {}
    current = skill_sha(name)
    if version and current and version != current:
        return  # delayed observation from an older cached copy
    cutoff = card.get("patched_at")
    if not version and card.get('skill_sha'):
        return
    if cutoff:
        if version and (not ts or ts < cutoff):
            return
        if not version:
            if not field.startswith("inv_"):
                return
            # Old clients may report a use with no hash. A separate counter
            # keeps that use visible without reviving the previous failures.
            if not card.get("unversioned"):
                card = {"patched_at": cutoff, "unversioned": True}
    if version and card.get("skill_sha") != version:
        # Legacy post-patch rows may contain the previous version's whole lifetime.
        card = {"skill_sha": version}
        if cutoff:
            card["patched_at"] = cutoff
    if event_id:
        # The observer and reflector can both see a single correction. Keep one
        # count per source turn, separately for invocation and outcome.
        group = "inv" if field.startswith("inv_") else "outcome"
        key = sha256(f"{agent}:{event_id}:{group}".encode()).hexdigest()[:24]
        recent = card.setdefault("recent", [])
        if key in recent:
            return
        recent.append(key)
        del recent[:-512]
    agents = card.setdefault("agents", {})
    for counter in ("pos", "neg", "cont", "neutral", "misfire", "missed", "worked", "failed", "inv_user", "inv_model"):
        card.setdefault(counter, 0)
    card[field] = card.get(field, 0) + 1
    if field.startswith("inv_"):
        agents[agent] = agents.get(agent, 0) + 1
        card["last_used"] = ts or text.now()
    cards[name] = card
    store.write_json(fp, cards, sort=True)
