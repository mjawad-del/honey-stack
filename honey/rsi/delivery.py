"""Opt-in merge/release/install completion for evaluated RSI skill patches."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from honey import install, paths
from honey.rsi import patch, publish, review, store, text

# Fail closed on workflow changes. Tests compare this contract with the PR matrix.
REQUIRED = frozenset(('test (ubuntu-24.04, 3.9)', 'test (ubuntu-24.04, 3.12)',
                      'test (windows-latest, 3.12, 1/2)', 'test (windows-latest, 3.12, 2/2)',
                      'Honey PR tests'))


def _green_rollup(checks):
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        return False
    for c in checks:
        if c.get('conclusion') in ('FAILURE', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED'):
            raise ValueError('CI failed: ' + str(c.get('name', 'additional check')))
        if c.get('status') != 'COMPLETED':
            return False
    required = [c for c in checks if c.get('name') in REQUIRED]
    return (len(required) == len(REQUIRED) and {c['name'] for c in required} == REQUIRED
            and all(c.get('conclusion') == 'SUCCESS' and c.get('workflowName') == 'ci' for c in required))


def _current_attempt(publication, checks):
    """Tie the rollup to the latest CI run, PR, exact head and one complete attempt."""
    repo, head = publication['repository'], publication['sha']
    number = int(publication['url'].rsplit('/', 1)[1])
    root = f'repos/{repo}/actions'
    page = json.loads(publish.gh('api', f'{root}/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=1'))
    runs = page.get('workflow_runs') or []
    if len(runs) != 1:
        return False
    run = runs[0]
    ident, attempt = run.get('id'), run.get('run_attempt')
    # The Actions API sometimes omits its PR index. The PR's own exact job URLs
    # still bind every required result to this run and attempt on this branch.
    associated = run.get('pull_requests') or []
    if associated:
        if not any(p.get('number') == number for p in associated):
            return False
    elif not publication.get('branch') or run.get('head_branch') != publication['branch']:
        return False
    if (run.get('event') != 'pull_request' or run.get('path') != '.github/workflows/ci.yml'
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or run.get('head_sha') != head
            or type(ident) is not int or type(attempt) is not int or min(ident, attempt) < 1):
        return False
    page = json.loads(publish.gh('api', f'{root}/runs/{ident}/attempts/{attempt}/jobs?per_page=100'))
    jobs = page.get('jobs') or []
    if len(jobs) != page.get('total_count'):
        return False
    expected = {c['name']: c.get('detailsUrl') for c in checks if c.get('name') in REQUIRED}
    for job in jobs:
        name = job.get('name')
        if name not in REQUIRED:
            continue
        if (job.get('run_id') != ident or job.get('run_attempt') != attempt or job.get('status') != 'completed'
                or job.get('conclusion') != 'success' or not job.get('html_url')
                or job['html_url'] != expected.pop(name, None)):
            return False
    return not expected


def _require_delivery(settings, proposal, parents):
    publish.require_current(settings, proposal, parents)
    if not settings.get('auto_merge') or publish.repository().lower() != settings['repository'].lower():
        raise publish.ChangedInputs('Automatic delivery or its origin changed')


def merge(proposal, settings, parents=None):
    patch._validate_eval(proposal)
    publication = proposal['publication']
    if publication.get('source_sha') != proposal['patch_sha'] or publication.get('repository') != settings['repository']:
        raise ValueError('Publication no longer matches the evaluated patch or repository')
    if not re.fullmatch(r'https://github\.com/'+re.escape(settings['repository'])+r'/pull/\d+',publication['url']):
        raise ValueError('PR URL does not match the configured repository')
    fields = ('state,headRefOid,headRefName,baseRefOid,baseRefName,isCrossRepository,isDraft,mergeable,'
              'mergeStateStatus,reviewDecision,statusCheckRollup,mergeCommit')
    args = ('pr','view',publication['url'],'--repo',settings['repository'],'--json',fields)
    info = json.loads(publish.gh(*args))
    if info['headRefOid'] != publication['sha']:
        raise ValueError('PR head changed after evaluation')
    if info['state'] == 'OPEN' and not _green_rollup(info.get('statusCheckRollup')):
        return {'state':'waiting_checks'}
    if (info.get('baseRefName') != settings['base'] or info.get('isCrossRepository') is not False
            or (publication.get('branch') and info.get('headRefName') != publication['branch'])):
        raise ValueError('PR branches no longer match the evaluated target')
    if info['state'] == 'MERGED':
        return {'state':'merged','sha':info['mergeCommit']['oid']}
    if info['state'] != 'OPEN' or info['isDraft']:
        raise ValueError('PR is closed or draft')
    if info['baseRefOid'] != publication['base_sha']:
        raise ValueError('PR base changed; re-evaluation is required')
    if info['reviewDecision'] == 'CHANGES_REQUESTED':
        raise ValueError('Review requested changes')
    # An empty decision means the repository requires no review; unattended merges still need an approval.
    if info.get('reviewDecision') != 'APPROVED':
        return {'state':'waiting_review'}
    if info['mergeable'] != 'MERGEABLE' or info['mergeStateStatus'] != 'CLEAN':
        return {'state':'waiting_mergeability'}
    if not _current_attempt(publication, info['statusCheckRollup']):
        return {'state':'waiting_checks'}
    # A normal fast-forward-only push gives the server an atomic base guard.
    # Both parents descend from exactly the tested base; newer main commits
    # therefore cannot be overwritten or silently included in this merge.
    base, head = publication['base_sha'], publication['sha']
    publish.git('fetch','origin',settings['base'],head)
    if publish.git('rev-list','--parents','-n','1',head).split() != [head,base]:
        raise ValueError('Published patch is not based directly on the evaluated base')
    tree = publish.git('rev-parse',head+'^{tree}')
    merged = publish.git('commit-tree',tree,'-p',base,'-p',head,
                         input='Merge evaluated RSI patch '+proposal['id']+'\n')
    if json.loads(publish.gh(*args)) != info:
        raise ValueError('PR changed while preparing the merge. Recheck CI and approval.')
    _require_delivery(settings, proposal, parents)
    publish.git('push','origin',merged+':refs/heads/'+settings['base'])
    # Successful push proves this exact tested tree landed. GitHub can take a
    # moment to reflect the corresponding PR's merged state.
    return {'state':'merged','sha':merged}


def verify_checkout(released):
    if publish.git('rev-parse','HEAD')!=released or publish.git('status','--porcelain'):
        raise ValueError('Source changed during installation; retry after preserving local work')


def verify_installed(released,tag):
    cache=Path(paths.codex_dir(),'plugins','cache','honey-stack','honey',tag[1:])
    names=publish.git('ls-tree','-r','--name-only',released,'--',*patch.RUNTIME_SURFACE).splitlines()
    if not names:
        raise ValueError('Released runtime contains no files to verify')
    for name in names:
        expected=subprocess.check_output(['git','-C',paths.source_repo(),'show',released+':'+name])
        target=cache/name
        if not target.is_file() or target.is_symlink() or target.read_bytes()!=expected:
            raise ValueError('Installed runtime does not match the release: '+name)


def _already_installed(released, tag):
    synced = store.read_json(paths.path('synced.json'), {}) or {}
    if synced.get('head') != released or synced.get('source_repo') != paths.source_repo():
        return False
    try:
        verify_installed(released, tag)
    except (ValueError, OSError):
        return False
    return True


def install_release(proposal, settings, parents=None):
    """Keep private evaluation history in a backup branch, never reset user work."""
    delivery = proposal['delivery']
    release = json.loads(publish.gh('release','view','--repo',settings['repository'],'--json','tagName,isDraft,isPrerelease'))
    tag = release['tagName']
    if release['isDraft'] or release['isPrerelease'] or not re.fullmatch(r'v\d+\.\d+\.\d+',tag):
        return {'state':'waiting_release'}
    publish.git('fetch','--tags','origin',settings['base'])
    released = publish.git('rev-parse',tag+'^{commit}')
    if publish.git('merge-base',delivery['sha'],released) != delivery['sha']:
        return {'state':'waiting_release'}
    if publish.git('branch','--show-current') != settings['base'] or publish.git('status','--porcelain'):
        raise ValueError('Local changes or branch selection block installation; work preserved')
    _require_delivery(settings, proposal, parents)
    head = publish.git('rev-parse','HEAD')
    if head != released and publish.git('merge-base',head,released) == head:
        publish.git('merge','--ff-only',released)
    elif head != released:
        if head != proposal['patch_sha'] or (proposal.get('application') or {}).get('merged_sha') != head:
            raise ValueError('Local history changed; automatic reconciliation refused')
        backup = 'rsi/applied-backup-'+paths.safe_id(proposal['id'])
        if publish.git('branch','--list',backup):
            raise ValueError('Backup branch already exists; preserve it and inspect local history')
        publish.git('branch','-m',settings['base'],backup)
        try:
            publish.git('switch','-c',settings['base'],released)
        except Exception:
            publish.git('branch','-m',backup,settings['base'])
            raise
    verify_checkout(released)
    if not _already_installed(released, tag):
        _require_delivery(settings, proposal, parents)
        with store.unlocked():
            if install.sync(install.Env()) != 0:
                raise ValueError('Released source is ready but plugin installation failed; retry required')
        _require_delivery(settings, proposal, parents)
    verify_checkout(released)
    verify_installed(released,tag)
    verify_checkout(released)
    return {'state':'installed','tag':tag,'sha':released}


def run(settings):
    result = {'merged':[],'waiting':[],'blocked':[],'installed':[]}
    if not settings.get('auto_merge'):
        return result
    proposals = review.all_proposals()
    parents = review.parent_index(proposals)
    pending = [p for p in proposals if p.get('type')=='skill_patch' and p.get('status')=='applied'
               and (p.get('publication') or {}).get('state')=='published'
               and (p.get('delivery') or {}).get('installation',{}).get('state')!='installed']
    pending.sort(key=lambda p:(p.get('delivery') or {}).get('updated',''))
    for proposal in pending[:20]:
        try:
            remote_block = review.remote_block_reason(proposal, parents)
            if remote_block:
                raise ValueError(remote_block)
            _require_delivery(settings, proposal, parents)
            current = dict(proposal.get('delivery') or {})
            if current.get('state')!='merged':
                current = merge(proposal, settings, parents)
                if current['state']=='merged':
                    # Persist the observed merge independently of the slower release/install step.
                    _require_delivery(settings, proposal, parents)
                    proposal = dict(proposal, delivery=dict(current))
                    publish.save(proposal)
                    result['merged'].append(proposal['id'])
            if current['state']=='merged':
                current['installation'] = install_release(proposal, settings, parents)
                key='installed' if current['installation']['state']=='installed' else 'waiting'
            else:
                key='waiting'
            current['updated']=text.now()
            current.pop('error',None)
            _require_delivery(settings, proposal, parents)
            publish.save(dict(proposal, delivery=current))
            result[key].append({'id':proposal['id'],**current})
        except Exception as exc:
            error=text.redact(str(exc),300)
            result['blocked'].append({'id':proposal['id'],'reason':error})
            try:
                publish.require_current(settings, proposal, parents)
            except publish.ChangedInputs:
                continue  # Preserve an intervening review, revocation or parent change.
            current = dict(proposal.get('delivery') or {}, error=error, updated=text.now())
            publish.save(dict(proposal, delivery=current))
    return result
