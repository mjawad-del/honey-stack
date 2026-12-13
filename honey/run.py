"""Coordinate local work. Host tools and permissions remain with the calling agent."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from honey import checkpoints, local, runbook, run_checks, run_scope, scheduler, scope, tasks
from honey.rsi import procedures, text


def parser():
    root = argparse.ArgumentParser(prog='honey run', description=__doc__)
    commands = root.add_subparsers(dest='action', required=True)

    def command(name, help_text):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument('--json', action='store_true')
        return sub

    start = command('start', 'open one workspace run from a goal, execution task or JSON plan')
    source = start.add_mutually_exclusive_group(required=True)
    source.add_argument('--goal')
    source.add_argument('--plan', metavar='FILE')
    source.add_argument('--from-task', action='store_true')
    start.add_argument('--agent', choices=('claude', 'codex'), default='codex')
    start.add_argument('--session')
    start.add_argument('--learning', choices=('advisory', 'shadow', 'off'), default='advisory')
    for flag in ('constraint', 'exclude', 'target', 'check', 'integration-check'):
        start.add_argument('--' + flag, action='append')
    start.add_argument('--base', help='add a final pull request check against this base')
    start.add_argument('--draft', action='store_true')
    start.add_argument('--workers', type=int, default=1)
    start.add_argument('--attempts', type=int, default=3)
    start.add_argument('--lease', type=int, default=1800, help='claim lifetime in seconds')
    amend = command('amend', 'synchronize the original execution task and revoke outdated claims')
    amend.add_argument('--from-task', action='store_true', required=True)
    amend.add_argument('--run-id', required=True)
    amend.add_argument('--revision', type=int, required=True)
    command('reconcile', 'inspect an uncertain publication at its pinned destination without publishing')
    command('next', 'the next eligible action')
    command('status', 'show every step and current evidence')
    command('handoff', 'summarize the goal and remaining work without transferring authority')
    claim = command('claim', 'assign one ready step')
    claim.add_argument('--worker', required=True)
    claim.add_argument('--step')
    claim.add_argument('--revision', type=int)
    claim.add_argument('--run-id', help='expected run from next, with --revision')
    batch = command('dispatch', 'assign a non-overlapping batch to named workers in one revision')
    batch.add_argument('--worker', action='append', required=True)
    batch.add_argument('--revision', type=int)
    batch.add_argument('--run-id', help='expected run from next, with --revision')
    command('renew', 'extend a live claim').add_argument('--claim', required=True)
    fail = command('fail', 'record an unresolved issue and release ownership')
    fail.add_argument('--claim', required=True)
    fail.add_argument('--reason', required=True)
    retry = command('retry', 'requeue a blocked step')
    retry.add_argument('--step', required=True)
    retry.add_argument('--recovery', choices=procedures.CHANGES, help='category of change being tried')
    command('pause', 'stop new claims and revoke current owners')
    command('resume', 'resume the plan with fresh checks')
    command('cancel', 'retire this run without changing the checkout')
    check = command('check', 'verify current files with an explicitly supplied command after --')
    check.add_argument('--claim', required=True)
    check.add_argument('--check', required=True)
    check.add_argument('--task-check', help='also run this integration check for the originating session task')
    check.add_argument('--control-dir', help='independent broken checkout where the identical test must fail')
    check.add_argument('--session', help='originating session for --task-check')
    delivery = command('deliver', 'reconcile the requested pull request against HEAD')
    delivery.add_argument('--claim', required=True)
    delivery.add_argument('--publish', action='store_true', help='explicitly push existing commits and open the PR if missing')
    command('finish', 'close a fully verified run')
    command('lessons', 'inspect workspace procedures and verified outcomes')
    command('forget', 'remove a procedure').add_argument('--lesson', required=True)
    feedback = command('feedback', 'record a lesson decision or later correction to a completed run')
    subject = feedback.add_mutually_exclusive_group(required=True)
    subject.add_argument('--lesson')
    subject.add_argument('--run-id')
    feedback.add_argument('--outcome', required=True, choices=('helpful', 'harmful', *procedures.FOLLOWUPS))
    return root


def _plan(a, cwd, state, caller=None):
    def rebase(paths, original):
        prefix = os.path.relpath(checkpoints._canonical(original), cwd).replace(os.sep, '/')
        if prefix == '.':
            return paths
        return [prefix if p == '.' else prefix + '/' + runbook.path(p) for p in paths]

    if a.plan:
        if a.constraint or a.exclude or a.check or a.target or a.base is not None or a.draft or a.integration_check:
            raise ValueError('put constraints, checks, targets and delivery settings in the plan')
        spec = local.read_object(a.plan, 128 * 1024, no_links=True)
        if isinstance(spec.get('steps'), list):
            for row in spec['steps']:
                for field in ('writes', 'inputs', 'outputs'):
                    if isinstance(row, dict) and isinstance(row.get(field), list):
                        row[field] = rebase(row[field], caller or cwd)
        return spec
    constraints, targets, checks = [], [], []
    rows = []
    goal = a.goal
    if a.from_task:
        if tasks.ownership_lost(state):
            raise ValueError('session no longer owns this task')
        current = state.get('task')
        contract = scope.from_task(current)
        if (contract['mode'] != 'execute' or contract['read_only']
                or contract['operation'] not in ('code', 'generic')
                or runbook.root(current.get('cwd', '')) != cwd):
            raise ValueError('an execution task in this workspace is required')
        if contract.get('scope_incomplete'):
            raise ValueError('incomplete task scope. Use an explicit plan covering the full request')
        rows = contract.get('requirements', [])
        if any(r['operation'] not in ('code', 'generic') for r in rows):
            raise ValueError('only software tasks can be adopted into a run')
        goal, constraints, checks = contract['request'], contract['constraints'], contract['checks']
        # The saved workspace may use a Windows short name. Relativize before switching roots.
        targets = [checkpoints._portable_target(p, current['cwd']).replace(os.sep, '/')
                   for p in contract['targets']]
        targets = rebase(targets, current['cwd'])
    targets += rebase(a.target or [], caller or cwd)
    checks = list(dict.fromkeys(checks + (a.check or []))) or ['tests']
    if rows:
        items = [dict(id=row['id'] if len(rows) > 1 else 'implement', title=row['title'],
                      writes=targets or ['.'], checks=list(dict.fromkeys(row['checks'] + (a.check or []))))
                 for row in rows]
    else:
        asks = runbook.asks(goal) if goal else []
        items = [dict(id=f'ask-{i}' if asks else 'implement', title=title,
                      writes=targets or ['.'], checks=checks)
                 for i, title in enumerate(asks or [goal], 1)]
    return dict(goal=goal, steps=items, constraints=constraints + (a.constraint or []), exclusions=a.exclude or [],
                integration_checks=a.integration_check or ['integration'], base=a.base, draft=a.draft)


def _view(run, cwd):
    hidden = {'claim', 'shown', 'refresh_inputs'}
    if run['learning'] != 'advisory':
        hidden.add('recovery')
    steps = [{k: v for k, v in s.items() if k not in hidden} for s in run['steps']]
    nxt = run_scope.next_action(run)
    if nxt.get('step'):
        nxt.update(procedures.advise(run, scheduler.step(run, nxt['step']), cwd))
    public = {k: v for k, v in run.items() if k not in ('history', 'lessons', 'origin', 'binding')}
    return dict(public, steps=steps, next=nxt, handoff=scheduler.handoff(run, nxt))


def _assignment(run, item, advice):
    return dict(scheduler.summary(item), run_id=run['run_id'], revision=run['revision'],
                owner=item['owner'], claim=item['claim'], expires=item['expires'], started_at=item['started_at'],
                claimed_revision=item['claimed_revision'],
                goal=run['goal'], constraints=run['constraints'], exclusions=run['exclusions'], **advice)


def _dispatch(run, workers, cwd):
    workers = runbook._items(workers, runbook.identifier, 8)
    batch = scheduler.next_action(run)['batch']
    if not batch:
        raise ValueError('no batch is ready. Inspect honey run next')
    assigned = []
    for worker, name in zip(workers, batch):
        claim = argparse.Namespace(action='claim', step=name, worker=worker)
        item = scheduler.transition(run, claim, cwd)
        assigned.append((item, procedures.advise(run, item, cwd, claim=True)))
    runbook.save(run, 'dispatch')
    return dict(revision=run['revision'], assignments=[_assignment(run, *pair) for pair in assigned])


def operate(a, cwd):
    caller = checkpoints._canonical(cwd)
    cwd = runbook.root(caller)
    if a.action == 'start':
        sid = local.session_id(a)
        state = local.read_session(local.session_file(a.agent, sid)) if sid else {}
        run = runbook.new(cwd, _plan(a, cwd, state, caller), a.agent, a.workers, a.attempts, a.lease)
        if a.from_task:
            run_scope.bind(run, sid, state['task'], list(dict.fromkeys(a.check or [])))
        run_scope.guard_delivery(run)
        run['learning'] = a.learning
        if procedures.disabled(state):
            run['learning'] = 'off'
        runbook.save(run, 'started', starting=True)
    else:
        run = runbook.read(cwd)
        if run and run['learning'] != 'off' and procedures.disabled_for_host(run['agent']):
            run['learning'] = 'off'
    if a.action == 'lessons':
        return dict(lessons=run['lessons'] if run else [], history=run['history'] if run else [])
    if not run and a.action not in ('status', 'next', 'handoff'):
        raise ValueError('no run in this workspace')
    if not run:
        nxt = dict(action='inspect', reason='No run. Use honey run start with a goal or plan.')
        return nxt if a.action == 'next' else dict(state='empty', next=nxt)
    run_checks.refresh(run, cwd)
    if a.action in ('feedback', 'forget'):
        procedures.feedback(run, a)
        runbook.save(run, a.action)
        return dict(lessons=run['lessons'], history=run['history'])
    if a.action == 'reconcile':
        from honey import run_delivery
        run_delivery.reconcile(run)
        return _view(run, cwd)
    if a.action == 'amend':
        if (a.run_id, a.revision) != (run['run_id'], run['revision']):
            raise ValueError('stale run identity or revision')
        run_scope.amend(run, cwd)
        return _view(run, cwd)
    if a.action in ('check', 'deliver', 'finish', 'dispatch', 'renew', 'retry'):
        run_scope.require_current(run)
    if a.action == 'check':
        run, failed = run_checks.verify(run, a, cwd)
        return dict(_view(run, cwd), failed=failed)
    if a.action == 'deliver':
        from honey import run_delivery
        run, failed = run_delivery.deliver(run, a, cwd)
        return dict(_view(run, cwd), failed=failed)
    if a.action == 'finish':
        if scheduler.next_action(run)['action'] != 'finish':
            raise ValueError('outstanding work or missing evidence')
        if run['delivery']:
            from honey import run_delivery
            run_delivery.confirm(run)
            run_checks.refresh(run, cwd)
            if scheduler.next_action(run)['action'] != 'finish':
                raise ValueError('workspace changed during PR confirmation')
        run['state'] = 'complete'
        procedures.finish(run)
        run_scope.save_current(run, 'finished')
        return _view(run, cwd)
    if a.action not in ('start', 'status', 'next', 'handoff'):
        if a.action in ('claim', 'dispatch') and a.run_id is not None:
            if a.run_id != run['run_id'] or a.revision is None:
                raise ValueError('stale run identity or missing --revision')
        if getattr(a, 'revision', None) not in (None, run['revision']):
            raise ValueError('stale run revision')
        if a.action == 'dispatch':
            return _dispatch(run, a.worker, cwd)
        item = scheduler.transition(run, a, cwd)
        # A read-only integration reservation can race a new request. Acceptance
        # still checks the origin independently before executing any command.
        if a.action == 'claim' and item['id'] != 'integrate':
            run_scope.require_current(run)
        if a.action in ('claim', 'renew'):
            advice = procedures.advise(run, item, cwd, claim=a.action == 'claim')
        runbook.save(run, a.action, item)
        if a.action in ('claim', 'renew'):
            return _assignment(run, item, advice)
    view = _view(run, cwd)
    return view['next'] if a.action == 'next' else view


def render(view):
    if 'assignments' in view:
        return '\n'.join(render(job) for job in view['assignments'])
    if 'lessons' in view:
        rows = [f"{l['id']} · {l['check']} · {l['command']} · {l['state']} · {l['successes']} verified"
                for l in view['lessons']]
        if view['history']:
            rows.append('Recent completed runs')
            for outcome in reversed(view['history'][-10:]):
                note = ' · ' + outcome['followup'] if 'followup' in outcome else ''
                rows.append(f"{outcome['run_id']} · {outcome['agent']} · {outcome['rework']} retries{note}")
        return '\n'.join(rows) or 'No saved procedures in this workspace.'
    if 'claim' in view:
        lines = [f"{view['owner']} owns {view['step']} · claim {view['claim']} · checks {', '.join(view['checks'])}",
                 f"  {view['title']} · {view['skill']}"]
        lines.extend('  Preserve ' + v for v in view['constraints'])
        lines.extend('  Excluded · ' + v for v in view['exclusions'])
        lines.extend(_advice(view))
        return '\n'.join(lines)
    nxt = view.get('next', view)
    lines = []
    if view.get('goal'):
        lines.append(f"{view['goal']} · revision {view['revision']}")
        lines.extend('  Preserve ' + v for v in view['constraints'])
        lines.extend('  Excluded · ' + v for v in view['exclusions'])
    if view.get('delivery'):
        lines.append(('Draft PR' if view['delivery']['draft'] else 'PR') + ' against ' + view['delivery']['base'])
    for s in view.get('steps', []):
        state = 'ready' if s['id'] in nxt['ready'] else s['state']
        owner = ' · ' + s['owner'] if s.get('owner') else ''
        lines.append(f"  {s['id']} · {state}{owner} · {s['skill']} · {s['title']}")
        if s.get('reason') or s['id'] in nxt['blocked']:
            lines.append('    ' + (s['reason'] or nxt['blocked'][s['id']]))
    handoff = view.get('handoff', {})
    for step, info in handoff.get('stale', {}).items():
        lines.append(f"  Recheck {step} · scope {', '.join(info['paths'])}")
    failure = handoff.get('last_failure')
    if failure:
        lines.append(f"Last failure · {failure['step']} · {failure['check']} · exit {failure['exit_code']}")
    for step, reason in nxt.get('concurrency', {}).get('limited_by', {}).items():
        lines.append(f"  Waiting · {step} · {reason}")
    if nxt.get('decisive_check'):
        lines.append('Check first · ' + nxt['decisive_check'])
    lines.append('Next  ' + scheduler.describe(nxt))
    if nxt.get('recovery'):
        tip = nxt['recovery']
        lines.append(f"Earlier recovery · {tip['reported_change']} · verified with {tip['command']}")
    lines.extend(_advice(nxt))
    return '\n'.join(lines)


def _advice(view):
    return [f"Previously verified for {a['check']} · {a['command']}" for a in view.get('suggestions', [])]


def main(argv):
    tail = []
    if argv[:1] == ['check'] and '--' in argv:
        i = argv.index('--')
        argv, tail = argv[:i], argv[i+1:]
    args = parser().parse_args(argv)
    args.argv = tail
    try:
        result = operate(args, checkpoints._canonical(os.getcwd()))
        print(json.dumps(result, indent=2) if args.json else render(result))
        return int(result.get('failed', False))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print('honey run: ' + text.redact(str(exc)), file=sys.stderr)
        return 2
