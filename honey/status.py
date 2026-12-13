"""Offline views of a single session and its saved Delusional overlay."""
import argparse
import json
import os
import subprocess
import sys

from honey import __version__, health, local, modes, paths, scope
from honey.rsi import review, store


def _workspace_run(state, actions):
    from honey import run_checks, runbook, run_scope, scheduler
    cwd = runbook.root(os.getcwd())
    task = state.get('task')
    if task and runbook.root(task['cwd']) != cwd:
        return None
    run = runbook.read(cwd)
    if not run:
        return None
    run_checks.refresh(run, cwd)
    nxt = run_scope.next_action(run)
    if run['state'] in ('active', 'paused'):
        actions.insert(0, 'Workspace run · ' + scheduler.describe(nxt))
    return dict(run_id=run['run_id'], revision=run['revision'], goal=run['goal'], state=run['state'],
                outstanding=[dict(scheduler.summary(s), state=s['state'],
                                  reason=s['reason'] or nxt['blocked'].get(s['id'], ''),
                                  owner=s.get('owner')) for s in run['steps'] if s['state'] != 'passed'],
                next=nxt, handoff=scheduler.handoff(run, nxt))


def report(agent, sid, *, state=None):
    supplied = state
    state = {}
    actions = []
    if not sid:
        condition = 'missing_id'
        actions.append('Pass --session with the ID of the session to inspect.')
    else:
        try:
            file = local.session_file(agent, sid)
            state = local.read_session(file) if supplied is None else supplied
            if not isinstance(state, dict):
                raise ValueError('invalid session state')
            condition = 'loaded' if state else 'empty'
        except (OSError, ValueError):
            state = {}
            condition = 'invalid'
            actions.append('Check the session ID and inspect its local state file.')
    observed = health.report(agent, sid, state=state)
    if not observed['installed'] or observed['enabled'] is not True:
        actions.append('Check Honey installation and enablement in the selected host.')
    if sid and observed['delivery'] != 'observed':
        actions.append('Check native hook delivery for this session with honey doctor --agent '
                       + agent + ' --session <id> --json.')
    if observed['runtime_version'] and not observed['runtime_version_matches']:
        actions.append('Reload the host plugin and recheck its observed runtime version.')
    if observed['paused']:
        actions.append('Check honey off and the HONEY_DISABLE or RSI_CHILD environment before resuming.')
    if observed['coverage']['status'] == 'partial':
        actions.append('Inspect unsupported tool payloads in honey doctor before relying on automatic checks.')
    elif observed['receiving'] and observed['coverage']['status'] == 'unobserved':
        actions.append('Check coverage again after the next ordinary tool call.')
    view = None
    if state.get('task') is not None:
        try:
            view = scope.handoff(state)
        except ValueError:
            condition = 'invalid'
            actions.append('Inspect the invalid task record before creating a fresh task with honey task set.')
    missing = view['missing_checks'] if view else []
    if 'invalid-check-history' in missing:
        condition = 'invalid'
    if missing:
        actions.append('Run the outstanding task checks: ' + ', '.join(missing))
    elif view is None and condition != 'invalid':
        actions.append('Use honey task set to record scope and required checks when starting work.')
    try:
        pending = len(review.pending())
    except (OSError, ValueError, RecursionError):
        pending = None
        actions.append('Inspect unreadable RSI proposals in local Honey state.')
    if pending:
        actions.append('Inspect pending proposals with honey rsi review.')
    try:
        config = local.read_object(paths.path('config.json'), 4 * 1024 * 1024)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        config = {}
        condition = 'invalid'
        actions.append('Inspect config.json before relying on the default response mode.')
    saved = state.get('delusional', config.get('delusional', False))
    auto_saved = state.get('delusional_auto', config.get('delusional_auto', False))
    if type(saved) is not bool or type(auto_saved) is not bool or ('mode' in state and state['mode'] not in modes.MODES):
        condition = 'invalid'
        actions.append('Inspect invalid saved mode settings for this session.')
    run = None
    # The startup hook supplies its state. Keep file hashing confined to the explicit CLI.
    if supplied is None and condition != 'invalid':
        try:
            run = _workspace_run(state, actions)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            actions.append('Could not validate this workspace run. Inspect honey run status.')
    if condition == 'invalid':
        observed['healthy'] = False
    return {'version': __version__, 'agent': agent, 'session_id': sid, 'session_state': condition,
            'installed_versions': observed['installed_versions'], 'health': observed, 'task': view, 'missing_checks': missing,
            'mode': modes.selected(state, modes.configured_mode(config)), 'delusional': saved is True,
            'delusional_auto': auto_saved is True and saved is not True,
            'pending_proposals': pending, 'next_actions': actions, 'run': run}


