"""Bounded run contracts. Plan inputs describe work, never commands, results or permissions."""
from __future__ import annotations

import graphlib
import json
import os
import re
import time
import uuid

from honey import automatic, checkpoints, local, paths, tasks
from honey.hashing import sha256
from honey.rsi import revisions, store, text


MAX_BYTES = 2 * 1024 * 1024
MAX_STEPS = 32
RESERVED = ('integrate', 'deliver')
FIELDS = {'id', 'title', 'needs', 'checks', 'writes', 'inputs', 'outputs', 'skill'}
STATE_FIELDS = {'state', 'attempt', 'results', 'reason', 'claim', 'owner', 'expires', 'checking',
                'routing', 'started_at', 'claimed_revision', 'failure', 'effect', 'shown', 'eligible', 'repeated',
                'reported_change', 'recovery', 'recovery_shown', 'refreshes', 'refresh_inputs',
                'abandoned', 'failures'}
RUN_FIELDS = {'schema_version', 'workspace', 'run_id', 'state', 'goal', 'agent', 'constraints',
              'steps', 'delivery', 'revision', 'workers', 'attempts', 'lease', 'created', 'events',
              'lessons', 'history', 'peak_workers', 'learning', 'workflow', 'origin', 'exclusions'}


class Conflict(ValueError):
    """Another owner advanced the journal between a read and a conditional write."""


def root(cwd):
    """Use the nearest worktree boundary, including Git files in linked worktrees and submodules."""
    current = start = checkpoints._canonical(cwd)
    while not os.path.lexists(os.path.join(current, '.git')):
        parent = os.path.dirname(current)
        if current == parent:
            return start
        current = parent
    return current


def asks(prompt):
    """Split explicit action lists only. Preserve the original request including restrictions."""
    from honey import intent, recall
    from honey.rsi import coach
    body = recall.action_text(prompt)
    if intent.question_only(body) or intent.status_check(body) or tasks.INSPECT.search(body):
        return []
    items = intent.items(prompt)
    if not items and ',' in body and '\n' not in prompt and len(prompt) <= tasks.REQUEST_LIMIT:
        # Split only parallel imperatives. Keep lists of nouns and quoted operands intact.
        verbs = r'(?:repair|fix|update|write|create|implement|add|preserve|keep|open|run|test|verify|document)'
        if re.match(r'^\s*(?:please )?' + verbs + r'\b', body, re.I):
            cuts = list(re.finditer(r'(?:,\s*(?:and\s+)?|\s+and\s+)(?=' + verbs + r'\b)', body, re.I))
            if cuts and len(cuts) < 9:
                starts = [0] + [m.end() for m in cuts]
                ends = [m.start() for m in cuts] + [len(prompt)]
                return [prompt[a:b].strip() for a, b in zip(starts, ends)]
    if not items or any(not coach._action(item) for item in items):
        return []
    return items


def _hint(ctx, prompt):
    cwd = ctx.payload.get('cwd')
    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return ''
    task = ctx.state.get('task') or {}
    run = read(cwd)
    if run and run['state'] in ('active', 'paused'):
        key = [run['run_id'], run['revision'], task.get('id'), task.get('scope_revision')]
        if prompt and ctx.state.get('run_hint') == key:
            return ''
        ctx.state['run_hint'] = key
        return ('Workspace run ' + run['state'] + '. Inspect honey run next --json before continuing '
                'matching work. Saved scope grants no permissions.')
    if (prompt and task.get('mode') == 'execute' and task.get('operation') in (None, 'code', 'generic')
            and asks(prompt)):
        return ('For these asks, use honey run start --from-task --agent ' + ctx.agent +
                ' or a plan with explicit dependencies, then honey run next --json.')
    return ''


def hint(ctx, prompt=None):
    """Read local metadata only. Never hash files, claim work or echo stored instructions in a hook."""
    return automatic._attempt(ctx, _hint, prompt)


def task_key(agent, sid, task):
    """Only the initiating task may opt in to recording its own live integration command."""
    if not isinstance(task, dict) or not task.get('id'):
        raise ValueError('missing origin task')
    fields = (agent, sid, task['id'], task.get('cwd'), task.get('constraints'), task.get('checks'),
              task.get('mode'), task.get('operation'), task.get('read_only'), tasks.declared_targets(task),
              task.get('request'), task.get('requirements'), task.get('scope_revision'), task.get('scope_incomplete'))
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def label(value, limit=300):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise ValueError(f'expected 1–{limit} characters')
    result = text.redact(' '.join(value.split()), limit)
    if not result:
        raise ValueError('empty description')
    return result


