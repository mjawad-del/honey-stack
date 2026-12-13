"""Project-local recipes from finished runs. Suggestions are display data, never executable input."""
from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import time
from pathlib import Path

from honey import local
from honey.hashing import sha256
from honey.rsi import revisions, text

CHANGES = ('fix-implementation', 'fix-test', 'restore-dependency', 'update-configuration', 'refresh-fixtures')
FOLLOWUPS = ('reopened', 'corrected', 'reverted')
COMMAND_LIMIT = 600
ADVICE_TTL = 90 * 86400
CONFIG = ('package.json', 'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'bun.lock', 'pyproject.toml',
          'requirements.txt', 'uv.lock', 'pytest.ini', 'setup.cfg', 'tox.ini', 'Makefile', 'Cargo.toml', 'go.mod')
# Only explicit test selectors and a bounded job count are allowed on the repository runner.
SIMPLE = re.compile(r'(?:python3 (?:tests/run\.py(?: -j [1-9][0-9]?)?(?: [a-z][a-z0-9_]{0,59}){0,12}'
                    r'|tests/[\w/-]+\.py|-m (?:unittest|pytest|mypy|ruff check))'
                    r'|(?:npm|pnpm|bun|yarn) (?:run )?(?:test|lint|check|typecheck|build)'
                    r'|git diff --check|go (?:test|vet) \./\.\.\.|cargo (?:test|check|clippy)'
                    r'|make (?:test|check|lint)|pytest|vitest|ruff check)')


def disabled(state):
    return (state.get('rsi_off') or state.get('off') or state.get('holdout')
            or os.environ.get('HONEY_DISABLE') == '1' or os.environ.get('RSI_CHILD') == '1')


def disabled_for_host(agent):
    sid = os.environ.get('CODEX_THREAD_ID' if agent == 'codex' else 'CLAUDE_SESSION_ID')
    try:
        return disabled(local.read_session(local.session_file(agent, sid)) if sid else {})
    except (OSError, ValueError):
        return True


def recipe(argv):
    exe = os.path.basename(argv[0]).removesuffix('.exe')
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', exe):
        exe = 'python3'
    words = [exe, *argv[1:]]
    command = ' '.join(words)
    if len(command) > COMMAND_LIMIT or command.split() != words or not SIMPLE.fullmatch(command):
        return ''
    return command if text.redact(command, COMMAND_LIMIT) == command else ''


def _hash(*parts):
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def workflow(cwd, steps, goal, constraints, exclusions, delivery):
    config = _sources(cwd, '')
    # Do not pool observations when the project configuration cannot be fingerprinted.
    if config is None:
        config = time.time_ns()
    return _hash([(s['id'], s['needs'], s['checks'], s['writes'], s['inputs'], s['outputs'],
                   s['skill'], s['routing']['skill_sha']) for s in steps],
                 sorted(text.stem_tokens(goal)), constraints, exclusions, config,
                 (delivery['base'], delivery['draft']) if delivery else None)


def parallelism(run):
    """Use matched local observations as advice, never to raise the explicit worker limit."""
    limit = run['workers']
    rows = [r for r in run['history'] if r['workflow'] == run['workflow'] and r['agent'] == run['agent']
            and r.get('mode') == 'advisory' and not r.get('followup')]
    single = [r for r in rows if r['workers'] == 1]
    parallel = [r for r in rows if r['workers'] > 1]
    reason = 'insufficient'
    if run['learning'] != 'advisory':
        return dict(recommended=limit, evidence=run['learning'])
    if min(len(single), len(parallel)) >= 3:
        def median(values):
            return statistics.median(r['duration_s'] for r in values)
        if (statistics.mean(r['first_pass'] for r in parallel) < statistics.mean(r['first_pass'] for r in single)
                or statistics.mean(r['rework'] for r in parallel) > statistics.mean(r['rework'] for r in single)):
            limit, reason = 1, 'more_rework'
        elif median(parallel) < median(single):
            limit, reason = min(limit, max(r['workers'] for r in parallel)), 'faster_without_more_rework'
        else:
            limit, reason = 1, 'no_measured_gain'
    return dict(recommended=limit, evidence=reason, single=len(single), parallel=len(parallel))


