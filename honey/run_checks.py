"""Observe real checks outside the workspace lock and invalidate dependent results."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

from honey import checkpoints, local, run_records, runbook, scheduler, tasks, verification
from honey.hashing import sha256
from honey.rsi import procedures, text


def _files(cwd, targets):
    names = subprocess.check_output(
        ['git', '--no-optional-locks', '--literal-pathspecs', 'ls-files', '-z',
         '--cached', '--others', '--exclude-standard', '--', *targets],
        cwd=cwd, stderr=subprocess.DEVNULL)
    return set(os.fsdecode(path) for path in names.split(b'\0') if path)


def _hash_files(cwd, names):
    digest = sha256()
    total = 0
    for name in sorted(names):
        path = os.path.join(cwd, name)
        digest.update(os.fsencode(name) + b'\0')
        if os.path.islink(path):
            raise ValueError('a scoped file is a symlink')
        if not os.path.exists(path):
            digest.update(b'absent\0')
            continue
        if not os.path.isfile(path) or os.path.commonpath([cwd, checkpoints._canonical(path)]) != cwd:
            raise ValueError('expected a regular file inside the workspace')
        current = sha256()
        with open(path, 'rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                total += len(block)
                if total > verification.CONTENT_LIMIT:
                    raise ValueError('scoped inputs exceed 64 MiB. Narrow the step.')
                current.update(block)
        digest.update(b'file\0' + current.digest())
    return digest.hexdigest()


def snapshot(item, cwd, cache=None):
    scheduler.safe_paths(cwd, item)
    targets = tuple(sorted(set(item['writes'] + item['inputs'])))
    full = '.' in targets
    key = ('.',) if full else targets
    if cache is None:
        cache = {}
    if key not in cache:
        if full:
            cache[key] = verification.snapshot(cwd)
        else:
            names = _files(cwd, targets)
            names.update(n for n in targets if not os.path.isdir(os.path.join(cwd, n)))
            cache[key] = _hash_files(cwd, names)
    outputs = _hash_files(cwd, item['outputs'])
    return sha256((cache[key] + outputs).encode()).hexdigest()


def _observed_snapshot(item, cwd, cache=None):
    """An unavailable tree revokes proof, but must not strand the run or its owner."""
    try:
        return snapshot(item, cwd, cache), ''
    except ValueError as exc:
        return None, 'Cannot verify inputs. ' + text.redact(str(exc))
    except (OSError, subprocess.SubprocessError):
        return None, 'Cannot verify inputs. Check the workspace files and Git status.'


def refresh(run, cwd):
    """Apply to a read-only copy for status. Mutations persist this decision with the next write."""
    if run['state'] != 'active':
        return
    scheduler.expire(run)
    done, cache = set(), {}
    for item in run['steps']:
        if item.get('repeated'):
            current, _ = _observed_snapshot(item, cwd, cache)
            if current and current != item['failure']['snapshot']:
                item.pop('repeated')
        if item['state'] in ('waiting', 'blocked', 'stale'):
            continue
        reason, error = '', ''
        if set(item['needs']) - done:
            reason = 'A prerequisite needs fresh evidence'
        elif item['results']:
            current, error = _observed_snapshot(item, cwd, cache)
            if error or any(r['snapshot'] != current for r in item['results'].values()):
                reason = error or 'Inputs changed since verification'
        if reason:
            scheduler.release(item, 'blocked' if error else 'stale', reason)
            item['results'] = {}
        elif item['state'] == 'passed':
            done.add(item['id'])


def _failure_signature(code, output):
    """Match common test-runner summaries without discarding assertion values."""
    output = re.sub(r'\x1b\[[0-9;]*m', '', output.replace('\r\n', '\n'))
    redacted = text.redact(output, 20000)
    redacted = re.sub(r'(?m)^((?:Ran \d+ tests?|[= \d,]+(?:passed|failed|skipped|errors?)\b[^\n]*) in )'
                      r'\d+(?:\.\d+)?s(?=[ =]*$)', r'\1<time>', redacted)
    return sha256((str(code) + '\0' + redacted).encode()).hexdigest()


def _execute(argv, cwd, timeout):
    """Keep stdout available for the CLI's JSON. Persist only a digest of test output."""
    with tempfile.TemporaryFile() as log:
        try:
            code = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return 124, '', 'Check timed out', ''
        except OSError:
            return 127, '', 'Check could not be started', ''
        log.seek(0)
        digest = sha256()
        for block in iter(lambda: log.read(65536), b''):
            digest.update(block)
        if not code:
            return code, digest.hexdigest(), '', ''
        size = log.tell()
        log.seek(max(0, size - 20000))
        tail = log.read().decode('utf-8', 'replace')
        print(text.redact(tail, 20000)[-3000:], file=sys.stderr)
        # Avoid combining failures with a common tail when the log is truncated.
        signature = _failure_signature(code, tail) if size <= 20000 else digest.hexdigest()
        return code, digest.hexdigest(), f'Check failed (exit {code})', signature


def begin(run, item, cwd, check):
    if item['state'] != 'running' or check not in item['checks'] or check in item['results']:
        raise ValueError('choose an outstanding check from the claimed step')
    if item['id'] == 'integrate' and run['delivery']:
        from honey import run_delivery
        run_delivery.pin(run['delivery'], cwd)
    before = snapshot(item, cwd)
    item.update(state='verifying', checking=check)
    runbook.save(run, 'checking', item)
    return before