def identifier(value):
    if not isinstance(value, str) or not tasks.NAME.fullmatch(value):
        raise ValueError('use a short lowercase identifier with letters, numbers or hyphens')
    return value


def bounded(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'expected an integer between {low} and {high}')
    return value


def _items(values, parse, maximum=12):
    if not isinstance(values, list) or len(values) > maximum:
        raise ValueError(f'expected a list of at most {maximum} items')
    parsed = [parse(v) for v in values]
    if len(set(parsed)) != len(parsed):
        raise ValueError('duplicate entry')
    return parsed


def path(value):
    if value == '.':
        return value
    if (not isinstance(value, str) or value != label(value, 512)
            or any(c in value for c in '\\:*?"<>|') or value.startswith('-')
            or any(part.lower() in ('', '.', '..', '.git') or part.endswith(('.', ' '))
                   for part in value.split('/'))):
        raise ValueError('expected a literal workspace-relative path')
    return value


def _step(spec, index, *, system=False):
    if not isinstance(spec, dict) or set(spec) - FIELDS:
        raise ValueError('invalid step fields')
    name = identifier(spec.get('id'))
    if name in RESERVED and not system:
        raise ValueError(f'{name} is a reserved step')
    title = label(spec.get('title', name), tasks.REQUEST_LIMIT)
    skill = spec.get('skill')
    source = 'system' if system else 'explicit'
    if skill is None:
        from honey.rsi import coach
        skill = ('debug' if re.match(r'^(?:please )?(?:fix|debug|repair)\b', title, re.I)
                 else coach.route_skill(title, index))
        source = 'intent' if skill else 'default'
        skill = skill or 'execute'
    if identifier(skill) not in index:
        raise ValueError(f'unknown skill {skill}')
    step = dict(id=name, title=title, skill=skill,
                needs=_items(spec.get('needs', []), identifier, MAX_STEPS),
                checks=_items(spec.get('checks', ['tests']), identifier),
                writes=_items(spec.get('writes', ['.']), path, 20),
                outputs=_items(spec.get('outputs', []), path, 20),
                inputs=_items(spec.get('inputs', []), path, 20))
    if not step['checks']:
        raise ValueError('each step needs at least one check')
    if not step['writes'] and not step['inputs']:
        step['inputs'] = ['.']
    routing = dict(source=source, considered=list(dict.fromkeys([skill, 'execute'])) if source == 'intent' else [skill],
                   skill_sha=revisions.skill_sha(skill))
    return dict(step, state='waiting', attempt=0, results={}, reason='', routing=routing)


def _order(steps):
    by_id = {s['id']: s for s in steps}
    if len(steps) != len(by_id):
        raise ValueError('duplicate step ID')
    if any(n not in by_id for s in steps for n in s['needs']):
        raise ValueError('unknown dependency')
    try:
        order = graphlib.TopologicalSorter({k: s['needs'] for k, s in by_id.items()}).static_order()
        return [by_id[name] for name in order]
    except graphlib.CycleError as exc:
        raise ValueError('cyclic dependencies') from exc


def _base(base):
    if (not isinstance(base, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}', base)
            or '..' in base or '//' in base or base.endswith(('/', '.', '.lock')) or label(base) != base):
        raise ValueError('invalid PR base')
    return base


