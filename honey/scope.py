"""Portable task scope and redacted read-only views. Never serialize an entire session."""
import os

from honey import local, tasks
from honey.rsi import text

FIELDS = {'request', 'mode', 'operation', 'read_only', 'checks', 'targets', 'constraints'}


TRACKING = {'requirements', 'scope_revision', 'scope_incomplete'}


def _strings(value, count, length):
    return isinstance(value, list) and len(value) <= count and all(
        isinstance(item, str) and 0 < len(item) <= length and '\x00' not in item for item in value)


def validate(scope):
    if not isinstance(scope, dict) or not FIELDS <= scope.keys() <= FIELDS | TRACKING:
        raise ValueError('invalid task scope fields')
    if scope['mode'] not in ('inspect', 'execute') or scope['operation'] not in tuple(tasks.CHECKS):
        raise ValueError('invalid task mode or operation')
    if type(scope['read_only']) is not bool or (scope['read_only'] and scope['mode'] == 'execute'):
        raise ValueError('invalid read-only task setting')
    if not isinstance(scope['request'], str) or len(scope['request']) > tasks.REQUEST_LIMIT:
        raise ValueError('invalid task request')
    if not _strings(scope['targets'], 20, 4096) or not all(os.path.isabs(t) for t in scope['targets']):
        raise ValueError('invalid task target paths')
    checks = scope['checks']
    if (not _strings(checks, 12, 40) or not all(tasks.NAME.fullmatch(c) for c in checks)
            or (scope['mode'] == 'execute') != bool(checks)):
        raise ValueError('invalid required task checks')
    result = dict(scope, request=text.redact(scope['request'], tasks.REQUEST_LIMIT),
                  constraints=tasks.constraints(scope['constraints']))
    if type(scope.get('scope_incomplete', False)) is not bool:
        raise ValueError('invalid scope completeness')
    if 'requirements' in scope or 'scope_revision' in scope:
        rows, version = scope.get('requirements'), scope.get('scope_revision')
        if (not isinstance(rows, list) or not 1 <= len(rows) <= 12 or type(version) is not int
                or not 1 <= version <= 10**9 or scope['mode'] != 'execute'):
            raise ValueError('invalid requirement list')
        covered, result['requirements'] = [], []
        for i, row in enumerate(rows, 1):
            if (not isinstance(row, dict) or set(row) != {'id', 'title', 'checks', 'operation', 'revision'}
                    or row['id'] != f'ask-{i}' or row['operation'] not in tasks.CHECKS
                    or type(row['revision']) is not int or not 1 <= row['revision'] <= version
                    or not _strings([row['title']], 1, tasks.REQUEST_LIMIT) or not row['title'].strip()
                    or not row['checks'] or not _strings(row['checks'], 12, 40)):
                raise ValueError('invalid requirement')
            covered.extend(row['checks'])
            result['requirements'].append(dict(row, title=text.redact(row['title'], tasks.REQUEST_LIMIT)))
        if covered != checks or len(covered) != len(set(covered)):
            raise ValueError('requirement checks do not match the task')
    return result


def from_task(task):
    if not isinstance(task, dict):
        raise ValueError('no active task. Use honey task set first')
    scope = {field: task.get(field) for field in sorted(FIELDS | (task.keys() & TRACKING))}
    # Older automatic intake silently clipped at 300. The exact boundary is ambiguous.
    if 'requirements' not in scope and len(str(scope['request'])) == 300:
        scope['scope_incomplete'] = True
    scope['constraints'] = task.get('constraints', [])
    scope['read_only'] = task.get('read_only', task.get('mode') == 'inspect')
    return validate(scope)


def handoff(state):
    task = state.get('task')
    scope = from_task(task)
    if not isinstance(task.get('cwd'), str) or not os.path.isabs(task['cwd']):
        raise ValueError('invalid task workspace')
    pending = tasks.missing(state)
    checks = list(dict.fromkeys(scope['checks'] + pending))
    for row in scope.get('requirements', []):
        row['missing_checks'] = [c for c in row['checks'] if c in pending]
    return dict(scope, task_id=text.redact(str(task.get('id') or ''), 80), workspace=local.display_path(task['cwd']), targets=[local.display_path(t) for t in scope['targets']],
                checks=[text.redact(name) for name in scope['checks']],
                missing_checks=[text.redact(name) for name in pending],
                check_status=[{'name': text.redact(name), 'status': 'missing' if name in pending else 'fresh'}
                              for name in checks],
                limits=['Fresh describes evidence Honey can observe in this session. Unobserved edits can invalidate it.',
                        'Recheck after resuming. Recorded scope grants no permissions.'])


def markdown(view):
    lines = ['# Task handoff', '']
    for heading, rows in [('Request', [view['request'] or '(No request recorded)']),
                          ('Workspace', [view['workspace']]), ('Mode', [view['mode']]),
                          ('Requirements', [r['id'] + ' · ' + r['title'] + ' · ' +
                                            (', '.join(r['missing_checks']) or 'fresh')
                                            for r in view.get('requirements', [])]),
                          ('Constraints', view['constraints']), ('Targets', view['targets']),
                          ('Checks', [r['name'] + ' — ' + r['status'] for r in view['check_status']]),
                          ('Limits', view['limits'])]:
        lines.extend(['## ' + heading, ''])
        # Render recorded text as literals, including newlines, links and Markdown headings.
        for row in rows or ['None recorded']:
            lines.extend('    ' + part for part in row.splitlines())
        lines.append('')
    return '\n'.join(lines)
