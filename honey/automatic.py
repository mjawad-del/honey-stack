"""Bounded lifecycle use of local workflow features. Never grants permission."""
import contextlib
import json
import os
import re
import stat
import time

from honey import checkpoints, filelock, local, paths, recall, scope, tasks
from honey.hashing import sha256
from honey.rsi import store, text

MAX_SCOPES = 8
MAX_ROTATED = 256
MAX_BYTES = 4 * 1024 * 1024
CLAIM_SECONDS = 15 * 60
BOUNDARIES = {'Stop', 'PreCompact', 'PostCompact', 'Interrupt', 'SessionEnd'}
ENTRY_FIELDS = {'agent', 'session_id', 'task_id', 'scope', 'updated_at', 'event', 'event_count', 'unfinished'}
ADOPTED_FIELDS = ENTRY_FIELDS | {'origin_task', 'generation'}


def _state(ctx):
    value = ctx.state.get('automation')
    if not isinstance(value, dict):
        value = {}
        ctx.state['automation'] = value
    if not isinstance(value.get('errors'), dict):
        value['errors'] = {}
    return value


def enabled(state):
    if state.get('off') or os.environ.get('HONEY_DISABLE') == '1' or os.environ.get('RSI_CHILD') == '1':
        return False
    try:
        config = local.read_object(paths.path('config.json'), 1024 * 1024, no_links=True)
    except FileNotFoundError:
        return True
    settings = config.get('automation', {})
    if not isinstance(settings, dict) or type(settings.get('enabled', True)) is not bool:
        raise ValueError('invalid automation settings')
    return settings.get('enabled', True)


def _attempt(ctx, operation, *args):
    try:
        if not enabled(ctx.state) or ctx.sub:
            return ''
        result = operation(ctx, *args)
        _state(ctx).setdefault('errors', {}).pop(operation.__name__, None)
        ctx.dirty = True
        return result or ''
    except (OSError, ValueError, RecursionError) as exc:
        note = text.redact(str(exc), 200)
        _state(ctx).setdefault('errors', {})[operation.__name__] = note
        ctx.dirty = True
        return 'Honey automatic workflow could not complete ' + operation.__name__.strip('_') + ': ' + note


def _capture(ctx, prompt):
    task = ctx.state.get('task')
    if not isinstance(task, dict):
        return ''
    values = tasks.constraints(task.get('constraints', []))
    seen = {value.casefold() for value in values}
    for value in recall.directives(prompt):
        if value.casefold() not in seen:
            if len(values) == 12:
                task['scope_incomplete'] = True
                raise ValueError('at most 12 task constraints; consolidate the requirements without dropping any')
            values.append(value)
            seen.add(value.casefold())
    if 'scope_revision' in task and values != task.get('constraints', []):
        task['scope_revision'] += 1
        task.pop('latest_attempts', None)
        added = values[len(task.get('constraints', [])):]
        if not all(re.fullmatch(r"(?:do not|don['’]?t|never) (?:push|commit|merge|deploy|publish|ship)[.!]?",
                                v, re.I) for v in added):
            task['evidence'] = {}
            task['calls'] = []
    task['constraints'] = values
    ctx.dirty = True
    info = _state(ctx)
    lines = []
    if (info.get('announced_task') != task.get('id')
            or info.get('announced_revision') != task.get('scope_revision')):
        lines.append(_task_status(task, ctx.state))
        info['announced_task'] = task.get('id')
        info['announced_revision'] = task.get('scope_revision')
    try:
        comparisons = _cached_comparisons(info.get('comparisons', []))
    except ValueError as exc:
        comparisons = []
        info['comparisons'] = []
        info['errors']['cached_reports'] = str(exc)
    generation = json.dumps([comparisons, info.get('reports_limited', False)], sort_keys=True)
    if generation != info.get('announced_reports'):
        if info.get('reports_limited'):
            lines.append('Automatic report discovery was incomplete; no winner was selected.')
        else:
            for result in comparisons[:4]:
                winner = ascii(result['winner']) if result['winner'] is not None else 'none (tie or incomplete checks)'
                lines.append(f"Saved report comparison for {ascii(result['task'])}: {result['reports']} reports; winner {winner}.")
            if comparisons:
                lines.append('Reports declare outcomes; these comparisons do not prove execution or a mode effect.')
        info['announced_reports'] = generation
    if info['errors']:
        lines.append('Automatic workflow diagnostics: ' + '; '.join(text.redact(str(v), 160) for v in info['errors'].values()))
    return '\n'.join(lines)