def _test_files(cwd, command):
    if not command.startswith('python3 tests/'):
        return set()
    words = command.split()
    files = {words[1]}
    if words[1] != 'tests/run.py' or len(words) == 2:
        return files
    root = Path(cwd, 'tests')
    if root.is_symlink() or root.resolve() != root:
        return None
    for name in words[4:] if words[2] == '-j' else words[2:]:
        found = False
        for path in root.glob('test_' + name.removeprefix('test_') + '*.py'):
            found = True
            files.add('tests/' + path.name)
            if len(files) > 33:
                return None
        if not found:
            return None
    return files


def _sources(cwd, command):
    """Skip advice when its inputs are missing, linked or too large to check cheaply."""
    sources = {}
    total = 0
    try:
        files = _test_files(cwd, command)
        if files is None:
            return None
        for name in (*CONFIG, *sorted(files)):
            path = Path(cwd, name)
            if not path.exists() and not path.is_symlink() and name in CONFIG:
                continue
            if path.is_symlink() or path.resolve() != path or not path.is_file():
                return None
            size = path.stat().st_size
            total += size
            if size > 2 * 1024 * 1024 or total > 8 * 1024 * 1024:
                return None
            sources[name] = sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError):
        return None
    return sources


def _context(cwd, run, item, command):
    """Do not import unrelated projects' habits or carry a check across a config change."""
    if not shutil.which(command.split()[0]):
        return ''
    sources = _sources(cwd, command)
    if sources is None:
        return ''
    version = revisions.skill_sha(item['skill'])
    if not version or version != item['routing']['skill_sha']:
        return ''
    # Specifically scoped steps can share a procedure. Generic steps also need the same subject.
    subject = sorted(text.stem_tokens(run['goal'])) if '.' in item['writes'] + item['inputs'] else []
    # A pre-quality procedure cannot establish that its test actually ran.
    return _hash('procedure-v2', run['agent'], item['id'], version, item['writes'], item['inputs'], item['outputs'],
                 item['needs'], item['checks'], subject, run['constraints'], run['exclusions'], sources)


def _current_recovery(row):
    # Old journals cannot distinguish the run that repaired a failure from a later clean pass.
    source = row.get('recovery_source')
    return bool(source and source.get('run_id') and 0 <= time.time() - source['at'] <= ADVICE_TTL)


def expire_recoveries(run):
    """A blocked step may still have a cached tip after a restart or upgrade."""
    current = {row['id']: row for row in run['lessons']
               if row['state'] == 'active' and _current_recovery(row)}
    for item in run['steps']:
        tip = item.get('recovery')
        if tip:
            row = current.get(tip['lesson'])
            if (not row or row['step'] != item['id'] or row['command'] != tip['command']
                    or row.get('reported_change') != tip['reported_change']):
                item.pop('recovery')


def suggestions(run, item, cwd):
    if run['learning'] == 'off' or item['id'] == 'deliver':
        return []
    chosen = {}
    for row in reversed(run['lessons']):
        if (row['state'] != 'active' or row['step'] != item['id'] or row['agent'] != run['agent']
                or row['check'] not in item['checks'] or row['check'] in item['results']
                or row['check'] in chosen or not 0 <= time.time() - row['last'] <= ADVICE_TTL):
            continue
        if row['context'] and row['context'] == _context(cwd, run, item, row['command']):
            suggestion = {k: row[k] for k in ('id', 'command', 'check', 'successes')}
            suggestion['recoveries'] = row['recoveries'] if _current_recovery(row) else 0
            chosen[row['check']] = suggestion
    return list(chosen.values())


def advise(run, item, cwd, *, claim=False):
    eligible = suggestions(run, item, cwd)
    visible = eligible if run['learning'] == 'advisory' else []
    if claim:
        item['shown'] = [r['id'] for r in visible]
        item['eligible'] = len(eligible)
        for lesson in run['lessons']:
            if lesson['id'] in item['shown']:
                lesson['shown'] += 1
    return dict(suggestions=visible, eligible_lessons=len(eligible))


def observe(run, item, proof, failed, cwd):
    if run['learning'] != 'advisory' or not proof.get('command') or proof.get('learnable') is False:
        return
    proof['context'] = _context(cwd, run, item, proof['command'])
    for lesson in run['lessons']:
        if (lesson['id'] in item.get('shown', []) and lesson['context'] == proof['context']
                and lesson['check'] == proof['check'] and lesson['command'] == proof['command']):
            lesson['used'] += 1
            if failed:
                lesson['failures'] += 1
                if (_current_recovery(lesson) and lesson.get('reported_change')
                        and lesson.get('failure_signature') == proof.get('failure_signature')
                        and not item.get('recovery_shown') and lesson['state'] == 'active'):
                    item['recovery_shown'] = True
                    item['recovery'] = dict(lesson=lesson['id'], reported_change=lesson['reported_change'],
                                            command=lesson['command'], previously_verified=lesson['recoveries'])
                else:
                    lesson['state'] = 'retired'


