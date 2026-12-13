"""Pure scheduling decisions and bounded ownership transitions for a local run."""
from __future__ import annotations

import os
import time
import unicodedata
import uuid

from honey import local, run_records, runbook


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


def release(item, state, reason='', *, refresh_input=None, abandoned=False):
    if abandoned:
        item['abandoned'] = item.get('abandoned', 0) + 1
    elif state == 'blocked' and item['state'] in OWNED:
        item['failures'] = item.get('failures', 0) + 1
    elif state == 'stale' and item['state'] in (*OWNED, 'passed'):
        # No new input hash for mandatory prerequisite and resume checks.
        item.setdefault('refresh_inputs', []).append(refresh_input)
    item.update(state=state, reason=reason)
    for key in ('owner', 'expires', 'claim', 'checking', 'started_at', 'claimed_revision'):
        item.pop(key, None)


def expire(run):
    for item in run['steps']:
        if item['state'] in OWNED and item['expires'] <= time.time():
            release(item, 'stale', 'Previous claim expired. Recheck the work.', abandoned=True)
            item['results'] = {}


def _overlap(left, right):
    # Prefer serialization to treating two spellings of the same directory as disjoint.
    def parts(value):
        if value == '.':
            return ()
        return tuple(unicodedata.normalize('NFC', value).casefold().split('/'))

    for source in left:
        a = parts(source)
        for target in right:
            b = parts(target)
            length = min(len(a), len(b))
            if a[:length] == b[:length]:
                return source if len(a) >= len(b) else target
    return ''


def _shared_path(left, right):
    a, b = left['writes'] + left['outputs'], right['writes'] + right['outputs']
    return _overlap(a, right['inputs'] + b) or _overlap(b, left['inputs'])


def conflict(left, right):
    return bool(_shared_path(left, right))


def _collision(item, others):
    for other in others:
        path = _shared_path(item, other)
        if path:
            return f"scope overlaps {other['id']} at {path}"
    return ''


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


def pending_refresh(item):
    """The extra fingerprint belongs to stale proof awaiting its next claim."""
    return item['state'] == 'stale' and len(item.get('refresh_inputs', ())) > item.get('refreshes', 0)


def _remaining(run):
    return run_records.refresh_limit(run) - sum(s.get('refreshes', 0) for s in run['steps'])


def _budget(run, item):
    refreshes = item.get('refreshes', 0)
    if pending_refresh(item):
        history = item['refresh_inputs']
        if history[-1] is not None and history[-1] in history[:-1]:
            return 'Repeated refresh input. Investigate the cycle before continuing.'
        if refreshes >= run_records.MAX_REFRESHES or _remaining(run) <= 0:
            return 'Proof refresh budget exhausted'
    elif (item['attempt'] - refreshes >= run['attempts']
          or item.get('failures', 0) + item.get('abandoned', 0) >= run['attempts']):
        return 'Attempt budget exhausted'
    return ''


def _blocked(run, item, active, done):
    if item['state'] not in ('waiting', 'stale'):
        return 'step is ' + item['state']
    if reason := _budget(run, item):
        return reason
    if set(item['needs']) - done:
        return 'unsatisfied prerequisite'
    return _collision(item, active) or ('worker limit reached' if len(active) >= run['workers'] else '')


def available(run):
    active = [s for s in run['steps'] if s['state'] in OWNED]
    done = {s['id'] for s in run['steps'] if s['state'] == 'passed'}
    # Stable within each group, so next, implicit claims and dispatch agree.
    ordered = sorted(run['steps'], key=lambda item: item['attempt'] != 0)
    return {s['id']: _blocked(run, s, active, done) for s in ordered}


def summary(item):
    checks = [name for name in item['checks'] if name not in item['results']]
    failed = item.get('failure', {}).get('check')
    decisive = failed if failed in checks else next(iter(checks), '')
    return dict(step=item['id'], title=item['title'], skill=item['skill'], attempt=item['attempt'],
                refreshes=item.get('refreshes', 0), failures=item.get('failures', 0), abandoned=item.get('abandoned', 0),
                routing=item['routing'], checks=checks, decisive_check=item.get('checking', decisive),
                writes=item['writes'], inputs=item['inputs'], outputs=item['outputs'])


def describe(nxt):
    line = nxt['action'] + (' ' + nxt['step'] if nxt.get('step') else '')
    if nxt.get('owner'):
        line += ' · owner ' + nxt['owner']
    if nxt.get('checks'):
        line += ' · checks ' + ', '.join(nxt['checks'])
    return line + ' · ' + nxt['reason']


