"""Pure scheduling decisions and bounded ownership transitions for a local run."""
from __future__ import annotations

import os
import time
import unicodedata
import uuid

from honey import local, runbook


OWNED = ('running', 'verifying')


def step(run, name):
    for item in run['steps']:
        if item['id'] == name:
            return item
    raise ValueError('unknown step')


def owner(run, claim):
    for item in run['steps']:
        if item['state'] in OWNED and item['claim'] == claim and item['expires'] > time.time():
            return item
    raise ValueError('claim is stale, expired or unknown')


def release(item, state, reason=''):
    item.update(state=state, reason=reason)
    for key in ('owner', 'expires', 'claim', 'checking', 'started_at', 'claimed_revision'):
        item.pop(key, None)


def expire(run):
    for item in run['steps']:
        if item['state'] in OWNED and item['expires'] <= time.time():
            release(item, 'stale', 'Previous claim expired. Recheck the work.')
            item['results'] = {}


def _overlap(left, right):
    # Prefer serialization to treating two spellings of the same directory as disjoint.
    def parts(value):
        if value == '.':
            return ()
        return tuple(unicodedata.normalize('NFC', value).casefold().split('/'))

    for a in map(parts, left):
        for b in map(parts, right):
            length = min(len(a), len(b))
            if a[:length] == b[:length]:
                return True
    return False


def conflict(left, right):
    a, b = left['writes'] + left['outputs'], right['writes'] + right['outputs']
    return _overlap(a, right['inputs'] + b) or _overlap(b, left['inputs'])


def safe_paths(cwd, item):
    for relative in item['writes'] + item['inputs'] + item['outputs']:
        dest = cwd
        for component in relative.split('/'):
            dest = os.path.join(dest, component)
            try:
                if local.linked(os.lstat(dest)):
                    raise ValueError('a scoped path contains a symlink or junction')
            except FileNotFoundError:
                break


def _blocked(run, item, active, done):
    if item['state'] not in ('waiting', 'stale'):
        return 'step is ' + item['state']
    if item['attempt'] >= run['attempts']:
        return 'attempt budget exhausted'
    if set(item['needs']) - done:
        return 'unsatisfied prerequisite'
    if len(active) >= run['workers']:
        return 'worker limit reached'
    for other in active:
        if conflict(item, other):
            return 'scope overlaps ' + other['id']
    return ''


def available(run):
    active = [s for s in run['steps'] if s['state'] in OWNED]
    done = {s['id'] for s in run['steps'] if s['state'] == 'passed'}
    return {s['id']: _blocked(run, s, active, done) for s in run['steps']}


def summary(item):
    return dict(step=item['id'], title=item['title'], skill=item['skill'], attempt=item['attempt'],
                routing=item['routing'],
                checks=[name for name in item['checks'] if name not in item['results']],
                writes=item['writes'], inputs=item['inputs'], outputs=item['outputs'])


def describe(nxt):
    line = nxt['action'] + (' ' + nxt['step'] if nxt.get('step') else '')
    if nxt.get('owner'):
        line += ' · owner ' + nxt['owner']
    if nxt.get('checks'):
        line += ' · checks ' + ', '.join(nxt['checks'])
    return line + ' · ' + nxt['reason']


