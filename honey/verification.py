"""Run a real check and bind its result to a Git working-tree snapshot."""
from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import sys
import tempfile
import time

from honey import check_quality, filelock
from honey.rsi import store, text


CONTENT_LIMIT = 64 * 1024 * 1024  # beyond this, files are tracked by size and timestamps only


def _status_paths(status: bytes) -> list:
    """Worktree-side paths from `git status --porcelain=v2 -z` (changed, renamed, unmerged, untracked)."""
    paths, entries, i = [], status.split(b'\0'), 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if entry[:2] == b'1 ':
            paths.append(entry.split(b' ', 8)[8])
        elif entry[:2] == b'2 ':
            paths.append(entry.split(b' ', 9)[9])
            i += 1  # the original path of the rename/copy follows as its own entry
        elif entry[:2] == b'u ':
            paths.append(entry.split(b' ', 10)[10])
        elif entry[:2] == b'? ':
            paths.append(entry[2:])
    return paths


def snapshot(cwd):
    """Digest of the Git working tree that contains cwd (worktrees and subfolders included).

    HEAD, the index and Git status pin clean file contents. Git can ignore chmod, so include the
    effective type and permissions even on clean files. Only files Git reports as changed or
    untracked are hashed here. git's stat cache includes ctime, which writes always move, so it is the
    same check `git status` makes. Read-only: --no-optional-locks keeps git from refreshing .git/index.
    Windows ctime is creation time (writes don't move it), so there every tracked and untracked file is hashed.
    Symlinks are hashed by their target path, not followed. Past CONTENT_LIMIT bytes of changed files,
    files contribute metadata (size, mtime, ctime) instead of content.
    """
    def git(where, *args):
        return subprocess.run(['git', '--no-optional-locks', '-C', where, *args], capture_output=True, check=True).stdout
    root = os.path.realpath(os.fsdecode(git(cwd, 'rev-parse', '--show-toplevel')).strip())
    status = git(root, 'status', '--porcelain=v2', '-z', '--untracked-files=all', '--ignore-submodules=none')
    index = git(root, 'ls-files', '--stage', '-z')
    digest = hashlib.sha256(git(root, 'rev-parse', 'HEAD') + index + status)
    total = 0
    if os.name == 'nt':
        names = set(git(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z').split(b'\0')) - {b''}
    else:
        names = set(_status_paths(status))
        for entry in index.split(b'\0'):
            name = entry.partition(b'\t')[2]
            if name and name not in names:
                try:
                    mode = os.lstat(os.path.join(root, os.fsdecode(name))).st_mode
                except FileNotFoundError:
                    mode = 0  # e.g. sparse checkout
                digest.update(mode.to_bytes(4, 'big'))
    for name in sorted(names):
        path = os.path.join(root, os.fsdecode(name))
        digest.update(name + b'\0')
        if os.path.islink(path):
            digest.update(b'link:' + os.fsencode(os.readlink(path)) + b'\0')
            continue
        if not os.path.isfile(path):
            digest.update(b'deleted\0')
            continue
        stat = os.stat(path)
        digest.update(f'{stat.st_mode}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}'.encode() + b'\0')
        total += stat.st_size
        if total > CONTENT_LIMIT:
            continue
        with open(path, 'rb') as stream:
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
        digest.update(b'\0')
    return digest.hexdigest()


def valid(task, proof):
    if (proof.get('source') != 'runner' or proof.get('success') is not True or not check_quality.reusable(proof)
            or type(proof.get('mutation')) is not int or type(task.get('source_mutation', 0)) is not int
            or proof['mutation'] < task.get('source_mutation', 0)):
        return False
    try:
        return proof.get('snapshot') == snapshot(task['cwd'])
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _wait(argv, cwd, log, deadline, lease):
    def remaining():
        seconds = lease() if lease else float('inf')
        left = min(seconds, deadline - time.monotonic())
        if left <= 0:
            raise subprocess.TimeoutExpired(argv, 900)
        return min(1, left) if lease else left

    remaining()
    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL if lease else None,
                          stdout=log, stderr=subprocess.STDOUT) as child:
        try:
            while True:
                timeout = remaining()
                try:
                    return child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    continue  # Reread this assignment, including any renewal, before waiting again.
        finally:
            if child.poll() is None:
                child.kill()


def unavailable(code=1):
    return dict(exit_code=code, output_sha='', **check_quality.observe('command', code, ()))


def observe(argv, cwd, *, deadline, lease=None):
    """Observe one invocation. Keep only a hash and summary in proof, even for huge logs."""
    kind = check_quality.kind(argv, cwd)
    with tempfile.TemporaryFile() as log:
        try:
            code = _wait(argv, cwd, log, deadline, lease)
        except subprocess.TimeoutExpired:
            return unavailable(124), 'Check timed out', '', False
        except OSError:
            return unavailable(127), 'Check could not be started', '', False
        log.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: log.read(65536), b''):
            digest.update(block)
            if not lease:
                if hasattr(sys.stdout, 'buffer'):
                    sys.stdout.buffer.write(block)
                else:
                    sys.stdout.write(block.decode('utf-8', 'replace'))
        size = log.tell()
        log.seek(0)
        lines = (line.decode('utf-8', 'replace') for line in iter(lambda: log.readline(65536), b''))
        proof = dict(exit_code=code, output_sha=digest.hexdigest(), **check_quality.observe(kind, code, lines))
        reason = f'Check failed (exit {code})' if code else ''
        if proof['quality'] == 'no-tests':
            reason = 'No tests ran. Use a test runner or an executable assertion.'
        elif proof['quality'] == 'failed-tests':
            reason = 'Tests reported failure despite a successful command exit'
        log.seek(max(0, size - 20000))
        return proof, reason, log.read(20000).decode('utf-8', 'replace'), size > 20000