def on_prompt(ctx, prompt):
    return _attempt(ctx, _capture, prompt)


def _cached_comparisons(values):
    if not isinstance(values, list) or len(values) > 10:
        raise ValueError('invalid cached report comparisons; they will be recomputed at Stop')
    fields = {'task', 'reports', 'winner', 'ties', 'limitations'}
    for row in values:
        if (not isinstance(row, dict) or set(row) != fields or not isinstance(row['task'], str) or
                len(row['task']) > 320 or type(row['reports']) is not int or not 2 <= row['reports'] <= 20 or
                row['winner'] is not None and (not isinstance(row['winner'], str) or len(row['winner']) > 160) or
                not isinstance(row['ties'], list) or len(row['ties']) > 20 or
                not all(isinstance(tie, list) and len(tie) <= 20 and all(isinstance(name, str) and len(name) <= 160 for name in tie)
                        for tie in row['ties']) or not isinstance(row['limitations'], list) or
                len(row['limitations']) > 4 or not all(isinstance(value, str) and len(value) <= 300 for value in row['limitations'])):
            raise ValueError('invalid cached report comparison; it will be recomputed at Stop')
    return values


def _workspace(cwd):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise ValueError('automatic recovery requires an existing absolute workspace')
    canonical = checkpoints._canonical(cwd)
    return canonical, sha256(os.fsencode(canonical)).hexdigest()


def _filename(path, fd, name):
    return name if fd is not None else os.path.join(path, name)