def next_action(run):
    from honey.rsi import procedures
    parallelism = procedures.parallelism(run)
    base = dict(goal=run['goal'], constraints=run['constraints'], run_id=run['run_id'],
                exclusions=run['exclusions'],
                revision=run['revision'], ready=[], batch=[], parallelism=parallelism, blocked={})
    if run['state'] != 'active':
        action = 'resume' if run['state'] == 'paused' else run['state']
        return dict(base, action=action, reason='Run is ' + run['state'])
    blocked = available(run)
    base['ready'] = [name for name, reason in blocked.items() if not reason]
    base['blocked'] = {item['id']: item['reason'] or blocked[item['id']] for item in run['steps']
                       if blocked[item['id']] and item['state'] not in OWNED + ('passed',)}
    if base['ready']:
        remaining = parallelism['recommended'] - sum(s['state'] in OWNED for s in run['steps'])
        batch = []
        for name in base['ready']:
            candidate = step(run, name)
            if len(batch) < remaining and not any(conflict(candidate, other) for other in batch):
                batch.append(candidate)
        if batch:
            base['batch'] = [s['id'] for s in batch]
            item = batch[0]
            return dict(base, **summary(item), action='claim', reason=item['reason'] or 'Prerequisites satisfied')
    for item in run['steps']:
        if item['state'] == 'running':
            action = 'reconcile' if item['id'] == 'deliver' else 'verify'
            reason = 'Check the exact PR target' if action == 'reconcile' else 'Awaiting current evidence'
            return dict(base, **summary(item), owner=item['owner'], action=action,
                        reason=item['reason'] or reason)
    for item in run['steps']:
        if item['state'] == 'verifying':
            return dict(base, **summary(item), owner=item['owner'], action='wait', reason='Verification in progress')
    for item in run['steps']:
        if item['state'] != 'passed':
            exhausted = item['attempt'] >= run['attempts']
            if item.get('recovery') and run['learning'] == 'advisory':
                base['recovery'] = item['recovery']
            if item.get('repeated'):
                return dict(base, **summary(item), action='decision', reason='Same failure on unchanged inputs. Investigate before retrying.')
            return dict(base, **summary(item), action='retry' if not exhausted and item['state'] == 'blocked' else 'decision',
                        reason='Attempt budget exhausted' if exhausted else item['reason'] or blocked[item['id']])
    return dict(base, action='finish', reason='Every required check has current evidence')


def transition(run, a, cwd):
    action = a.action
    if action == 'resume':
        if run['state'] != 'paused':
            raise ValueError('only a paused run can resume')
        for item in run['steps']:
            if item['state'] == 'passed':
                release(item, 'stale', 'Recheck after resume')
                item['results'] = {}
        run['state'] = 'active'
        return None
    if run['state'] != 'active' and not (run['state'] == 'paused' and action == 'cancel'):
        raise ValueError('run is not active')
    if action in ('pause', 'cancel'):
        for item in run['steps']:
            if item['state'] in OWNED:
                release(item, 'stale', 'Claim revoked')
                item['results'] = {}
        run['state'] = 'paused' if action == 'pause' else 'cancelled'
        return None
    if action == 'claim':
        worker = runbook.identifier(a.worker)
        blocked = available(run)
        name = a.step or next((n for n, reason in blocked.items() if not reason), None)
        if not name:
            raise ValueError('no eligible step. Inspect honey run next')
        item = step(run, name)
        if blocked[name]:
            raise ValueError(blocked[name])
        if any(s.get('owner') == worker for s in run['steps']):
            raise ValueError('worker already owns another step')
        safe_paths(cwd, item)
        item.update(owner=worker, claim=uuid.uuid4().hex, started_at=int(time.time()), expires=time.time() + run['lease'],
                    claimed_revision=run['revision'] + 1, attempt=item['attempt'] + 1, results={}, state='running', reason='')
        run['peak_workers'] = max(run['peak_workers'], sum(s['state'] in OWNED for s in run['steps']))
        return item
    if action == 'retry':
        item = step(run, a.step)
        if item['state'] != 'blocked' or item['attempt'] >= run['attempts']:
            raise ValueError('retry requires a blocked step with remaining attempts')
        if item.get('repeated'):
            raise ValueError('repeated failure on unchanged inputs. Change the inputs before retrying')
        item.pop('recovery', None)
        item.pop('reported_change', None)
        if a.recovery and run['learning'] == 'advisory':
            item['reported_change'] = a.recovery
        release(item, 'waiting', 'Retry approved for the current scope')
        item['results'] = {}
        return item
    item = owner(run, a.claim)
    if action == 'renew':
        item['expires'] = time.time() + run['lease']
    elif action == 'fail' and item['state'] == 'running':
        release(item, 'blocked', runbook.label(a.reason))
    else:
        raise ValueError('invalid transition')
    return item