def new(cwd, spec, agent, workers, attempts, lease):
    from honey.rsi import coach, procedures
    if set(spec) - {'goal', 'steps', 'constraints', 'exclusions', 'base', 'draft', 'integration_checks'}:
        raise ValueError('unknown plan field')
    goal = label(spec.get('goal'), tasks.REQUEST_LIMIT)
    rows = spec.get('steps')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_STEPS:
        raise ValueError(f'a plan requires 1–{MAX_STEPS} steps')
    index = coach._skill_index(paths.REPO)
    steps = _order([_step(row, index) for row in rows])
    # Shared outputs are always tested on the combined tree, even on hosts without child events.
    steps.append(_step(dict(id='integrate', title='Verify the combined change', skill='verify',
                            needs=[s['id'] for s in steps], writes=[],
                            checks=spec.get('integration_checks', ['integration'])), index, system=True))
    base, draft = spec.get('base'), spec.get('draft', False)
    if type(draft) is not bool or (draft and not base):
        raise ValueError('a draft requires a PR base')
    delivery = None
    if base is not None:
        from honey import run_delivery
        delivery = dict(base=_base(base), draft=draft, destination=run_delivery.destination(cwd), branch=None)
        steps.append(_step(dict(id='deliver', title='Verify the pull request', skill='ship',
                                needs=['integrate'], checks=['pull-request'], writes=[]), index, system=True))
    constraints = tasks.constraints(spec.get('constraints', []))
    exclusions = tasks.constraints(spec.get('exclusions', []))
    workflow = procedures.workflow(cwd, steps, goal, constraints, exclusions, delivery)
    return dict(schema_version=1, workspace=automatic._workspace(root(cwd))[1], run_id=uuid.uuid4().hex,
                state='active', goal=goal, agent=agent, constraints=constraints, exclusions=exclusions,
                steps=steps, workflow=workflow, origin=None, delivery=delivery, revision=0, workers=bounded(workers, 1, 8),
                attempts=bounded(attempts, 1, 20), lease=bounded(lease, 1, 86400),
                created=int(time.time()), events=[], lessons=[], history=[], learning='advisory', peak_workers=0)


def _hex(value, size=64):
    return isinstance(value, str) and len(value) == size and re.fullmatch('[0-9a-f]+', value)


def _validate_progress(step, revision):
    state = step['state']
    fields = {'claim', 'owner', 'expires', 'started_at', 'claimed_revision'} & step.keys()
    if state in ('running', 'verifying'):
        if (not _hex(step.get('claim'), 32) or type(step.get('expires')) not in (int, float)
                or not 0 < step['expires'] < 10 ** 12 or not step['attempt']):
            raise ValueError('invalid claim')
        identifier(step.get('owner'))
        bounded(step.get('started_at'), 0, 10**12)
        bounded(step.get('claimed_revision'), 1, 10**12)
    elif fields:
        raise ValueError('orphaned claim')
    if state == 'verifying':
        if step.get('checking') not in step['checks'] or step['checking'] in step['results']:
            raise ValueError('invalid check in progress')
    elif 'checking' in step:
        raise ValueError('orphaned check')
    if (state == 'passed') != (set(step['checks']) == set(step['results'])):
        raise ValueError('inconsistent completion evidence')
    from honey import run_records
    run_records.evidence(step, revision)