def handoff(run, nxt):
    """Project the recent journal without commands, private claims or raw check output."""
    stale, owners, last = {}, {}, {}
    for item in run['steps']:
        name = item['id']
        if item['state'] in OWNED:
            owners[name] = item['owner']
        if item['state'] == 'stale':
            paths = list(dict.fromkeys(item['inputs'] + item['writes'] + item['outputs']))
            stale[name] = dict(reason=item['reason'], paths=paths[:4], omitted_paths=max(0, len(paths) - 4),
                               needs=item['needs'])
        proof = item.get('failure')
        if proof and proof['recorded_revision'] > last.get('recorded_revision', 0):
            last = dict(step=name, check=proof['check'], exit_code=proof['exit_code'],
                        owner=proof['owner'], attempt=proof['attempt'], recorded_revision=proof['recorded_revision'])
            if (item['state'] == 'blocked' and item['attempt'] == proof['attempt']
                    and run['learning'] == 'advisory' and item.get('reported_change')):
                last['reported_change'] = item['reported_change']
    fields = ('revision', 'event', 'step', 'owner', 'check', 'exit_code')
    changes = [{key: row[key] for key in fields if key in row} for row in run['events']
               if row['event'] in ('verified', 'failed', 'discarded', 'amended', 'fail', 'retry')]
    return dict(action=describe(nxt), decisive_check=nxt['decisive_check'], blockers=nxt['blocked'],
                owners=owners, stale=stale, changes=changes[-5:], last_failure=last,
                concurrency=nxt['concurrency'])


def _batch(run, base, blocked):
    limits = base['concurrency']['limited_by']
    done = {s['id'] for s in run['steps'] if s['state'] == 'passed'}
    for item in run['steps']:
        if item['state'] not in ('waiting', 'stale') or not blocked[item['id']]:
            continue
        missing = [name for name in item['needs'] if name not in done]
        limits[item['id']] = 'waiting for ' + ', '.join(missing) if missing else blocked[item['id']]
    advice = base['parallelism']
    remaining = advice['recommended'] - base['concurrency']['active']
    refresh_slots = _remaining(run)
    batch = []
    for name in base['ready']:
        candidate = step(run, name)
        reason = _collision(candidate, batch)
        if not reason and pending_refresh(candidate) and refresh_slots <= 0:
            reason = 'Proof refresh budget reserved by this batch'
        if not reason and len(batch) >= remaining:
            reason = ('worker limit reached' if advice['recommended'] == run['workers']
                      else 'matched history · ' + advice['evidence'].replace('_', ' '))
        if reason:
            limits[name] = reason
        else:
            batch.append(candidate)
            refresh_slots -= int(pending_refresh(candidate))
    return [item['id'] for item in batch]


def next_action(run):
    from honey.rsi import procedures
    parallelism = procedures.parallelism(run)
    concurrency = dict(parallelism, limit=run['workers'], active=sum(s['state'] in OWNED for s in run['steps']),
                       peak=run['peak_workers'], limited_by={})
    base = dict(concurrency=concurrency, goal=run['goal'], constraints=run['constraints'], run_id=run['run_id'],
                exclusions=run['exclusions'],
                revision=run['revision'], ready=[], batch=[], parallelism=parallelism, blocked={})
    if run['state'] != 'active':
        action = 'resume' if run['state'] == 'paused' else run['state']
        return dict(base, decisive_check='', action=action, reason='Run is ' + run['state'])
    blocked = available(run)
    base['ready'] = [name for name, reason in blocked.items() if not reason]
    base['blocked'] = {item['id']: (item['reason'] if item['state'] == 'blocked' else '') or blocked[item['id']]
                       for item in run['steps'] if blocked[item['id']] and item['state'] not in OWNED + ('passed',)}
    base['batch'] = _batch(run, base, blocked)
    if base['batch']:
        item = step(run, base['batch'][0])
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
            exhausted = _budget(run, item)
            if item.get('recovery') and run['learning'] == 'advisory':
                base['recovery'] = item['recovery']
            if item.get('repeated'):
                return dict(base, **summary(item), action='decision', reason='Same failure on unchanged inputs. Investigate before retrying.')
            return dict(base, **summary(item), action='retry' if not exhausted and item['state'] == 'blocked' else 'decision',
                        reason=exhausted or item['reason'] or blocked[item['id']])
    return dict(base, decisive_check='', action='finish', reason='Every required check has current evidence')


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
                release(item, 'stale', 'Claim revoked', abandoned=True)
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
        if pending_refresh(item):
            item['refreshes'] = item.get('refreshes', 0) + 1
        item.update(owner=worker, claim=uuid.uuid4().hex, started_at=int(time.time()), expires=time.time() + run['lease'],
                    claimed_revision=run['revision'] + 1, attempt=item['attempt'] + 1, results={}, state='running', reason='')
        run['peak_workers'] = max(run['peak_workers'], sum(s['state'] in OWNED for s in run['steps']))
        return item
    if action == 'retry':
        item = step(run, a.step)
        if item['state'] != 'blocked' or _budget(run, item):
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