def record(cwd, run_id, assignment, before, proof, reason):
    """Compare-and-swap the observed result. Retries only update local state, never rerun a tool."""
    coverage = run_records.coverage(assignment)
    observation = dict(step=assignment['id'], owner=assignment['owner'], attempt=assignment['attempt'],
                       started_at=assignment['started_at'], claimed_revision=assignment['claimed_revision'],
                       check=proof['check'], exit_code=proof['exit_code'], snapshot=before, coverage=coverage)
    for _ in range(16):
        run = runbook.read(cwd)
        if not run or run['run_id'] != run_id or run['state'] in ('complete', 'cancelled'):
            raise ValueError('run is no longer active')
        refresh(run, cwd)
        item = scheduler.step(run, assignment['id'])
        if (item.get('claim') != assignment['claim'] or item['state'] != 'verifying'
                or item.get('checking') != proof['check']):
            try:
                runbook.save(run, 'discarded', observation=observation)
            except runbook.Conflict:
                continue
            raise ValueError('check was superseded. Its result was discarded')
        current, error = _observed_snapshot(item, cwd)
        if current != before:
            reason = error or 'Inputs changed during verification'
            proof.pop('failure_signature', None)
        for name in item['outputs']:
            if not os.path.isfile(os.path.join(cwd, name)):
                reason = 'Missing required output ' + name
                break
        proof.update(snapshot=before, attempt=item['attempt'], at=int(time.time()), owner=item['owner'],
                     coverage=coverage, claimed_revision=item['claimed_revision'], recorded_revision=run['revision'] + 1)
        if procedures.disabled_for_host(run['agent']):
            run['learning'] = 'off'
        if run['learning'] == 'off':
            proof.pop('command', None)
        if not reason or proof.get('failure_signature'):
            procedures.observe(run, item, proof, bool(reason), cwd)
        inspected = False
        if item['id'] == 'deliver':
            if not reason:
                item['effect']['state'] = 'verified'
            elif proof.get('observed') and reason == proof['observation']:
                # An inspection is safe to repeat on the same claim. It did not attempt publication.
                item['effect']['state'] = proof['observed']
                item.update(state='running', reason=reason)
                item.pop('checking')
                inspected = True
        if reason and not inspected:
            previous = item.get('failure')
            if (previous and proof.get('failure_signature')
                    and all(previous.get(k) == proof[k] for k in
                            ('check', 'command_sha', 'failure_signature', 'snapshot', 'exit_code'))):
                item['repeated'] = True
            item['failure'] = proof
            scheduler.release(item, 'blocked', reason)
        elif not reason:
            item['results'][proof['check']] = proof
            if set(item['results']) == set(item['checks']):
                scheduler.release(item, 'passed')
            else:
                item.pop('checking')
                item['state'] = 'running'
        try:
            runbook.save(run, 'inspected' if inspected else 'failed' if reason else 'verified', observation=observation)
            return run, bool(reason)
        except runbook.Conflict:
            continue
    raise ValueError('workspace kept changing. Inspect ownership and retry after the current claim expires')


def _session(run, a, cwd):
    """Bind the running command to the same parent task. No saved proof crosses sessions."""
    if not a.task_check:
        if a.session:
            raise ValueError('--session requires --task-check')
        return None
    if scheduler.owner(run, a.claim)['id'] != 'integrate' or not run['origin']:
        raise ValueError('a task check requires an integration step from the origin task')
    a.agent = run['agent']
    sid = local.session_id(a)
    file = local.session_file(a.agent, sid)

    def guard(task):
        if (runbook.task_key(a.agent, sid, task) != run['origin'] or a.task_check not in task['checks']
                or checkpoints._canonical(task['cwd']) != cwd):
            raise ValueError('origin task, constraints or required checks changed')
        latest = runbook.read(cwd)
        if not latest or latest['run_id'] != run['run_id']:
            raise ValueError('origin run changed')
        scheduler.owner(latest, a.claim)

    guard(local.read_session(file).get('task'))
    return file, guard


def _reserve(run, a, cwd):
    # Independent workers each advance the same revision twice. Retry only before running any tool.
    for _ in range(16):
        item = scheduler.owner(run, a.claim)
        if item['id'] == 'deliver':
            raise ValueError('use honey run deliver to verify a pull request')
        try:
            return run, item, begin(run, item, cwd, a.check)
        except runbook.Conflict:
            run = runbook.read(cwd)
            if not run or run['state'] != 'active':
                raise ValueError('run no longer active')
            refresh(run, cwd)
    raise ValueError('workspace kept changing. Retry with a live claim')


def verify(run, a, cwd):
    argv = a.argv
    command = shlex.join(argv)
    if not tasks.check_argv(argv):
        raise ValueError('provide a recognized test, lint, typecheck or diff check after --')
    session = _session(run, a, cwd)
    run, item, before = _reserve(run, a, cwd)
    started = time.monotonic()
    output, reason, signature = '', '', ''

    def execute():
        nonlocal output, reason, signature
        remaining = item['expires'] - time.time()
        if remaining <= 0:
            raise ValueError('claim expired before the check could start')
        code, output, reason, signature = _execute(argv, cwd, min(900, remaining))
        return code

    if session:
        file, guard = session
        try:
            code = verification.run(file, a.task_check, argv, execute=execute, guard=guard)
            if code and not reason:
                reason = 'Session verification or snapshot changed'
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            code, reason, signature = 1, text.redact(str(exc)), ''
    else:
        code = execute()
    proof = dict(check=a.check, exit_code=code, output_sha=output, command_sha=sha256(command.encode()).hexdigest(),
                 duration_ms=round((time.monotonic() - started) * 1000))
    if signature:
        proof['failure_signature'] = signature
    if run['learning'] != 'off':
        proof['command'] = procedures.recipe(argv)
    return record(cwd, run['run_id'], item, before, proof, reason)