@contextlib.contextmanager
def _storage(key, create):
    with checkpoints._directory(key, create, bucket='workflows') as (path, directory_fd):
        lock = _filename(path, directory_fd, 'workflow.lock')
        try:
            prior = os.stat(lock, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            prior = None
        if prior and (local.linked(prior) or not stat.S_ISREG(prior.st_mode)):
            raise ValueError('unsafe automatic workflow lock')
        flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(lock, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
        except FileExistsError:
            fd = os.open(lock, flags, dir_fd=directory_fd)
        try:
            current = os.fstat(fd)
            if not stat.S_ISREG(current.st_mode) or (prior and not os.path.samestat(prior, current)):
                raise ValueError('automatic workflow lock changed during open')
            deadline = time.monotonic() + 0.5
            while not filelock.try_lock(fd):
                if time.monotonic() >= deadline:
                    raise BlockingIOError('workspace is busy; the next lifecycle event will retry')
                time.sleep(0.01)
            try:
                yield _filename(path, directory_fd, 'recovery.json'), directory_fd
            finally:
                filelock.unlock(fd)
        finally:
            os.close(fd)


def _read(file, fd, key):
    try:
        record = local.read_object(file, MAX_BYTES, no_links=True, dir_fd=fd)
    except FileNotFoundError:
        return [], []
    rotated = record.get('rotated', [])
    if (set(record) - {'rotated'} != {'schema_version', 'workspace', 'scopes'} or
            not isinstance(rotated, list) or len(rotated) > MAX_ROTATED or
            any(not isinstance(v, str) or not re.fullmatch(r'[a-f0-9]{64}', v) for v in rotated) or
            type(record['schema_version']) is not int or record['schema_version'] != 1 or
            record['workspace'] != key or not isinstance(record['scopes'], list) or
            len(record['scopes']) > MAX_SCOPES):
        raise ValueError('invalid automatic recovery record')
    return _validate_rows(record['scopes']), rotated


def _owner_key(row):
    """Only an owner displaced by rotation gets a receipt. A transfer issues none."""
    fields = ('agent', 'session_id', 'task_id', 'origin_task', 'generation')
    return sha256(json.dumps([row.get(k) for k in fields]).encode()).hexdigest()


def owns(state):
    """Check the last atomically published owner without taking a second lock or creating storage."""
    task, info = state['task'], state['automation']
    try:
        _, key = _workspace(task.get('cwd'))
        with checkpoints._directory(key, False, bucket='workflows') as (path, fd):
            rows, rotated = _read(_filename(path, fd, 'recovery.json'), fd, key)
    except (OSError, ValueError, RecursionError):
        return False
    adopted = info.get('resumed_task') == task['id']
    identity = dict(agent=state.get('agent'), session_id=info.get('owner_session'), task_id=task['id'])
    if adopted:
        identity.update(origin_task=info.get('origin_task'), generation=info.get('generation'))
    if _owner_key(identity) in rotated:
        return True
    return any(row['task_id'] == task['id'] and row['agent'] == state.get('agent', row['agent'])
               and row['session_id'] == info.get('owner_session', row['session_id'])
               and (not adopted or row.get('generation') == info.get('generation')
                    and row.get('origin_task') == info.get('origin_task')) for row in rows)


def _validate_rows(rows):
    owners, origins = set(), set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) not in (ENTRY_FIELDS, ADOPTED_FIELDS) or row['agent'] not in ('claude', 'codex') or
                not isinstance(row['session_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', row['session_id']) or
                not isinstance(row['task_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', row['task_id']) or
                type(row['updated_at']) not in (float, int) or not 0 <= row['updated_at'] <= 10 ** 12 or
                type(row['event_count']) is not int or not 0 <= row['event_count'] <= 10 ** 9 or
                row['event'] not in tuple(BOUNDARIES) + ('UserPromptSubmit',) or type(row['unfinished']) is not bool):
            raise ValueError('invalid automatic recovery scope metadata')
        if ('origin_task' in row and
                (not isinstance(row['origin_task'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', row['origin_task'])
                 or type(row['generation']) is not int or not 1 <= row['generation'] <= 10 ** 9)):
            raise ValueError('invalid automatic recovery ownership')
        row['scope'] = scope.validate(row['scope'])
        owner = row['agent'], row['session_id']
        origin = row['agent'], row.get('origin_task', row['task_id'])
        if owner in owners or origin in origins:
            raise ValueError('duplicate automatic recovery session')
        owners.add(owner)
        origins.add(origin)
    return rows


def _recent_activity(source):
    if not source:
        return False
    observed = source.get('health')
    last = observed.get('last_seen') if isinstance(observed, dict) else None
    return type(last) not in (int, float) or not 0 <= last <= time.time() - CLAIM_SECONDS


def _live_claim(row):
    return (row['event'] == 'UserPromptSubmit' and
            (time.time() - row['updated_at'] < CLAIM_SECONDS or
             _recent_activity(local.read_session(local.session_file(row['agent'], row['session_id'])))))


def _write(file, fd, key, rows, rotated):
    _validate_rows(rows)
    active = {_owner_key(row) for row in rows}
    rotated = [key for key in rotated if key not in active]
    if len(rows) > MAX_SCOPES:
        # Only a new boundary save can grow the list. Keep the newly appended row
        # and refuse to displace a destination still committing its recovery.
        evictable = [row for row in rows[:-1] if not _live_claim(row)]
        if not evictable:
            raise ValueError('all recovery slots have active transfers; retry at the next boundary')
        oldest = min(evictable, key=lambda row: (row['updated_at'], row['task_id']))
        rotated.append(_owner_key(oldest))
        rows.remove(oldest)
    rows = sorted(rows, key=lambda row: (row['updated_at'], row['task_id']))
    record = {'schema_version': 1, 'workspace': key, 'scopes': rows}
    if rotated:
        record['rotated'] = rotated[-MAX_ROTATED:]
    store.write_json(file, record, dir_fd=fd)


def _contract(task, cwd):
    contract = scope.from_task(task)
    contract['targets'] = [checkpoints._unpack_target(checkpoints._portable_target(t, task['cwd']), cwd)
                           for t in contract['targets']]
    return contract


def _entry(ctx, task, cwd):
    return {'agent': ctx.agent, 'session_id': ctx.sid, 'task_id': task['id'], 'scope': _contract(task, cwd),
            'updated_at': time.time(), 'event': ctx.event,
            'event_count': ctx.state.get('health', {}).get('received_events', 0),
            'unfinished': bool(tasks.missing(ctx.state))}


def _save(ctx):
    task = ctx.state.get('task')
    if not isinstance(task, dict) or task.get('mode') not in ('execute', 'inspect'):
        return ''
    cwd, key = _workspace(task.get('cwd'))
    local.session_file(ctx.agent, ctx.sid)
    row = _entry(ctx, task, cwd)
    info = _state(ctx)
    if info.get('resumed_task') == row['task_id'] and 'generation' in info:
        row.update(origin_task=info.get('origin_task'), generation=info['generation'])
    with _storage(key, True) as (file, fd):
        rows, rotated = _read(file, fd, key)
        origin = row.get('origin_task', row['task_id'])
        owner = next((old for old in rows if old['agent'] == ctx.agent and
                      old.get('origin_task', old['task_id']) == origin), None)
        if owner or 'generation' in row or info.get('saved_task') == row['task_id']:
            if (_owner_key(row) != _owner_key(owner) if owner else _owner_key(row) not in rotated):
                # A failed destination save can still release this claim. Recheck on every read.
                task['evidence'] = {}
                raise ValueError('Recovery ownership changed. This session cannot overwrite the current owner.')
        rows = [old for old in rows if (old['agent'], old['session_id']) != (ctx.agent, ctx.sid)]
        _write(file, fd, key, rows + [row], rotated)
    info.update(saved_task=task['id'], owner_session=ctx.sid, saved_at=row['updated_at'],
                workspace=local.display_path(cwd), handoff=scope.markdown(scope.handoff(ctx.state)))
    return ''


def save(ctx):
    return _attempt(ctx, _save)


def _eligible(rows, ctx, cwd):
    candidates = []
    for row in rows:
        if (row['agent'] != ctx.agent or row['session_id'] == ctx.sid
                or not row['unfinished'] or row['scope']['mode'] != 'execute'):
            continue
        contract = _available_scope(row, cwd)
        if contract is not None:
            candidates.append((row, contract))
    return candidates


def _recover(ctx, prompt):
    from honey import intent
    if ctx.state.get('task') is not None or not intent.CONTINUE.fullmatch(prompt):
        return ''
    cwd, key = _workspace(ctx.payload.get('cwd'))
    local.session_file(ctx.agent, ctx.sid)
    try:
        with _storage(key, False) as (file, fd):
            rows, rotated = _read(file, fd, key)
            candidates = _eligible(rows, ctx, cwd)
            if len(candidates) != 1:
                _state(ctx)['recovery'] = 'ambiguous' if candidates else 'none'
                return ('Multiple unfinished tasks match this workspace; no scope was restored. '
                        'Resolve which task the user means before resuming.') if candidates else ''
            old, contract = candidates[0]
            restored = {'turn': ctx.state.get('turn', 0)}
            task = tasks.create(restored, contract['request'], contract['mode'], contract['operation'], cwd,
                                contract['targets'], contract['checks'], read_only=contract['read_only'],
                                task_constraints=contract['constraints'], contract=contract)
            # Transfer the same bounded scope under the workspace lock, before a second
            # session can select it. A missing destination is recoverable after expiry.
            claim = dict(old, session_id=ctx.sid, task_id=task['id'], scope=contract, updated_at=time.time(),
                         event='UserPromptSubmit', event_count=ctx.state.get('health', {}).get('received_events', 0),
                         origin_task=old.get('origin_task', old['task_id']), generation=old.get('generation', 0) + 1)
            rows[rows.index(old)] = claim
            _write(file, fd, key, rows, rotated)
            ctx.claim_undo = (key, old, claim)
            ctx.state['task'] = task
    except FileNotFoundError:
        _state(ctx)['recovery'] = 'none'
        return ''
    _state(ctx).update(recovery='resumed', source_session=old['session_id'], source_task=old['task_id'],
                       origin_task=claim['origin_task'], generation=claim['generation'], resumed_task=task['id'],
                       owner_session=ctx.sid)
    return ('Recovered unfinished task scope automatically. Rerun all required checks; saved scope grants no '
            'permissions and no old proof was restored.\n' + recall.block(ctx.state))


def recover(ctx, prompt):
    prior = ctx.state.get('task')
    message = _attempt(ctx, _recover, prompt)
    return ctx.state.get('task') is not prior, message


def release_failed_claim(ctx):
    """Undo only our claim, never a replacement owner or a newer source task."""
    key, previous, claim = ctx.claim_undo
    with _storage(key, False) as (file, fd):
        rows, rotated = _read(file, fd, key)
        if claim in rows and not any((row['agent'], row['session_id']) == (previous['agent'], previous['session_id'])
                                     for row in rows):
            rows[rows.index(claim)] = previous
            _write(file, fd, key, rows, rotated)


def _available_scope(row, cwd):
    """An old boundary save cannot supersede newer, active or read-only source scope."""
    claimed = row['event'] == 'UserPromptSubmit'
    if claimed and ('generation' not in row or time.time() - row['updated_at'] < CLAIM_SECONDS):
        return None
    source = local.read_session(local.session_file(row['agent'], row['session_id']))
    if not source:  # session files can expire; the validated durable scope remains usable
        return row['scope']
    if source.get('off'):
        return None
    task = source.get('task')
    observed = source.get('health')
    if claimed:
        if _recent_activity(source):
            return None
        if task is None:
            return row['scope']  # Crash after claiming, before writing the destination session.
    if (not isinstance(task, dict) or task.get('id') != row['task_id'] or
            _workspace(task.get('cwd'))[0] != cwd or task.get('mode') != 'execute'):
        return None
    if not isinstance(observed, dict) or type(observed.get('received_events')) is not int:
        return None
    pending = tasks.missing(source)
    if not pending or 'recovery-ownership-lost' in pending:
        return None
    contract = _contract(task, cwd)
    if claimed:
        # A crashed owner may have added targets or restrictions before its first boundary save.
        if all(contract.get(k) == row['scope'].get(k)
               for k in (scope.FIELDS | scope.TRACKING) - {'targets', 'constraints', 'scope_revision'}):
            return contract
    elif contract == row['scope'] and (observed['received_events'] <= row['event_count']
                                      or observed.get('last_event') in BOUNDARIES):
        return contract
    return None


def _compact(ctx):
    return recall.block(ctx.state)


def compact(ctx):
    return _attempt(ctx, _compact)


def _task_status(task, state):
    pending = tasks.missing(state)
    request = text.redact(task.get('request') or 'Unnamed task', 160)
    return 'Task scope (' + str(task.get('mode')) + '): ' + ascii(request) + '. Missing checks: ' + (', '.join(pending) if pending else 'none observed') + '.'


def _pending_recovery_hint(ctx):
    """Read-only hint at SessionStart when exactly one unfinished workspace task can be resumed."""
    if ctx.state.get('task') is not None:
        return ''
    cwd = ctx.payload.get('cwd')
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return ''
    try:
        canonical, key = _workspace(cwd)
        local.session_file(ctx.agent, ctx.sid)
        with _storage(key, False) as (file, fd):
            rows, _ = _read(file, fd, key)
            candidates = _eligible(rows, ctx, canonical)
    except (FileNotFoundError, OSError, ValueError):
        return ''
    if len(candidates) != 1:
        return ''
    _, scope_row = candidates[0]
    request = text.redact(scope_row.get('request') or 'Unnamed task', 90)
    checks = ', '.join(scope_row.get('checks') or ['verification'])
    return f"Saved unfinished task: {ascii(request)} (checks: {checks}). Say \"continue\" to resume its scope."


def _start(ctx):
    from honey import status
    result = status.report(ctx.agent, ctx.sid, state=ctx.state)
    observed = result['health']
    info = _state(ctx)
    info['enabled'] = True
    lines = [f"Automatic workflow on · hooks {observed['delivery']} · coverage {observed['coverage']['status']}."]
    task = ctx.state.get('task')
    if isinstance(task, dict):
        lines.append(_task_status(task, ctx.state))
    else:
        hint = _pending_recovery_hint(ctx)
        if hint:
            lines.append(hint)
    opaque_unsupported = any(not name.startswith('mcp__')
                             for name in observed['coverage'].get('unsupported_tools') or [])
    if result['session_state'] == 'invalid' or (observed['coverage']['status'] == 'partial' and opaque_unsupported):
        lines.append('Inspect Honey diagnostics before relying on automatic scope or checks.')
    return '\n'.join(lines)


def start(ctx):
    return _attempt(ctx, _start)


def _report_directories(cwd):
    """Only conventional report locations, one level below evals; never follow links."""
    names = ['reports', os.path.join('evals', 'reports'), os.path.join('.honey', 'experiments')]
    limited = False
    evals = os.path.join(cwd, 'evals')
    if os.path.lexists(evals):
        info = os.lstat(evals)
        if local.linked(info):
            limited = True
        elif stat.S_ISDIR(info.st_mode):
            with os.scandir(evals) as entries:
                for number, entry in enumerate(entries):
                    if number >= 32:
                        limited = True
                        break
                    if entry.is_symlink():
                        limited = True
                    elif entry.name != 'reports' and entry.is_dir(follow_symlinks=False):
                        names.append(os.path.join('evals', entry.name, 'reports'))
    directories = []
    for name in names:
        directory = cwd
        for part in name.split(os.sep):
            directory = os.path.join(directory, part)
            try:
                info = os.lstat(directory)
            except FileNotFoundError:
                break
            if local.linked(info) or not stat.S_ISDIR(info.st_mode):
                limited = True
                break
        else:
            directories.append(directory)
    return directories, limited


def _compare(ctx):
    from honey import experiment
    info = _state(ctx)
    info.update(comparisons=[], reports_limited=False)
    task = ctx.state.get('task')
    cwd, _ = _workspace(task.get('cwd') if isinstance(task, dict) else ctx.payload.get('cwd'))
    directories, limited = _report_directories(cwd)
    if not directories and not limited:
        return ''
    files = []
    for directory in directories:
        with os.scandir(directory) as entries:
            for number, entry in enumerate(entries):
                if number >= 100:
                    limited = True
                    break
                if not entry.name.endswith('.json'):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    limited = True
                    continue
                files.append(entry.path)
                if len(files) > 20:
                    limited = True
                    break
        if limited:
            break
    groups = {}
    if not limited:
        for file in files:
            data = local.read_object(file, experiment.MAX_BYTES, no_links=True)
            if experiment.paired(data) or not {'schema_version', 'checks', 'model', 'task', 'baseline'} <= set(data):
                continue
            condition, _ = experiment.validate(data)
            key = condition[:3] + (tuple(sorted(condition[3])),)
            groups.setdefault(key, []).append((file, data))
        results = []
        for group in groups.values():
            if len(group) < 2:
                continue
            result = experiment.compare_data(group)
            results.append({'task': text.redact(result['task'], 160), 'reports': len(group),
                            'winner': text.redact(result['winner'], 80) if result['winner'] is not None else None,
                            'ties': [[text.redact(name, 80) for name in tie] for tie in result['ties']],
                            'limitations': result['limitations']})
        info['comparisons'] = results
        info['errors'].pop('cached_reports', None)
    info['reports_limited'] = limited
    return ''


def compare(ctx):
    return _attempt(ctx, _compare)