def _remember(run, item, proof):
    context = proof.get('context')
    if not context or proof.get('learnable') is False:
        return
    key = 'p-' + _hash(context, proof['check'], proof['command'])[:16]
    rows = run['lessons']
    row = next((v for v in rows if v['id'] == key), None)
    if not row:
        row = dict(id=key, context=context, agent=run['agent'], step=item['id'], skill=item['skill'],
                   check=proof['check'], command=proof['command'], state='active',
                   shown=0, used=0, successes=0, recoveries=0, failures=0, helpful=0)
        rows.append(row)
    if row['state'] == 'active':
        row['last'] = int(time.time())
        row['successes'] += 1
        failure = item.get('failure') or {}
        if (failure.get('learnable') is not False and failure.get('check') == proof['check']
                and failure.get('exit_code') != 0
                and failure.get('command_sha') == proof.get('command_sha')
                and failure.get('snapshot') != proof['snapshot'] and failure.get('failure_signature')):
            # Only the latest matching repair has attributable evidence.
            row['recovery_source'] = dict(run_id=run['run_id'], at=row['last'])
            row['recoveries'] = 1
            row['failure_signature'] = failure['failure_signature']
            row.pop('reported_change', None)
            if item.get('reported_change'):
                row['reported_change'] = item['reported_change']
        row['source'] = dict(run_id=run['run_id'], attempt=item['attempt'], snapshot=proof['snapshot'],
                             command_sha=proof['command_sha'], skill_sha=item['routing']['skill_sha'])


def finish(run):
    if run['learning'] == 'off':
        return
    if run['learning'] == 'advisory':
        for item in run['steps']:
            for proof in item['results'].values():
                _remember(run, item, proof)
        run['lessons'] = sorted(run['lessons'], key=lambda x: x['last'])[-80:]
    retries = sum(max(0, item['attempt'] - item.get('refreshes', 0) - 1) for item in run['steps'])
    outcome = dict(agent=run['agent'], run_id=run['run_id'], workflow=run['workflow'],
                   first_pass=retries == 0, rework=retries,
                   workers=run['peak_workers'], duration_s=max(0, int(time.time()) - run['created']),
                   mode=run['learning'], eligible=sum(s.get('eligible', 0) for s in run['steps']))
    run['history'] = (run['history'] + [outcome])[-60:]


def _withdraw_recovery(run, row):
    for field in ('recovery_source', 'reported_change', 'failure_signature'):
        row.pop(field, None)
    row['recoveries'] = 0
    for item in run['steps']:
        if (item.get('recovery') or {}).get('lesson') == row['id']:
            item.pop('recovery')


def _retire(run, row):
    row['state'] = 'retired'
    _withdraw_recovery(run, row)


def feedback(run, args):
    if getattr(args, 'run_id', None):
        history = next((r for r in run['history'] if r['run_id'] == args.run_id), None)
        if not history or args.outcome not in FOLLOWUPS:
            raise ValueError('select a retained run and a reopened, corrected or reverted outcome')
        history['followup'] = args.outcome
        # A correction does not establish which step caused it. Withdraw advice supported by
        # that run, without recording a failed test or touching independently verified advice.
        for row in run['lessons']:
            if row['source']['run_id'] == args.run_id:
                _retire(run, row)
            elif (row.get('recovery_source') or {}).get('run_id') == args.run_id:
                _withdraw_recovery(run, row)
        return
    row = next((r for r in run['lessons'] if r['id'] == args.lesson), None)
    if not row:
        raise ValueError('unknown lesson in this workspace')
    if args.action == 'forget':
        _retire(run, row)
        run['lessons'].remove(row)
        for item in run['steps']:
            if args.lesson in item.get('shown', []):
                item['shown'].remove(args.lesson)
    elif args.outcome == 'helpful':
        if row.get('credited_run') != row['source']['run_id']:
            row['credited_run'] = row['source']['run_id']
            row['helpful'] += 1
    elif args.outcome in ('harmful', 'reverted'):
        _retire(run, row)
    else:
        raise ValueError('a lesson outcome must be helpful, harmful or reverted')