def run(file, check, argv, *, execute=None, guard=None):
    from honey import tasks
    if not tasks.check_argv(argv):
        raise ValueError('task run requires a recognized test, lint, typecheck or diff-check command')
    with filelock.exclusive(file + '.verification.lock'):
        with store.session_lock(file):
            state = store.read_json(file, {}) or {}
            task = state.get('task') or {}
            if task.get('mode') != 'execute' or check not in task.get('checks', []):
                raise ValueError('Choose a required check from an execution task')
            if tasks.ownership_lost(state):
                raise ValueError('Recovery ownership changed. Verify in the current session.')
            if guard:
                guard(task)
            before = snapshot(task['cwd'])
            ident = task['id']
            command = shlex.join(argv)
            fingerprint = hashlib.sha256(command.encode()).hexdigest()
            attempt = 'run-' + str(time.time_ns())
            generation = task['mutation']
            tasks.begin_attempt(task, fingerprint, attempt)
            tasks._outcome(task, fingerprint, 'unknown')
            store.write_json(file, state)
        started = time.monotonic()
        if execute:
            observed, reason = execute()
        else:
            observed, reason, _, _ = observe(argv, task['cwd'], deadline=started + 900)
        with store.session_lock(file):
            state = store.read_json(file, {}) or {}
            task = state.get('task') or {}
            if task.get('id') != ident or tasks.ownership_lost(state):
                raise ValueError('Task changed while verification was running; result not applied')
            if task.get('latest_attempts', {}).get(fingerprint) != attempt:
                raise ValueError('Verification was superseded by a later attempt; result not applied')
            success = (not reason and check_quality.reusable(observed)
                       and generation >= task.get('source_mutation', 0) and before == snapshot(task['cwd']))
            if guard:
                guard(task)
            proof = {'id': attempt, 'source': 'runner', 'snapshot': before,
                     'success': success, **observed, 'mutation': task['mutation'], 'fingerprint': fingerprint,
                     'command': text.redact(command, 160), 'cwd': task['cwd'],
                     'duration_ms': round((time.monotonic() - started) * 1000)}
            tasks._outcome(task, fingerprint, 'passed' if success else 'failed')
            task['calls'] = (task.get('calls', []) + [proof])[-40:]
            if success:
                task['evidence'][check] = proof
            store.write_json(file, state)
            if not execute:
                if reason:
                    print(reason)
                print(('Verification passed: ' if success else 'Verification failed or source changed: ') + proof['id'])
            return 0 if success else 1
