"""One bounded improvement attempt per day, driven by ordinary detached session jobs.

The caller owns store.job_lock. Generation creates evaluated child proposals. Drafting
is never recorded as application. No proposal text is executed as a command.
"""
from __future__ import annotations

import json
import os
import re
import time

from honey import paths
from honey.rsi import autonomy, coach, patch, review, store, text

INTERVAL_SECONDS = 24 * 3600


def _skill(proposal: dict, index):
    name = proposal.get('skill')
    if not name:
        pattern = (r'^Patch the ([a-z][a-z0-9-]*) skill \(' if proposal.get('type') == 'skill_patch'
                   else r'^([a-z][a-z0-9-]*) skill:')
        match = re.match(pattern, proposal.get('title', ''))
        name = match.group(1) if match else None
    if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9-]*', name):
        return None
    return name if os.path.isfile(os.path.join(index.source, 'skills', name, 'SKILL.md')) else None


def run() -> dict:
    """Prepare at most one child; a preparation failure cannot stop application."""
    try:
        result = _run()
        if autonomy.enabled():
            state_file = paths.path('state', 'improvement-last.json')
            latest = store.read_json(state_file, {}) or {}
            latest.update(last_checked_at=text.now(), last_check_result=result.get('result', result))
            store.write_json(state_file, latest)
        return result
    except Exception as exc:
        state_file = paths.path('state', 'improvement-last.json')
        previous = store.read_json(state_file, {}) or {}
        out = dict(previous, ts=text.now(), result={'error': text.redact(str(exc), 400)})
        store.write_json(state_file, out)
        return out


def _run() -> dict:
    if not autonomy.enabled():
        return {'skipped': 'autonomy disabled'}
    from honey.rsi import publish
    proposals = review.all_proposals()
    publish.reconcile(proposals=proposals)
    if not autonomy.enabled():
        return {'skipped': 'autonomy disabled'}
    demand, _ = coach.assess_demand(proposals, save=True)
    state_file = paths.path('state', 'improvement-last.json')
    previous = store.read_json(state_file, {}) or {}
    parents = review.parent_index(proposals)
    pending = review.pending(proposals)
    pending_patches = [p for p in pending if p.get('type') == 'skill_patch' and
                       (not review.remote_block_reason(p, parents) or
                        (p.get('application') or {}).get('state') == 'sync_pending')]
    if any(p.get('attempt_state') != 'blocked' or
           (p.get('application') or {}).get('state') == 'sync_pending' for p in pending_patches):
        return {'skipped': 'waiting for pending evaluated patch'}
    last_skip = (previous.get('result') or {}).get('skipped', '')
    was_budget_deferred = isinstance(last_skip, str) and last_skip.startswith(
        ('weekly_usd budget', 'monthly_usd budget'))
    if not was_budget_deferred and time.time() - previous.get('attempted_at', 0) < INTERVAL_SECONDS:
        return {'skipped': 'daily improvement cooldown'}
    choices = []
    verified_quotes = {}
    index = patch.EvidenceIndex()
    attempted = previous.get('targets', {})
    diagnosed_skills = {_skill(p, index) for p in proposals
                        if p.get('type') in ('toolkit_fix', 'upstream_port') and
                        (review.remote_block_reason(p, parents) or p.get('status') != 'applied' and
                         (p.get('child') or p.get('status') in ('skipped', 'never', 'closed')))}
    unavailable_skills = diagnosed_skills | {_skill(p, index) for p in pending_patches}
    diagnosed_skills.update(unavailable_skills)
    for p in pending:
        if review.remote_block_reason(p, parents):
            continue
        if p.get('type') == 'toolkit_fix' and not p.get('repair') and not p.get('child'):
            skill = _skill(p, index)
            if skill and skill not in unavailable_skills:
                diagnosed_skills.add(skill)
                if skill not in verified_quotes:
                    verified_quotes[skill] = patch.evidence_for(skill, proposals=proposals, index=index)
                if verified_quotes[skill]:
                    choices.append((p.get('prepared_at', 0), p['id'], p, skill))
                else:
                    p['preparation'] = {'blocked': 'skill diagnosis has no verified user evidence'}
                    store.write_json(paths.path('proposals', p['id'] + '.json'), p)
        elif p.get('type') == 'upstream_port' and not p.get('child'):
            skill = _skill(p, index)
            if skill and skill not in unavailable_skills and isinstance(p.get('upstream'), str) and p['upstream'].strip():
                diagnosed_skills.add(skill)
                choices.append((p.get('prepared_at', 0), p['id'], p, skill))
        elif p.get('type') == 'skill_new' and not p.get('child'):
            if p['id'] in demand:
                choices.append((p.get('prepared_at', 0), p['id'], p, None))
            else:
                p['preparation'] = {'blocked': 'new skill needs source-backed user quotes from two sessions'}
                store.write_json(paths.path('proposals', p['id'] + '.json'), p)
    for skill, status in patch.candidates():
        if skill not in diagnosed_skills and patch.evidence_for(skill, proposals=proposals, index=index):
            choices.append((attempted.get('skill:' + skill, 0), 'skill:' + skill, None, skill))
    if not choices:
        return {'skipped': 'no actionable skill evidence'}
    _, ident, proposal, skill = min(choices, key=lambda row: row[:2])
    blocked = patch._budget_block()
    if blocked:
        # No provider call has started. Preserve the previous real-attempt clock.
        out = dict(previous, ts=text.now(), id=ident, result={'skipped': blocked})
        store.write_json(state_file, out)
        if proposal:
            proposal['preparation'] = out['result']
            store.write_json(paths.path('proposals', ident + '.json'), proposal)
        return out
    now = time.time()
    attempted[ident] = now
    out = {'attempted_at': now, 'ts': text.now(), 'id': ident, 'targets': attempted}
    # Persist before the external call: crashes and failed calls also respect cooldown.
    store.write_json(state_file, out)
    if proposal:
        proposal['prepared_at'] = now
        store.write_json(paths.path('proposals', ident + '.json'), proposal)
    try:
        if proposal and proposal.get('type') == 'skill_new':
            result = patch.propose_new(dict(proposal, evidence=demand[ident]))
        elif proposal and proposal.get('type') == 'upstream_port':
            result = patch.propose(skill, 'upstream', proposal['upstream'], proposal)
        elif proposal:
            note = json.dumps({'verified_user_quotes': verified_quotes[skill]}, ensure_ascii=False)
            result = patch.propose(skill, 'diagnosis', note, proposal)
        else:
            result = patch.propose(skill, 'scorecard')
        if not isinstance(result, dict):
            raise ValueError('skill generator returned no structured result')
    except Exception as exc:
        result = {'error': text.redact(str(exc), 400)}
    if proposal and store.read_json(paths.path('proposals', ident + '.json')) != proposal:
        result = {'error': 'proposal changed during preparation'}
    elif proposal:
        proposal['preparation'] = result
        if result.get('proposed'):
            proposal['child'] = result['proposed']
        if proposal.get('type') == 'skill_new' and str(result.get('skipped', '')).startswith('no distinct skill'):
            coach.assess_demand([proposal], save=True)
        else:
            store.write_json(paths.path('proposals', ident + '.json'), proposal)
    out['result'] = result
    store.write_json(state_file, out)
    return out
