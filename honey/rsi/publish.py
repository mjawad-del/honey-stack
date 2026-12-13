"""Publish suggestion issues and applied skill PRs, excluding private evidence."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile

from honey import paths
from honey.rsi import review, store, text


class ChangedInputs(ValueError):
    """The previous authorization or queue snapshot cannot be reused."""


def command(args, *, env=None, input=None):
    remote = args[0] == 'gh' or args[1] in ('ls-remote', 'fetch', 'push')
    before = config() if remote else None
    root = paths.source_repo()
    with store.unlocked() if remote else contextlib.nullcontext():
        result = subprocess.run(args, cwd=root, env=env, input=input,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    if remote and (config() != before or paths.source_repo() != root):
        raise ChangedInputs('Publication settings or source changed during a remote call')
    if result.returncode:
        raise RuntimeError(text.redact(result.stderr.strip(), 300) or 'Publication command failed')
    return result.stdout.strip()


def gh(*args):
    return command(['gh', *args])


def git(*args, **kwargs):
    return command(['git', *args], **kwargs)


def repository():
    remote = git('config', '--get', 'remote.origin.url')
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?', remote)
    if not match:
        raise ValueError('Publication requires a GitHub origin remote')
    push_urls = git('remote', 'get-url', '--push', '--all', 'origin').splitlines()
    if len(push_urls) != 1 or push_urls[0].removesuffix('.git') not in (
            'https://github.com/' + match.group(1), 'git@github.com:' + match.group(1)):
        raise ValueError('Publication push destination does not match origin')
    return match.group(1)


def config():
    return (store.read_json(paths.path('config.json'), {}) or {}).get('rsi', {}).get('publish', {})


def require_current(settings, proposal=None, parents=None):
    """After slow reads, verify the authority and the affected records under lock."""
    if not settings.get('enabled') or config() != settings:
        raise ChangedInputs('Publication settings changed during the job')
    if proposal is not None:
        for row in [proposal, *(parents or {}).get(proposal['id'], [])]:
            if store.read_json(paths.path('proposals', paths.safe_id(row['id']) + '.json')) != row:
                raise ChangedInputs('Proposal changed during the job')


def configure(action):
    cfg = store.read_json(paths.path('config.json'), {}) or {}
    settings = cfg.setdefault('rsi', {}).setdefault('publish', {})
    if action in ('on','automatic'):
        repo = repository()
        details = json.loads(gh('repo', 'view', repo, '--json', 'nameWithOwner,defaultBranchRef'))
        if details['nameWithOwner'].lower() != repo.lower():
            raise ValueError('GitHub repository does not match origin')
        cfg = store.read_json(paths.path('config.json'), {}) or {}
        if cfg.setdefault('rsi', {}).get('publish', {}) != settings:
            raise ChangedInputs('Publication settings changed during configuration')
        settings = cfg['rsi'].setdefault('publish', {})
        settings.update(enabled=True, suggestions=True, repository=repo, base=details['defaultBranchRef']['name'])
        if action == 'automatic':
            settings['auto_merge'] = True
            cfg['rsi']['autonomous'] = True
            cfg['autoupdate'] = True
        else:
            settings.pop('auto_merge',None)
    elif action == 'off':
        settings['enabled'] = False
    if action != 'status':
        store.write_json(paths.path('config.json'), cfg)
    return settings


def save(proposal):
    store.write_json(paths.path('proposals', paths.safe_id(proposal['id']) + '.json'), proposal)


def public_text(value, limit):
    """Share bounded diagnoses, never raw quotes, identifiers or local paths."""
    value = text.redact(value if isinstance(value, str) else '', limit)
    value = re.sub(r'https?://\S+', '[link omitted]', value)
    value = re.sub(r'(?:~|/(?:Users|home|tmp|private))/(?:[^\s)]+)', '[path omitted]', value)
    return value.replace('@', '(at)')


def reconcile(settings=None, *, proposals=None):
    """Read exact published issues; closure retires a suggestion, never applies it.

    Caller owns the RSI lock. Only closures made here may be reopened here;
    explicit local apply/skip/never decisions remain authoritative.
    """
    settings = config() if settings is None else settings
    result = {'closed': [], 'reopened': [], 'blocked': []}
    if not settings.get('enabled'):
        return result
    proposals = [p for p in (review.all_proposals() if proposals is None else proposals)
                 if (p.get('github_issue') or {}).get('state') == 'published'
                 and (p.get('status') in ('pending', 'covered') or
                      p.get('status') == 'applied' and p.get('decision_source') == 'automatic' or
                      p.get('status') == 'closed' and p.get('decision_source') == 'github_issue')]
    if not proposals:
        return result
    try:
        repo = settings['repository']
        if repository().lower() != repo.lower():
            raise ValueError('Publication origin changed; enable publication again to confirm it')
        pages = json.loads(gh('api', '--paginate', '--slurp',
                             f'repos/{repo}/issues?state=all&per_page=100'))
        issues = [issue for page in pages for issue in page if 'pull_request' not in issue]
        error = None
    except Exception as exc:
        issues, error = [], text.redact(str(exc), 300)
    for proposal in proposals:
        require_current(settings, proposal)
        link = proposal['github_issue']
        try:
            if error:
                raise ValueError(error)
            url = link.get('url', '')
            if (link.get('repository', '').lower() != repo.lower() or
                    not re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/issues/[0-9]+', url, re.I)):
                raise ValueError('Suggestion issue identity does not match the configured repository')
            found = [i for i in issues if i.get('html_url', '').lower() == url.lower()]
            if len(found) != 1 or not found[0].get('title', '').startswith('RSI ' + proposal['id'] + ': '):
                raise ValueError('Exact published suggestion issue could not be verified')
            issue = found[0]
            state = issue.get('state', '').lower()
            if state not in ('open', 'closed'):
                raise ValueError('Suggestion issue has an unknown state')
            link.update(remote_state=state, state_reason=issue.get('state_reason'), checked_at=text.now())
            link.pop('reconciliation_error', None)
            if state == 'closed' and proposal['status'] in ('pending', 'covered'):
                link['closure'] = {'state_reason': issue.get('state_reason'), 'observed_at': text.now()}
                proposal.update(status='closed', decision_source='github_issue', decided=text.now())
                result['closed'].append(proposal['id'])
            elif state == 'open' and proposal['status'] == 'closed':
                proposal.update(status='covered' if proposal.get('coverage') else 'pending', decided=None)
                proposal.pop('decision_source', None)
                result['reopened'].append(proposal['id'])
        except Exception as exc:
            link.update(reconciliation_error=text.redact(str(exc), 300), checked_at=text.now())
            result['blocked'].append({'id': proposal['id'], 'reason': link['reconciliation_error']})
        save(proposal)
    return result


DUPLICATE_SIMILARITY = 0.5  # title overlap at which a new suggestion joins an open issue (#92/#93 scored 0.6)


def _open_skill_new_twin(proposal, proposals):
    """Another locally-known open published skill_new issue for overlapping keywords, else None."""
    stems = text.stem_tokens(proposal.get('title', '') + ' ' + ' '.join(
        e.get('q', '') for e in (proposal.get('evidence') or [])[:3] if isinstance(e, dict)))
    if not stems:
        return None
    for other in proposals:
        if other.get('id') == proposal.get('id') or other.get('type') != 'skill_new':
            continue
        issue = other.get('github_issue') or {}
        if issue.get('state') != 'published' or issue.get('remote_state') == 'closed' or not issue.get('url'):
            continue
        other_stems = text.stem_tokens(other.get('title', '') + ' ' + ' '.join(
            e.get('q', '') for e in (other.get('evidence') or [])[:3] if isinstance(e, dict)))
        if other_stems and len(stems & other_stems) / len(stems | other_stems) >= 0.4:
            return {'url': issue['url']}
    return None


def _open_twin(proposal, issues):
    """An open RSI issue that already describes this suggestion, else None."""
    title = public_text(proposal.get('title'), 160)
    for issue in issues:
        head = re.match(r'^RSI p-[\w-]+: (.*)$', issue['title'])
        if (head and issue.get('state', 'open') == 'open' and not head.group(1).startswith('New skill suggestion')
                and text.jaccard(head.group(1), title) >= DUPLICATE_SIMILARITY):
            return issue
    return None


def suggestions(settings, *, proposals=None):
    result = {'published': [], 'blocked': []}
    proposals = review.all_proposals() if proposals is None else proposals
    reconciled = reconcile(settings, proposals=proposals)
    if any(reconciled.values()):
        result['reconciled'] = reconciled
    if not settings.get('suggestions'):
        return result
    from honey.rsi import coach, curate, propose
    demand, _ = coach.assess_demand(proposals, save=True)
    index = coach._skill_index() if demand else {}
    pending = []
    for row in review.pending(proposals):
        if (row.get('github_issue') or {}).get('state') in ('published', 'duplicate', 'local'):
            continue
        if row.get('type') == 'skill_new':
            if row['id'] not in demand:
                continue
            if not propose.skill_issue(row, demand[row['id']], index):
                result.setdefault('local', []).append({'id': row['id'], 'reason': propose.LOCAL_REASON})
                continue
        elif row.get('type') in ('toolkit_fix', 'upstream_port'):
            # A reflected diagnosis can repeat session text even after redaction.
            if row.get('repair') or any(isinstance(ev, dict) and ('event' in ev or 'event_id' in ev)
                                        for ev in row.get('evidence') or []):
                result.setdefault('local', []).append({'id': row['id'], 'reason': propose.LOCAL_REASON})
                continue
        else:
            continue
        pending.append(row)
    pending.sort(key=lambda p: (p.get('github_issue') or {}).get('updated', ''))
    issues = None
    for proposal in pending[:20]:
        try:
            require_current(settings, proposal)
            repo = settings['repository']
            if repository().lower() != repo.lower():
                raise ValueError('Publication origin changed; enable publication again to confirm it')
            state = proposal.get('github_issue') or {}
            if state.get('repository') not in (None, repo):
                raise ValueError('Suggestion issue repository changed')
            if issues is None:
                # REST pagination avoids search-index lag after an ambiguous create response.
                pages = json.loads(gh('api', '--paginate', '--slurp',
                                     f'repos/{repo}/issues?state=all&per_page=100'))
                issues = [{'title': issue['title'], 'url': issue['html_url'], 'state': issue.get('state', 'open')}
                          for page in pages for issue in page if 'pull_request' not in issue]
            require_current(settings, proposal)
            public_skill = None
            if proposal['type'] == 'skill_new':
                current, _ = coach.assess_demand([proposal], save=True)
                if proposal['id'] not in current:
                    continue
                public_skill = propose.skill_issue(proposal, current[proposal['id']], coach._skill_index())
            prefix = 'RSI ' + proposal['id'] + ': '
            found = [issue for issue in issues if issue['title'].startswith(prefix)]
            if len(found) > 1:
                raise ValueError('Multiple issues already exist for this suggestion')
            if not found and (proposal.get('external') or curate.external_tool(
                    f"{proposal.get('title', '')} {proposal.get('rationale', '')}")):
                proposal['github_issue'] = {'state': 'local', 'reason': 'another tool failed, not honey-stack',
                                            'updated': text.now()}
                save(proposal)
                continue
            twin = None if found else (
                _open_skill_new_twin(proposal, proposals) if proposal.get('type') == 'skill_new' else _open_twin(proposal, issues))
            if twin:
                proposal['github_issue'] = {'state': 'duplicate', 'repository': repo, 'url': twin['url'],
                                            'updated': text.now()}
                save(proposal)
                result.setdefault('duplicates', []).append({'id': proposal['id'], 'url': twin['url']})
                continue
            if found:
                url = found[0]['url']
            else:
                if proposal['type'] == 'skill_new':
                    if not public_skill:
                        result.setdefault('local', []).append({'id': proposal['id'], 'reason': propose.LOCAL_REASON})
                        continue
                    public_title, body = public_skill
                else:
                    public_title = public_text(proposal.get('title'), 160).replace('\n', ' ')
                    summary = public_text(proposal.get('rationale'), 600) or 'Investigate this potential workflow improvement.'
                    fix = public_text(proposal.get('fix'), 600) or 'Confirm the diagnosis and prepare a tested change.'
                    body = '## RSI suggestion\n\n' + summary + '\n\n## Proposed next step\n\n' + fix
                title = prefix + public_title
                body += ('\n\nThis is an unimplemented suggestion, not a verified defect or an applied change. '
                         'Confirm the diagnosis and supporting evidence before implementation.\n\n'
                         'Raw session quotes, personal preferences and local evidence are not included.\n')
                with tempfile.TemporaryDirectory(prefix='honey-issue-') as directory:
                    file = os.path.join(directory, 'body.md')
                    store.write_text(file, body)
                    url = gh('issue', 'create', '--repo', repo, '--title', title, '--body-file', file)
                require_current(settings, proposal)
                issues.append({'title': title, 'url': url})
            if not re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/issues/[0-9]+', url, re.I):
                raise ValueError('Suggestion issue URL does not match the configured repository')
            proposal['github_issue'] = {'state': 'published', 'repository': repo, 'url': url, 'updated': text.now()}
            save(proposal)
            result['published'].append({'id': proposal['id'], 'url': url})
        except Exception as exc:
            error = text.redact(str(exc), 300)
            if not isinstance(exc, ChangedInputs):
                proposal.setdefault('github_issue', {}).update(state='blocked', error=error, updated=text.now())
                save(proposal)
            result['blocked'].append({'id': proposal['id'], 'reason': error})
    if result['published']:
        refreshed = reconcile(settings, proposals=proposals)
        if any(refreshed.values()):
            for key, values in refreshed.items():
                result.setdefault('reconciled', {'closed': [], 'reopened': [], 'blocked': []})[key].extend(values)
    return result


def prepare(proposal, settings, existing=None):
    """Build a public commit from the remote base and a single validated blob."""
    from honey.rsi import patch
    skill = proposal.get('skill', '')
    if not re.fullmatch(r'[a-z][a-z0-9-]*', skill):
        raise ValueError('Publication requires a named skill')
    if (proposal.get('application') or {}).get('state') != 'applied':
        raise ValueError('Publication requires successful local sync')
    patch._validate_eval(proposal)
    if not proposal.get('source_snapshot'):
        raise ValueError('Publication requires an evaluated runtime snapshot')
    patch._check_runtime_snapshot(proposal, set())
    if git('status', '--porcelain', '--', *patch.RUNTIME_SURFACE):
        raise ValueError('Publication requires a clean runtime; local changes stay private')
    sha = proposal.get('patch_sha', '')
    if not re.fullmatch(r'[0-9a-f]{40,64}', sha):
        raise ValueError('Publication requires an exact evaluated commit')
    parents = git('rev-list', '--parents', '-n', '1', sha).split()
    if len(parents) != 2:
        raise ValueError('Publication requires a single-parent evaluated patch')
    base = settings['base']
    git('check-ref-format', 'refs/heads/' + base)
    if existing:
        base_sha = existing['base_sha']
        if not re.fullmatch(r'[0-9a-f]{40,64}', base_sha):
            raise ValueError('Invalid saved publication base')
    else:
        git('fetch', '--no-tags', 'origin', 'refs/heads/' + base)
        base_sha = git('rev-parse', 'FETCH_HEAD')
    if git('diff', '--name-only', base_sha, parents[1], '--', *patch.RUNTIME_SURFACE):
        raise ValueError('Remote runtime differs from evaluation baseline; re-evaluate first')
    target = f'skills/{skill}/SKILL.md'
    if git('diff', '--name-only', parents[1], sha, '--', *patch.RUNTIME_SURFACE) != target:
        raise ValueError('Evaluated patch changed unexpected runtime files')
    entry = git('ls-tree', sha, '--', target).split()
    if len(entry) != 4 or entry[:2] != ['100644', 'blob'] or entry[3] != target:
        raise ValueError('Published skill must be a regular file')
    # An isolated index cannot stage user files. No private commit becomes an ancestor.
    with tempfile.TemporaryDirectory(prefix='honey-publish-') as directory:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(directory, 'index'))
        git('read-tree', base_sha, env=env)
        git('update-index', '--add', '--cacheinfo', '100644', entry[2], target, env=env)
        tree = git('write-tree', env=env)
        title = f'fix(skills): improve {skill} workflow'
        if existing:
            # Rebuild the permitted tree. A saved SHA alone proves neither
            # its contents, its history nor the absence of private messages.
            public_sha = existing['sha']
            if (not re.fullmatch(r'[0-9a-f]{40,64}', public_sha)
                    or git('rev-list', '--parents', '-n', '1', public_sha).split() != [public_sha, base_sha]
                    or git('rev-parse', public_sha + '^{tree}') != tree
                    or git('log', '-1', '--format=%B', public_sha) != title):
                raise ValueError('Saved publication differs from the verified public commit')
            return existing
        public_sha = git('commit-tree', tree, '-p', base_sha, input=title + '\n')
    return {'state': 'prepared', 'sha': public_sha, 'source_sha': sha, 'base_sha': base_sha,
            'branch': 'rsi/publish-' + paths.safe_id(proposal['id']),
            'repository': settings['repository'], 'base': base, 'updated': text.now()}


def _matching_pr(prs, state):
    """A head name can also exist in forks, on another base, or in closed PRs."""
    if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], dict):
        raise ValueError('Publication PR is missing or ambiguous')
    pr = prs[0]
    repo = state['repository']
    owner = (pr.get('headRepositoryOwner') or {}).get('login', '')
    name = (pr.get('headRepository') or {}).get('name', '')
    if (pr.get('state') not in ('OPEN', 'MERGED') or pr.get('isDraft') is not False
            or pr.get('headRefOid') != state['sha'] or pr.get('headRefName') != state['branch']
            or pr.get('baseRefName') != state['base'] or pr.get('isCrossRepository') is not False
            or f'{owner}/{name}'.lower() != repo.lower()
            or not re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/pull/[1-9][0-9]*', pr.get('url', ''), re.I)):
        raise ValueError('Publication PR is closed, a draft or has a different repository, head, base or URL')
    return pr


def publish(proposal, settings, parents=None):
    require_current(settings, proposal, parents)
    remote_block = review.remote_block_reason(proposal, parents)
    if remote_block:
        raise ValueError(remote_block)
    if repository().lower() != settings['repository'].lower():
        raise ValueError('Publication origin changed; enable publication again to confirm it')
    state = proposal.get('publication') or {}
    retry = bool(state.get('sha'))
    if not retry:
        state = prepare(proposal, settings)
        require_current(settings, proposal, parents)
        proposal['publication'] = state
        save(proposal)  # Persist the exact commit before any network write.
    if (state['source_sha'] != proposal.get('patch_sha') or
            any(state[key] != settings[key] for key in ('repository', 'base'))):
        raise ValueError('Publication target or evaluated commit changed')
    branch, sha, repo = state['branch'], state['sha'], state['repository']
    if branch != 'rsi/publish-' + paths.safe_id(proposal['id']):
        raise ValueError('Publication branch does not match the proposal')
    args = ('pr', 'list', '--repo', repo, '--head', branch, '--state', 'all', '--json',
            'url,headRefOid,headRefName,headRepositoryOwner,headRepository,baseRefName,isCrossRepository,isDraft,state')
    prs = json.loads(gh(*args))
    require_current(settings, proposal, parents)
    if prs != []:
        _matching_pr(prs, state)
    if prs and prs[0]['state'] == 'MERGED':
        state.update(state='published', url=prs[0]['url'], updated=text.now())
        state.pop('error', None)
        save(proposal)
        return {'id': proposal['id'], 'url': state['url'], 'sha': sha}
    if retry:
        prepare(proposal, settings, existing=state)
    head_ref, base_ref = 'refs/heads/' + branch, 'refs/heads/' + state['base']
    refs = {ref: oid for oid, ref in (line.split() for line in git(
        'ls-remote', '--heads', 'origin', head_ref, base_ref).splitlines())}
    if refs.get(base_ref) != state['base_sha']:
        raise ValueError('Publication base changed since preparation')
    if head_ref in refs and refs[head_ref] != sha:
        raise ValueError('Publication branch changed remotely; refusing to overwrite it')
    if repository().lower() != repo.lower():
        raise ChangedInputs('Publication origin changed during preparation')
    require_current(settings, proposal, parents)
    if head_ref not in refs:
        git('push', 'origin', sha + ':' + head_ref)
    remote = git('ls-remote', '--heads', 'origin', head_ref).split()
    if not remote or remote[0] != sha:
        raise ValueError('Published head could not be verified')
    require_current(settings, proposal, parents)
    if not prs:
        # Only fixed metadata is sent; rationale, evidence and generated evals stay local.
        with tempfile.TemporaryDirectory(prefix='honey-pr-') as directory:
            body = os.path.join(directory, 'body.md')
            store.write_text(body, 'Updates one skill after local regression evaluation and successful plugin sync.\n\n'
                             'Only the skill file is published. Private session evidence and generated evaluation '
                             'prompts remain local. Local evaluation does not replace repository CI or review.\n')
            created = gh('pr', 'create', '--repo', repo, '--base', state['base'], '--head', branch,
                         '--title', 'fix(skills): improve ' + proposal['skill'] + ' workflow', '--body-file', body)
        prs = json.loads(gh(*args))
        if _matching_pr(prs, state)['url'] != created:
            raise ValueError('Publication PR URL does not match the created pull request')
        require_current(settings, proposal, parents)
    state.update(state='published', url=prs[0]['url'], updated=text.now())
    state.pop('error', None)
    save(proposal)
    return {'id': proposal['id'], 'url': state['url'], 'sha': sha}


def run(include_patches=True, suggestion_result=None):
    """Caller owns the RSI lock; publication failure never undoes local application."""
    settings = config()
    if not settings.get('enabled'):
        return {'skipped': 'publication disabled'}
    proposals = review.all_proposals()
    result = {'published': [], 'blocked': [], 'suggestions': (
        suggestions(settings, proposals=proposals) if suggestion_result is None else suggestion_result)}
    parents = review.parent_index(proposals)
    pending = [p for p in proposals if p.get('type') == 'skill_patch'
               and p.get('status') == 'applied' and (p.get('publication') or {}).get('state') != 'published']
    pending.sort(key=lambda p: (p.get('publication') or {}).get('updated', ''))
    for proposal in pending[:20] if include_patches else []:
        try:
            result['published'].append(publish(proposal, settings, parents))
        except Exception as exc:
            error = text.redact(str(exc), 300)
            if not isinstance(exc, ChangedInputs):
                proposal.setdefault('publication', {}).update(state='blocked', error=error, updated=text.now())
                save(proposal)
            result['blocked'].append({'id': proposal['id'], 'reason': error})
    if include_patches and settings.get('auto_merge') and settings == config():
        from honey.rsi import delivery
        result['delivery'] = delivery.run(settings)
    store.write_json(paths.path('state', 'publication-last.json'), dict(result, ts=text.now()))
    return result