def format_status(result):
    observed = result['health']
    versions = ', '.join(row['version'] or 'unknown' for row in result['installed_versions'])
    delu_label = 'on' if result['delusional'] else ('auto' if result.get('delusional_auto') else 'off')
    lines = [f"Honey {result['version']} · {result['agent']} {result['session_id'] or '(no session ID)'}",
             f"Session {result['session_state']} · {result['mode']} · Delusional {delu_label}",
             f"Installed {versions or 'none found'} · enabled {observed['enabled']} · runtime {observed['runtime_version'] or 'unknown'}",
             f"Delivery {observed['delivery']} · coverage {observed['coverage']['status']} · paused {observed['paused']}"]
    task = result['task']
    lines.append('Task ' + ((task['request'] or task['operation']) + ' · ' + task['workspace'] if task else 'none available'))
    if task:
        for row in task.get('requirements', []):
            lines.append(f"  {row['id']} · {row['title']} · {', '.join(row['missing_checks']) or 'fresh'}")
        lines.extend('  Constraint: ' + value for value in task['constraints'])
        checks = ', '.join(row['name'] + ': ' + row['status'] for row in task['check_status'])
        lines.append('  Checks: ' + (checks or 'none required'))
    run = result.get('run')
    if run:
        lines.append(f"Run {run['state']} · revision {run['revision']} · {run['goal']}")
        for item in run['outstanding']:
            owner = ' · ' + item['owner'] if item['owner'] else ''
            lines.append(f"  {item['step']} · {item['state']}{owner} · {item['title']}")
            if item['reason']:
                lines.append('    ' + item['reason'])
    for label, values in observed['routing'].items():
        if values:
            lines.append(label.replace('_', ' ').capitalize() + ': ' + ', '.join(values))
    count = result['pending_proposals']
    lines.append('Pending RSI proposals: ' + ('unknown' if count is None else str(count)))
    lines.extend(f'{i}. {action}' for i, action in enumerate(result['next_actions'], 1))
    return '\n'.join(lines)


def main(command, argv):
    parser = argparse.ArgumentParser(prog='honey ' + command)
    if command == 'delusional':
        parser.add_argument('action', choices=('on', 'off', 'auto', 'status'))
        parser.add_argument('--default', action='store_true', help='also save the preference for new sessions')
    local.session_args(parser)
    args = parser.parse_args(argv)
    sid = local.session_id(args)
    try:
        if command == 'status':
            result = report(args.agent, sid)
            print(json.dumps(result, indent=2) if args.json else format_status(result))
            return 0
        file = local.session_file(args.agent, sid)
        config_file = paths.path('config.json')
        def configuration():
            try:
                value = local.read_object(config_file, 1024 * 1024, no_links=True)
            except FileNotFoundError:
                value = {}
            if type(value.get('delusional', False)) is not bool:
                raise ValueError('invalid default Delusional mode')
            if type(value.get('delusional_auto', False)) is not bool:
                raise ValueError('invalid default Delusional auto setting')
            return value
        if args.action == 'status':
            state = local.read_session(file)
            config = configuration()
        else:
            with store.session_lock(file):
                state = local.read_session(file)
                if args.action in ('on', 'auto') and state.get('off'):
                    raise ValueError('Honey is paused for this session')
                if args.default:
                    with store.session_lock(config_file):
                        config = configuration()
                        config['delusional'] = args.action == 'on'
                        if args.action == 'auto':
                            config['delusional_auto'] = True
                        else:
                            config.pop('delusional_auto', None)
                        store.write_json(config_file, config)
                else:
                    config = configuration()
                state['delusional'] = args.action == 'on'
                if args.action == 'auto':
                    state['delusional_auto'] = True
                elif config.get('delusional_auto'):
                    state['delusional_auto'] = False
                else:
                    state.pop('delusional_auto', None)
                store.write_json(file, state)
        saved = state.get('delusional', config.get('delusional', False))
        auto_saved = state.get('delusional_auto', config.get('delusional_auto', False))
        if type(saved) is not bool or type(auto_saved) is not bool:
            raise ValueError('invalid saved Delusional mode')
        label = 'on' if saved else ('auto' if auto_saved else 'off')
        default_label = 'on' if config.get('delusional', False) else ('auto' if config.get('delusional_auto', False) else 'off')
        result = {'agent': args.agent, 'session_id': sid, 'delusional': saved,
                  'delusional_auto': auto_saved and not saved,
                  'default_delusional': config.get('delusional', False),
                  'default_delusional_auto': config.get('delusional_auto', False) and not config.get('delusional', False)}
        print(json.dumps(result) if args.json else
              f"{args.agent} {sid} · Delusional mode {label}"
              + (f" · new-session default {default_label}" if args.default else ''))
        return 0
    except (OSError, ValueError) as exc:
        print(f'{command}: {exc}', file=sys.stderr)
        return 2
