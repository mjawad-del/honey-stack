"""Reconcile an explicitly requested PR against the exact verified local revision."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys

from honey import run_checks, runbook, scheduler, ship
from honey.hashing import sha256
from honey.rsi import text


def _key(target):
    return sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()


def destination(cwd):
    """Bind both directions, without persisting remote URLs that might include credentials."""
    fetch = ship._git('-C', cwd, 'remote', 'get-url', '--all', 'origin')
    push = ship._git('-C', cwd, 'remote', 'get-url', '--push', '--all', 'origin')
    if not fetch and not push:
        return None
    if not fetch or not push or '\n' in fetch or '\n' in push:
        raise ValueError('expected a single fetch and push destination')
    local = os.path.join(cwd, fetch)
    mirror = ship._git('-C', local, 'remote', 'get-url', 'origin') if os.path.isdir(local) else ''
    return _key([fetch, push, mirror])


def pin(delivery, cwd):
    branch = ship._git('-C', cwd, 'branch', '--show-current')
    if not branch or branch == delivery['base']:
        raise ValueError('choose a source branch different from the PR base')
    origin = destination(cwd)
    if (not origin or delivery['destination'] not in (None, origin)
            or delivery['branch'] not in (None, branch)):
        raise ValueError('restore the original delivery branch and origin before continuing')
    delivery.update(branch=runbook._base(branch), destination=origin)


def _target(run):
    settings = run['delivery']
    if not settings['branch'] or not settings['destination']:
        raise ValueError('missing delivery destination. Run integration first')
    pin(settings, os.getcwd())
    head = ship._git('rev-parse', 'HEAD')
    status = ship._run(['git', '--no-optional-locks', 'status', '--porcelain', '--untracked-files=all'])
    if not head or status.returncode or status.stdout.strip():
        raise ValueError('delivery needs a clean, committed tree. Recheck the exact commit first.')
    return dict(repo=ship.repository(), branch=settings['branch'], head=head,
                base=settings['base'], draft=settings['draft'])


def _observed(current):
    return dict(url=current['url'], head=current['headRefOid']) if current else None


def _inspect(effect, current):
    """Never treat a missing or stale PR as a successful publication."""
    prior = effect['prior']
    if effect['state'] == 'pending' and prior and prior != _observed(current):
        return 'pending', 'Previously observed PR changed. Confirm the original destination first.'
    remote = ship.remote_head(effect['target']['branch'])
    if current:
        if remote != current['headRefOid']:
            return 'pending', 'Remote branch and pull request disagree. Reconcile again without --publish.'
        return 'outdated', 'PR still points to the previous commit. Updating it requires explicit --publish.'
    return 'absent', 'No matching open PR. Publication requires explicit --publish.'


def deliver(run, a, cwd):
    item = scheduler.owner(run, a.claim)
    if item['id'] != 'deliver' or item['state'] != 'running':
        raise ValueError('claim the delivery step after integration passes')
    target = _target(run)
    previous = item.get('effect') or {}
    pending = previous.get('state') == 'pending'
    if pending and (previous['target'] != target or a.publish):
        raise ValueError('reconcile the original publication without --publish before retrying')
    if not pending:
        item['effect'] = dict(key=_key(target), target=target, state='inspect', prior=None)
    effect = item['effect']
    before = run_checks.begin(run, item, cwd, 'pull-request')
    proof = dict(check='pull-request', head=target['head'], exit_code=1)
    reason = ''

    def confirm_write(repo, branch, head):
        from honey import run_scope
        run_scope.require_current(run)
        run_scope.guard_delivery(run)
        if (repo, branch, head) != (target['repo'], target['branch'], target['head']):
            raise ValueError('unexpected delivery target')
        if run_checks.snapshot(item, cwd) != before or _target(run) != target:
            raise ValueError('delivery target changed before publication')
        latest = runbook.read(cwd)
        if (not latest or latest['run_id'] != run['run_id'] or latest['state'] != 'active'
                or scheduler.owner(latest, a.claim)['state'] != 'verifying'
                or scheduler.step(latest, 'deliver').get('effect') != effect):
            raise ValueError('delivery ownership changed')

    try:
        repo, branch, base, draft = (target[k] for k in ('repo', 'branch', 'base', 'draft'))
        current = ship.open_pr(repo, branch, base, draft)
        if not current or current['headRefOid'] != target['head']:
            if a.publish:
                # The prior PR and intended destination must survive even a process crash inside gh.
                effect.update(state='pending', prior=_observed(current))
                runbook.save(run, 'publishing', item)
                with contextlib.redirect_stdout(sys.stderr):
                    result = ship.main(['--pr', '--base', base] + (['--draft'] if draft else []),
                                       before_write=confirm_write)
                if result:
                    raise ValueError('publication unconfirmed. Reconcile without --publish before retrying')
            else:
                observed, reason = _inspect(effect, current)
                proof.update(observed=observed, observation=reason)
        if not reason:
            current = ship.open_pr(**target)
            if (not current or effect['prior'] and current['url'] != effect['prior']['url']
                    or _target(run) != target):
                raise ValueError('PR identity changed. Reconcile again before finishing.')
            proof.update(url=current['url'], exit_code=0)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        reason = text.redact(str(exc))
    return run_checks.record(cwd, run['run_id'], item, before, proof, reason)


def reconcile(run):
    # The request may have changed after a write. Only inspect the saved target.
    item = scheduler.step(run, 'deliver')
    effect = item.get('effect') or {}
    if (run['state'] not in ('paused', 'active') or effect.get('state') != 'pending'
            or item['state'] == 'verifying'):
        raise ValueError('no idle pending delivery to reconcile. Wait for a live check to stop')
    target = effect['target']
    if destination(os.getcwd()) != run['delivery']['destination'] or ship.repository() != target['repo']:
        raise ValueError('restore the original delivery destination before reconciliation')
    current = ship.open_pr(**{k: target[k] for k in ('repo', 'branch', 'base', 'draft')})
    if current and current['headRefOid'] == target['head']:
        if effect['prior'] and current['url'] != effect['prior']['url']:
            raise ValueError('PR identity changed')
        state = 'verified'
    else:
        state, reason = _inspect(effect, current)
        if state == 'pending':
            raise ValueError(reason)
    effect['state'] = state
    # No check or permission transfers across scope changes.
    runbook.save(run, 'reconciled')


def confirm(run):
    item = scheduler.step(run, 'deliver')
    proof = item['results']['pull-request']
    target = _target(run)
    current = ship.open_pr(**target)
    if (not current or current['url'] != proof['url'] or proof['head'] != target['head']
            or item['effect']['key'] != _key(target) or _target(run) != target):
        raise ValueError('PR changed. Reconcile the current target before finishing.')


def validate(item, settings):
    effect = item.get('effect')
    if effect is None and not item.get('results') and item['state'] != 'verifying':
        return
    if (not isinstance(effect, dict) or set(effect) != {'key', 'target', 'state', 'prior'}
            or effect['state'] not in ('inspect', 'pending', 'absent', 'outdated', 'verified')):
        raise ValueError('invalid publication record')
    target = effect['target']
    if (not isinstance(target, dict) or set(target) != {'repo', 'branch', 'head', 'base', 'draft'}
            or any(target[k] != settings[k] for k in ('branch', 'base', 'draft'))
            or not settings['branch'] or not settings['destination'] or type(target['draft']) is not bool
            or not isinstance(target['repo'], str) or not re.fullmatch(r'https://[\w.-]+/[\w.-]+/[\w.-]+', target['repo'])
            or not runbook._hex(target['head'], 40) or _key(target) != effect['key']):
        raise ValueError('invalid publication target')
    proof = item['results'].get('pull-request')
    if proof and (effect['state'] != 'verified' or proof['head'] != target['head']):
        raise ValueError('mismatched PR evidence')
    prior = effect['prior']
    if prior is not None and (not isinstance(prior, dict) or set(prior) != {'url', 'head'}):
        raise ValueError('invalid prior PR identity')
    for pr in (prior, proof):
        if pr is not None and (not isinstance(pr, dict) or not runbook._hex(pr.get('head'), 40)
                or not isinstance(pr.get('url'), str)
                or not re.fullmatch(re.escape(target['repo']) + r'/pull/[1-9]\d*', pr['url'], re.I)):
            raise ValueError('invalid PR identity')