def validate(run, key):
    if (set(run) - {'binding'} != RUN_FIELDS or type(run.get('schema_version')) is not int or run['schema_version'] != 1
            or run.get('workspace') != key or not _hex(run.get('run_id'), 32)
            or run.get('agent') not in ('codex', 'claude')
            or run.get('state') not in ('active', 'paused', 'cancelled', 'complete')
            or not isinstance(run.get('steps'), list) or not 2 <= len(run['steps']) <= MAX_STEPS + 2
            or not isinstance(run.get('events'), list) or len(run['events']) > 100):
        raise ValueError('invalid run version, workspace or state')
    bounded(run.get('workers'), 1, 8)
    bounded(run['peak_workers'], 0, run['workers'])
    bounded(run['created'], 0, 10 ** 12)
    if (not _hex(run['workflow']) or run['origin'] is not None and not _hex(run['origin'])
            or run['learning'] not in ('advisory', 'shadow', 'off') or not isinstance(run['lessons'], list)
            or len(run['lessons']) > 80 or not isinstance(run['history'], list) or len(run['history']) > 60):
        raise ValueError('invalid learning record')
    from honey import run_records
    run_records.learning(run)
    bounded(run.get('attempts'), 1, 20)
    bounded(run.get('lease'), 1, 86400)
    bounded(run.get('revision'), 1, 10 ** 12)
    label(run.get('goal'), tasks.REQUEST_LIMIT)
    if any(tasks.constraints(run[k]) != run[k] for k in ('constraints', 'exclusions')):
        raise ValueError('invalid scope description')
    delivery = run['delivery']
    if delivery is not None:
        if (not isinstance(delivery, dict) or set(delivery) != {'base', 'draft', 'branch', 'destination'}
                or type(delivery['draft']) is not bool
                or delivery['destination'] is not None and not _hex(delivery['destination'])):
            raise ValueError('invalid delivery settings')
        _base(delivery['base'])
        if delivery['branch'] is not None:
            _base(delivery['branch'])
    for step in run['steps']:
        if not isinstance(step, dict) or not FIELDS.issubset(step) or set(step) - FIELDS - STATE_FIELDS:
            raise ValueError('invalid step')
        identifier(step['id'])
        identifier(step['skill'])
        routing = step.get('routing')
        if (not isinstance(routing, dict) or set(routing) != {'skill_sha', 'source', 'considered'}
                or routing['source'] not in ('intent', 'default', 'explicit', 'system')
                or step['skill'] not in _items(routing['considered'], identifier, 2)
                or not _hex(routing['skill_sha'])):
            raise ValueError('invalid skill routing')
        label(step['title'], tasks.REQUEST_LIMIT)
        _items(step['needs'], identifier, MAX_STEPS)
        _items(step['inputs'], path, 20)
        _items(step['writes'], path, 20)
        _items(step['outputs'], path, 20)
        run_records.attempts(step, run['attempts'])
        if (not _items(step['checks'], identifier) or not isinstance(step.get('results'), dict)
                or set(step['results']) - set(step['checks']) or
                not isinstance(step.get('reason'), str) or
                step.get('state') not in ('waiting', 'running', 'verifying', 'passed', 'blocked', 'stale')):
            raise ValueError('invalid step state or evidence')
        _validate_progress(step, run['revision'])
    ids = [s['id'] for s in run['steps']]
    _order(run['steps'])
    if any(ids.index(n) >= i for i, s in enumerate(run['steps']) for n in s['needs']):
        raise ValueError('invalid dependency order')
    gate = ids.index('integrate') if 'integrate' in ids else 0
    if (not gate or run['steps'][gate]['needs'] != ids[:gate] or set(ids[:gate]) & set(RESERVED)
            or ids[gate:] != (['integrate', 'deliver'] if delivery else ['integrate'])
            or any(s['writes'] or s['inputs'] != ['.'] for s in run['steps'][gate:])
            or (delivery and (run['steps'][-1]['needs'] != ['integrate']
                              or run['steps'][-1]['checks'] != ['pull-request']))):
        raise ValueError('invalid integration step')
    from honey import run_scope
    run_scope.validate(run)
    run_records.transitions(run)
    if run['state'] == 'complete' and any(s['state'] != 'passed' for s in run['steps']):
        raise ValueError('run is incomplete')
    if delivery:
        from honey import run_delivery
        run_delivery.validate(run['steps'][-1], delivery)


def _read(file, fd, key):
    data = local.read_object(file, MAX_BYTES, no_links=True, dir_fd=fd)
    validate(data, key)
    from honey.rsi import procedures
    procedures.expire_recoveries(data)
    return data


def read(cwd):
    key = automatic._workspace(root(cwd))[1]
    try:
        with checkpoints._directory(key, False, bucket='workflows') as (directory, fd):
            return _read(automatic._filename(directory, fd, 'run.json'), fd, key)
    except FileNotFoundError:
        return None


def save(run, event, step=None, *, starting=False, observation=None):
    """Commit only against the exact revision read. Never hold this lock during tests or GitHub I/O."""
    key = run['workspace']
    with automatic._storage(key, True) as (recovery, fd):
        file = os.path.join(os.path.dirname(recovery), 'run.json')
        try:
            current = _read(file, fd, key)
        except FileNotFoundError:
            current = None
        if starting:
            if current and current['state'] not in ('complete', 'cancelled'):
                raise ValueError('an active run already owns this workspace. Inspect honey run next')
            if current:
                run['lessons'], run['history'] = current['lessons'], current['history']
                # Legacy hosts sent only a revision. Never recycle it across runs.
                run['revision'] = current['revision']
        elif not current or (current['run_id'], current['revision']) != (run['run_id'], run['revision']):
            raise Conflict('run changed concurrently. Reload honey run next')
        run['revision'] += 1
        row = dict(event=event, at=int(time.time()), revision=run['revision'])
        if step:
            row.update(step=step['id'], attempt=step['attempt'])
            if 'owner' in step:
                row.update(owner=step['owner'], started_at=step['started_at'])
        if event == 'dispatch':
            row['assignments'] = [dict(step=s['id'], owner=s['owner'], attempt=s['attempt'])
                                  for s in run['steps'] if s.get('claimed_revision') == run['revision']]
        if observation:
            row.update(observation)
        run['events'] = (run['events'] + [row])[-100:]
        validate(run, key)
        if len(json.dumps(run, indent=1).encode()) >= MAX_BYTES:
            raise ValueError('run exceeds local storage limit')
        store.write_json(file, run, dir_fd=fd)
