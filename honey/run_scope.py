"""Bind task-backed runs to their live request. A journal never grants permission."""
from __future__ import annotations

import json
import re

from honey import local, paths, runbook, scheduler, scope, tasks
from honey.hashing import sha256
from honey.rsi import coach, procedures, store


def _identity(task):
    return sha256(json.dumps([task.get('id'), task.get('cwd'), tasks.declared_targets(task)], sort_keys=True).encode()).hexdigest()


def bind(run, sid, task, extra_checks):
    run['origin'] = runbook.task_key(run['agent'], sid, task)
    run['binding'] = dict(session=sid, identity=_identity(task), extra_checks=extra_checks,
                          versions=[r['revision'] for r in task.get('requirements', [])])


def validate(run):
    if 'binding' not in run:
        return
    row = run['binding']
    if (not run['origin'] or not isinstance(row, dict)
            or set(row) != {'session', 'identity', 'extra_checks', 'versions'}
            or not isinstance(row['session'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', row['session'])
            or not runbook._hex(row['identity']) or not isinstance(row['versions'], list)
            or len(row['versions']) not in (0, len(scheduler.step(run, 'integrate')['needs']))):
        raise ValueError('invalid origin task binding')
    runbook._items(row['extra_checks'], runbook.identifier)
    for version in row['versions']:
        runbook.bounded(version, 1, 10**9)


def _current(run):
    binding = run.get('binding')
    if not binding:
        raise ValueError('legacy origin task cannot be revalidated. Cancel and start again from current scope')
    sid = binding['session']
    state = local.read_session(local.session_file(run['agent'], sid))
    task = state.get('task')
    if (not isinstance(task, dict) or _identity(task) != binding['identity'] or tasks.ownership_lost(state)):
        raise ValueError('origin task, ownership or targets changed. Review the current scope and restart')
    return task, runbook.task_key(run['agent'], sid, task)


def require_current(run):
    if run['origin'] and _current(run)[1] != run['origin']:
        raise ValueError('origin task changed. Inspect honey run next before continuing')


def save_current(run, event):
    """Match hook lock order: session first, then workspace. No commands under these locks."""
    if not run.get('binding'):
        require_current(run)
        return runbook.save(run, event)
    with store.session_lock(local.session_file(run['agent'], run['binding']['session'])):
        require_current(run)
        runbook.save(run, event)


def next_action(run):
    nxt = scheduler.next_action(run)
    if run['state'] == 'active' and run['origin']:
        try:
            if _current(run)[1] == run['origin']:
                return nxt
            action, reason = 'amend', 'The origin task changed. Review the updated task and use honey run amend --from-task'
        except (ValueError, OSError):
            action, reason = 'decision', 'Cannot revalidate the origin task. Inspect task ownership before restarting'
        for key in ('step', 'owner', 'title', 'skill', 'checks', 'recovery', 'routing', 'inputs', 'outputs', 'writes'):
            nxt.pop(key, None)
        nxt.update(action=action, reason=reason, ready=[], batch=[], decisive_check='')
    return nxt


def guard_delivery(run):
    if run['delivery']:
        from honey import recall
        for line in [run['goal'], *run['constraints']]:
            if re.search(r"\b(?:do not|don['’]?t|never|no|without|hold off on)\b[^.!?\n]{0,65}"
                         r"\b(?:push(?:ing)?|publish(?:ing)?|ship(?:ping)?|pr|pull request)\b",
                         recall.action_text(line), re.I):
                raise ValueError('delivery conflicts with a restriction. Restart without --base')


def amend(run, cwd):
    if run['state'] != 'active' or not run['origin']:
        raise ValueError('an active task-backed run is required')
    task, key = _current(run)
    if key == run['origin']:
        raise ValueError('origin task has no changes')
    contract = scope.from_task(task)
    rows, binding = contract.get('requirements', []), run['binding']
    prior = binding['versions']
    if (not prior or len(rows) < len(prior) or contract.get('scope_incomplete')
            or any(r['operation'] not in ('code', 'generic') for r in rows)):
        raise ValueError('cannot safely amend these requirements. Review the task and restart')
    if any(s.get('effect', {}).get('state') == 'pending' for s in run['steps']):
        raise ValueError('resolve the pending delivery before changing the plan')
    constraints = tasks.constraints(list(dict.fromkeys(run['constraints'] + contract['constraints'])))
    changed = constraints != run['constraints']
    run.update(goal=runbook.label(contract['request'], tasks.REQUEST_LIMIT), constraints=constraints)
    guard_delivery(run)
    gate = scheduler.step(run, 'integrate')
    index = coach._skill_index(paths.REPO)
    for i, row in enumerate(rows):
        checks = list(dict.fromkeys(row['checks'] + binding['extra_checks']))
        if i >= len(prior):
            # New work has no established file boundary. Serialize it conservatively.
            added = runbook._step(dict(id=row['id'], title=row['title'], checks=checks), index)
            run['steps'].insert(i, added)
            gate['needs'].append(added['id'])
            continue
        item = run['steps'][i]
        if row['revision'] < prior[i] or checks != item['checks']:
            raise ValueError('incompatible origin task checks or revision')
        if row['revision'] != prior[i]:
            item['title'] = runbook.label(row['title'], tasks.REQUEST_LIMIT)
        elif item['title'] != runbook.label(row['title'], tasks.REQUEST_LIMIT):
            raise ValueError('unversioned change to origin task')
    for i, item in enumerate(run['steps']):
        if (item['state'] in scheduler.OWNED or i >= len(rows) or changed
                or i < len(prior) and rows[i]['revision'] != prior[i]):
            if item['state'] in (*scheduler.OWNED, 'passed'):
                scheduler.release(item, 'stale', 'Recheck against amended scope')
                item['results'] = {}
            for field in ('recovery', 'reported_change', 'shown', 'eligible', 'recovery_shown'):
                item.pop(field, None)
    run['workflow'] = procedures.workflow(cwd, run['steps'], run['goal'], constraints, run['exclusions'], run['delivery'])
    bind(run, binding['session'], task, binding['extra_checks'])
    save_current(run, 'amended')
