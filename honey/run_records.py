"""Validation for nested journal data. A malformed record must not become worker guidance."""
from __future__ import annotations

from honey import check_quality
from honey.runbook import MAX_STEPS, _hex, _items, bounded, identifier

_OBSERVATIONS = {'failed', 'verified', 'discarded', 'inspected'}
_EVENTS = _OBSERVATIONS | {'started', 'claim', 'dispatch', 'renew', 'fail', 'retry', 'checking', 'publishing',
                           'pause', 'resume', 'cancel', 'amended', 'reconciled', 'finished', 'feedback', 'forget'}


def _shape(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required).union(optional):
        raise ValueError('invalid journal entry')


def _assignment(row, steps):
    if identifier(row['step']) not in steps:
        raise ValueError('unknown step in journal')
    bounded(row['attempt'], 1, steps[row['step']]['attempt'])
    if 'owner' in row:
        identifier(row['owner'])


def coverage(item):
    if item['id'] == 'deliver':
        return 'pull-request'
    return 'workspace' if '.' in item['writes'] + item['inputs'] else 'scoped'


MAX_REFRESHES = MAX_STEPS + 2


def refresh_limit(run):
    # Allow a dependency chain to invalidate all predecessors, plus one full
    # resume. Small runs get room for several independent input changes.
    size = len(run['steps'])
    return max(8, size * (size + 1) // 2)


def attempts(item, limit):
    total = bounded(item.get('attempt'), 0, limit + MAX_REFRESHES)
    refreshes = bounded(item.get('refreshes', 0), 0, min(MAX_REFRESHES, max(0, total - 1)))
    failed = bounded(item.get('failures', 0), 0, limit)
    abandoned = bounded(item.get('abandoned', 0), 0, limit)
    if total - refreshes > limit or failed + abandoned > min(total, limit):
        raise ValueError('inconsistent attempt counters')
    # Stale evidence reserves its input fingerprint until the next claim.
    inputs = item.get('refresh_inputs', [])
    pending = total > 0 and item.get('state') == 'stale'
    if (not isinstance(inputs, list) or not refreshes <= len(inputs) <= refreshes + int(pending)
            or any(value is not None and not _hex(value) for value in inputs)):
        raise ValueError('invalid refresh history')
    claimed = [value for value in inputs[:refreshes] if value is not None]
    if len(claimed) != len(set(claimed)):
        raise ValueError('duplicate refresh input')


def transitions(run):
    from honey import scheduler
    if sum(s.get('refreshes', 0) for s in run['steps']) > refresh_limit(run):
        raise ValueError('run refresh budget exceeded')
    steps = {s['id']: s for s in run['steps']}
    active = [s for s in run['steps'] if s['state'] in scheduler.OWNED]
    if (len(active) > run['peak_workers'] or (active and run['state'] != 'active')
            or any(len({s[k] for s in active}) != len(active) for k in ('owner', 'claim'))
            or any(scheduler.conflict(a, b) for i, a in enumerate(active) for b in active[i+1:])):
        raise ValueError('inconsistent worker claims')
    for item in [s for s in run['steps'] if s['state'] in (*scheduler.OWNED, 'passed')]:
        if any(steps[k]['state'] != 'passed' for k in item['needs']):
            raise ValueError('required evidence missing')
        if item.get('claimed_revision', 0) > run['revision']:
            raise ValueError('unknown claim revision')
    revision = run['revision'] - len(run['events'])
    if not run['events'] or revision < 0:
        raise ValueError('missing run history')
    for row in run['events']:
        revision += 1
        extra = ('check', 'snapshot', 'claimed_revision', 'coverage', 'exit_code') if (
            isinstance(row, dict) and row.get('event') in tuple(_OBSERVATIONS)) else ()
        _shape(row, ('event', 'at', 'revision', *extra), ('step', 'attempt', 'owner', 'started_at', 'assignments'))
        if (not isinstance(row['event'], str) or row['event'] not in _EVENTS
                or bounded(row['revision'], 1, 10**12) != revision):
            raise ValueError('invalid transition')
        bounded(row['at'], 0, 10**12)
        if 'step' in row or 'attempt' in row:
            if not {'step', 'attempt'} <= row.keys():
                raise ValueError('incomplete transition')
            _assignment(row, steps)
        if extra:
            if (not row.get('owner') or row.get('step') not in steps
                    or row['check'] not in steps[row['step']]['checks'] or type(row['exit_code']) is not int
                    or not _hex(row['snapshot']) or row['coverage'] != coverage(steps[row['step']])):
                raise ValueError('invalid check observation')
            bounded(row['claimed_revision'], 1, revision - 1)
        if 'owner' in row or 'started_at' in row:
            if 'step' not in row or 'owner' not in row:
                raise ValueError('missing worker identity')
            bounded(row.get('started_at'), 0, 10**12)
        if 'assignments' in row or row['event'] == 'dispatch':
            jobs = row.get('assignments')
            if row['event'] != 'dispatch' or not isinstance(jobs, list) or not 1 <= len(jobs) <= run['workers']:
                raise ValueError('invalid dispatch')
            for job in jobs:
                _shape(job, ('step', 'attempt', 'owner'))
                _assignment(job, steps)


def _command(command):
    from honey.rsi import procedures
    if not isinstance(command, str) or len(command) > procedures.COMMAND_LIMIT or not procedures.SIMPLE.fullmatch(command):
        raise ValueError('invalid procedure command')


def learning(run):
    from honey.rsi import procedures
    seen = set()
    for outcome in run['history']:
        _shape(outcome, ('agent', 'run_id', 'workflow', 'first_pass', 'rework', 'workers', 'duration_s', 'mode', 'eligible'),
               ('followup',))
        if 'followup' in outcome and outcome['followup'] not in procedures.FOLLOWUPS:
            raise ValueError('invalid run feedback')
        if (not _hex(outcome['workflow']) or not _hex(outcome['run_id'], 32) or outcome['run_id'] in seen
                or outcome['first_pass'] is not (outcome['rework'] == 0) or outcome['mode'] not in ('advisory', 'shadow')
                or outcome['agent'] not in ('claude', 'codex')):
            raise ValueError('invalid run history')
        seen.add(outcome['run_id'])
        bounded(outcome['workers'], 1, 8)
        bounded(outcome['duration_s'], 0, 10**12)
        bounded(outcome['rework'], 0, 1000)
        bounded(outcome['eligible'], 0, 1000)
    seen.clear()
    for row in run['lessons']:
        counts = ('shown', 'used', 'successes', 'recoveries', 'failures', 'helpful', 'last')
        _shape(row, ('id', 'agent', 'step', 'skill', 'check', 'command', 'state', 'context', 'source', *counts),
               ('failure_signature', 'reported_change', 'credited_run', 'recovery_source'))
        if 'recovery_source' in row:
            recovery = row['recovery_source']
            _shape(recovery, ('run_id', 'at'))
            if not _hex(recovery['run_id'], 32):
                raise ValueError('invalid recovery source')
            bounded(recovery['at'], 0, 10**12)
        for key in ('id', 'skill', 'step', 'check'):
            identifier(row[key])
        _command(row['command'])
        if (row['id'] in seen or not _hex(row['context']) or row['state'] not in ('active', 'retired')
                or row['agent'] not in ('claude', 'codex')
                or row['id'] != 'p-' + procedures._hash(row['context'], row['check'], row['command'])[:16]
                or 'failure_signature' in row and not _hex(row['failure_signature'])
                or 'credited_run' in row and not _hex(row['credited_run'], 32)
                or 'reported_change' in row and row['reported_change'] not in procedures.CHANGES):
            raise ValueError('invalid procedure')
        seen.add(row['id'])
        for key in counts:
            bounded(row[key], 0, 10**12)
        source = row['source']
        _shape(source, ('run_id', 'attempt', 'snapshot', 'command_sha', 'skill_sha'))
        if (not _hex(source['run_id'], 32) or
                any(not _hex(source[k]) for k in ('snapshot', 'command_sha', 'skill_sha'))):
            raise ValueError('invalid procedure source')
        bounded(source['attempt'], 1, 20 + MAX_REFRESHES)


def _proof(item, proof, check, revision, *, failure=False):
    required = ('check', 'snapshot', 'attempt', 'exit_code', 'at', 'claimed_revision', 'recorded_revision', 'coverage', 'owner')
    if item['id'] == 'deliver':
        _shape(proof, (*required, 'head'), ('url', 'observed', 'observation'))
        if not _hex(proof['head'], 40) or not failure and not isinstance(proof.get('url'), str):
            raise ValueError('invalid PR evidence')
    else:
        _shape(proof, (*required, 'duration_ms', 'command_sha', 'output_sha'),
               ('command', 'context', 'failure_signature', *check_quality.FIELDS))
        check_quality.validate(proof, failure=failure)
        if 'failure_signature' in proof and (not failure or not proof['exit_code'] or not _hex(proof['failure_signature'])):
            raise ValueError('invalid failure signature')
        if (not _hex(proof['command_sha']) or not (_hex(proof['output_sha']) or failure and proof['output_sha'] == '')
                or 'context' in proof and proof['context'] != '' and not _hex(proof['context'])):
            raise ValueError('missing check evidence')
        bounded(proof['duration_ms'], 0, 10**12)
        if proof.get('command', '') != '':
            _command(proof['command'])
    bounded(proof['attempt'], 1, item['attempt'])
    identifier(proof['owner'])
    bounded(proof['recorded_revision'], 1, revision)
    bounded(proof['claimed_revision'], 1, proof['recorded_revision'] - 1)
    if proof['coverage'] != coverage(item):
        raise ValueError('invalid proof coverage')
    bounded(proof['at'], 0, 10**12)
    if (not _hex(proof['snapshot']) or proof['check'] not in item['checks'] or type(proof['exit_code']) is not int
            or not failure and (proof['check'] != check or proof['attempt'] != item['attempt'] or proof['exit_code'] != 0)):
        raise ValueError('invalid result')


def evidence(item, revision):
    from honey.rsi import procedures
    for check, proof in item['results'].items():
        _proof(item, proof, check, revision)
    if 'failure' in item:
        _proof(item, item['failure'], None, revision, failure=True)
    if 'effect' in item and item['id'] != 'deliver':
        raise ValueError('unexpected delivery record')
    if 'repeated' in item and (item['repeated'] is not True or 'failure' not in item or item['state'] != 'blocked'):
        raise ValueError('invalid repeated failure')
    if 'reported_change' in item and item['reported_change'] not in procedures.CHANGES:
        raise ValueError('invalid change type')
    if 'recovery_shown' in item and item['recovery_shown'] is not True:
        raise ValueError('invalid recovery state')
    if 'recovery' in item:
        advice = item['recovery']
        _shape(advice, ('lesson', 'reported_change', 'command', 'previously_verified'))
        if not item.get('recovery_shown') or advice['reported_change'] not in procedures.CHANGES:
            raise ValueError('invalid recovery advice')
        identifier(advice['lesson'])
        _command(advice['command'])
        bounded(advice['previously_verified'], 1, 10**12)
    _items(item.get('shown', []), identifier)
    bounded(item.get('eligible', 0), 0, 12)
