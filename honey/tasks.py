"""Bounded task intent and observed checks. These records never grant tool permissions."""
from __future__ import annotations

import json
import os
import re
import shlex

from honey import paths
from honey.hashing import sha256
from honey.rsi import store, text

REQUEST_LIMIT = 1500
TASK_ACTIONS = ('status', 'set', 'amend', 'verify', 'run', 'checkpoint', 'checkpoints', 'resume', 'handoff')
CHECKS = {'code': ['verification'], 'generic': ['verification'],
          'uninstall': ['application', 'helpers', 'startup', 'preserved-data'],
          'startup': ['startup']}
# Inspection is descriptive only; this classification never blocks edits.
INSPECT = re.compile(r"\b(read.only|only (?:tell|explain|inspect|review)|(?:first|just) tell|"
                     r"(?:recommendations?|suggestions?|advice|ideas|feedback|analysis|opinions?) only\b|"
                     r"no (?:code |file )?changes\b|without (?:changing|editing|modifying)\b|"
                     r"(?:do not|don't|never) (?:implement\b|fix\b|touch\b|(?:change|edit|modify) (?:any |the )?(?:files?|code|anything)\b|"
                     r"(?:change|edit|modify)\s*[.!?]?$))", re.I)
_VERBS = (r'implement|fix|build|create|add|write|refactor|update|rename|run|restart|install|change|edit|remove|'
          r'uninstall|delete|disable|enable|configure|commit|push|merge|deploy|ship|release|publish|apply|use|'
          r'replace|move|improve|redo|make')
ACTION = re.compile(r'\b(?:' + _VERBS + r')\b', re.I)
_FILLER = r'(?:(?:please|pls|ok(?:ay)?|yes|yeah|yep|sure|alright|now|then|so|and|also|just|bro|right)[,!.]?\s+)*'
# A confirmation, typos and trailing words included: "do it than", "go ahead and make these changes".
DIRECT_ACTION = re.compile(r'^\s*' + _FILLER + r"(?:do it|go ahead|go for it|proceed|ship it|let'?s (?:go|do it))\b", re.I)
IMPERATIVE = re.compile(r'^\s*' + _FILLER + r'(?:' + _VERBS + r')\b', re.I)
FOLLOWUP = re.compile(r'^\s*(?:also\b|but\b|no[, ]|that\b|it\b|same\b)', re.I)
QUESTION = re.compile(r'^\s*(?:what|why|how|which|when|where|who|tell me|explain|inspect|am i|is|are|did|does|'
                      r'do (?:i|we|you)|have (?:i|we|you)|should (?:i|we)|'
                      r'(?:can|could|would|will) you (?:tell|show|explain))\b|\?', re.I)
PROPOSED_ACTION = re.compile(r'^\s*(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:' + _VERBS + r')\b', re.I)
YES = re.compile(r'^\s*(?:yes|yep|yup|sure|okay|ok)(?:,? please)?[.!\s]*$', re.I)
CONFIRM = re.compile(r"^\s*(?:yes[, ]+\s*)?(?:please\s+)?(?:go ahead|go for it|do it|let['’]s do it)[.!\s]*$", re.I)
ADDITION = re.compile(r'^\s*(?:please\s+)?(?:also|additionally|in addition)\b[\s,:]*', re.I)
NAME = re.compile(r'^[a-z][a-z0-9-]{0,39}$')


def _uninstall_request(prompt):
    """Infer removal from its target; UI nouns and location text are not apps."""
    from honey import recall
    body = recall.prose(prompt)
    # The operation must be unquoted, but its operand may be a quoted path.
    for action in re.finditer(r'\b(remove|uninstall)(?=\s)', recall.mask_quotes(body), re.I):
        target = re.split(r'[!?;\n]|\.(?:\s|$)|\s+(?:from|in|on|and|then|with)\b',
                          body[action.end():], maxsplit=1, flags=re.I)[0]
        target = re.sub(r'\bcompletely\b', '', target, flags=re.I).strip(' ,\"\'')
        # These words identify an interface edit even in phrases like "uninstall menu item".
        if re.search(r'\b(button|logo|icon|sidebar|label|menu|dialog|page|header|footer|link|option)\b', target, re.I):
            continue
        if action[1].lower() == 'uninstall' and target:
            return True
        if (re.search(r'(?:\.app|\bapps?|\bapplications?|\bsoftware)$', target, re.I)
                or re.match(r'(?:(?:the|this|that|all)\s+)?(?:apps?|applications?|software)\s+\S+', target, re.I)):
            return True
    return False


def _absolute(path, cwd):
    return os.path.abspath(os.path.join(cwd, os.path.expanduser(path)))


def constraints(values):
    if not isinstance(values, (tuple, list)) or len(values) > 12:
        raise ValueError('provide at most 12 task constraints')
    cleaned = []
    for value in values:
        if not isinstance(value, str) or len(value) > 300:
            raise ValueError('each constraint must be text of at most 300 characters')
        value = text.redact(' '.join(value.split())).strip()
        if not value:
            raise ValueError('task constraints must contain text')
        cleaned.append(value)
    return cleaned


def create(state, request, mode, operation, cwd, targets=(), checks=None, approved=(), read_only=False,
           task_constraints=(), contract=None):
    task = {'id': text.short_id('t' + str(state.get('turn', 0))),
            'mode': mode, 'read_only': read_only, 'operation': operation, 'request': text.redact(request, REQUEST_LIMIT),
            'cwd': os.path.abspath(cwd), 'targets': list(targets)[:20],
            'approved_actions': list(approved)[:10], 'constraints': constraints(task_constraints),
            'checks': list(checks if checks is not None else CHECKS[operation])[:12] if mode == 'execute' else [],
            'mutation': 0, 'evidence': {}, 'calls': [], 'seen_calls': [], 'check_outcomes': {}}
    if contract is not None:
        for field in ('requirements', 'scope_revision', 'scope_incomplete'):
            if field in contract:
                task[field] = contract[field]
    elif mode == 'execute' and task['request'].strip():
        task['scope_revision'] = 1
        task['requirements'] = []
        _include(task, task['request'], operation, initial=True)
    if len(request or '') > REQUEST_LIMIT:
        task['scope_incomplete'] = True
    state['task'] = task
    return task


def _include(task, request, operation, *, initial=False):
    # Use the same list parser as the CLI. Each extra requirement has its own
    # named check, so a generic successful command can never satisfy everything.
    from honey import runbook
    titles = runbook.asks(request)
    if '\n' in request:
        from honey import recall
        marked = re.findall(r'^[ \t]*(?:\d{1,2}[.)]|[-*•])[ \t]+\S', recall.action_text(request), re.M)
        if len(marked) > 9 or titles and len(titles) != len(marked):
            task['scope_incomplete'] = True
    rows = task['requirements']
    for title in titles or [request]:
        ident = 'ask-' + str(len(rows) + 1)
        if initial and not rows:
            checks = list(task['checks'])
        else:
            checks = CHECKS[operation] if operation in ('uninstall', 'startup') else [ident]
            if len(task['checks']) + len(checks) > 12 or set(checks).intersection(task['checks']):
                task['scope_incomplete'] = True
                return
            task['checks'].extend(checks)
        rows.append(dict(id=ident, title=title, checks=checks, operation=operation, revision=1))


def _append(task, request, operation):
    if not task.get('requirements'):
        task['requirements'] = []
        _include(task, task.get('request') or 'Previous task', task['operation'], initial=True)
    task['scope_revision'] = task.get('scope_revision', 1) + 1
    full = task['request'] + '\n' + request
    task['request'] = text.redact(full, REQUEST_LIMIT)
    if len(full) > REQUEST_LIMIT:
        task['scope_incomplete'] = True
    else:
        _include(task, text.redact(request, REQUEST_LIMIT), operation)
    # Prior checks are still scoped to their original requirements. Freshness
    # (including filesystem snapshots) is resolved lazily by missing().
    task['evidence'] = {k: v for k, v in task.get('evidence', {}).items()
                        if isinstance(v, dict) and v.get('success') is True and k in task['checks']}
    if operation in ('uninstall', 'startup'):
        task['operation'] = operation
    task['calls'] = []
    task['approved_actions'] = []
    task.pop('latest_attempts', None)


def imperative(prompt):
    return bool(DIRECT_ACTION.match(prompt)) or any(
        IMPERATIVE.match(re.sub(r'^\s*(?:\d{1,2}\)|[-*•])\s+', '', part))
        for part in re.split(r'[.?!\n;]+', prompt))


def advance(ctx, prompt):
    """Keep explicit continuations; a fresh request starts with no prior proof or authority."""
    from honey import intent, recall
    from honey.rsi import signals
    old = ctx.state.get('task')
    if (not isinstance(old, dict) or old.get('mode') not in ('inspect', 'execute')
            or not isinstance(old.get('checks'), list) or not isinstance(old.get('approved_actions'), list)
            or any(not isinstance(action, str) for action in old['approved_actions'])):
        old = None
    request, prompt = prompt, recall.action_text(prompt)
    if old and not prompt.strip():
        return
    explicit = not prompt.strip() or bool(INSPECT.search(prompt))
    status = intent.status_check(prompt)
    action = imperative(ADDITION.sub('', prompt)) and not status
    question = not action and bool(intent.TIMING.fullmatch(prompt) or status
                                   or QUESTION.search(prompt) or intent.question_only(prompt))
    resume = bool(intent.CONTINUE.fullmatch(prompt))
    yes = bool(YES.fullmatch(prompt))
    continuation = resume or yes or bool(set(signals.classify(prompt)) & {'continue', 'accept'})
    # "Continue" preserves mode. A bare "yes" confirms only a proposed action, never an advice request.
    confirm = (old and old['mode'] == 'inspect' and not old.get('read_only', True)
               and (yes or CONFIRM.fullmatch(prompt)) and isinstance(old.get('request'), str)
               and PROPOSED_ACTION.match(old['request']) and not intent.status_check(old['request']))
    if confirm:
        confirmed = create(ctx.state, old['request'], 'execute', old['operation'], old['cwd'], old['targets'],
               task_constraints=old.get('constraints', []))
        if old.get('scope_incomplete'):
            confirmed['scope_incomplete'] = True
        ctx.dirty = True
        return
    has_action = action or bool(ACTION.search(prompt))
    held = bool(old) and old['mode'] == 'inspect' and old.get('read_only', True) and not has_action
    side_question = status or question and not PROPOSED_ACTION.match(prompt)
    restriction = not action and bool(recall.RESTRICTION.match(prompt) or recall.directives(prompt))
    if old and not explicit and (side_question or held or restriction or
                                 (continuation or FOLLOWUP.match(prompt)) and not action and not (old['mode'] == 'inspect' and has_action)):
        for approval in list(old['approved_actions']):
            if re.search(r"\b(?:no|not|never|don't|without)\s+(?:\w+\s+){0,2}" + re.escape(approval) + r'\b', prompt, re.I):
                old['approved_actions'].remove(approval)
                ctx.dirty = True
        return
    mode = 'inspect' if explicit or question or restriction or continuation and not has_action else 'execute'
    operation = ('uninstall' if re.search(r'\b(?:remove|uninstall)\b', prompt, re.I) and _uninstall_request(request)
                 else 'startup' if re.search(r'\b(startup|login items?)\b', prompt, re.I)
                 else 'code' if re.search(r'\b(fix|implement|code|parser|function|bug|refactor|build)\b', prompt, re.I)
                 else 'generic')
    if (old and old['mode'] == mode == 'execute' and action and ADDITION.match(prompt)
            and old.get('cwd') == (ctx.payload.get('cwd') or os.getcwd())):
        _append(old, request, operation)
        ctx.dirty = True
        return
    # Descriptive only. Neither native permissions nor the safety guard consults this as approval.
    approved = [a for a in ('commit', 'push', 'merge', 'deploy', 'remove', 'disable')
                if mode == 'execute' and re.search(r'\b' + a + r'\b', prompt, re.I)
                and not re.search(r"\b(?:no|not|never|don't|without)\s+(?:\w+\s+){0,2}" + a + r'\b', prompt, re.I)]
    create(ctx.state, request, mode, operation, ctx.payload.get('cwd') or os.getcwd(), approved=approved,
           read_only=explicit)
    ctx.dirty = True


_ENV_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_.:,-]*$')
_SAFE_READ_EXES = frozenset((
    'cat', 'head', 'tail', 'ls', 'stat', 'wc', 'du', 'df', 'pwd', 'readlink', 'pgrep', 'test', 'true', 'false',
    'cut', 'uniq', 'tr', 'basename', 'dirname', 'which', 'file', 'jq', 'ps', 'uname', 'id', 'whoami', 'date',
    'echo', 'printf',
))
_CHECK_EXES = frozenset(('pytest', 'py.test', 'unittest', 'tsc', 'eslint', 'vitest', 'jest', 'mypy', 'pyright', 'flake8', 'oxlint'))
_FIND_UNSAFE = frozenset(('-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprintf', '-fls'))
_GH_READ_SUBS = {'pr': {'view', 'list', 'diff', 'checks', 'status'},
                 'issue': {'view', 'list', 'status'},
                 'run': {'view', 'list'},
                 'repo': {'view'}}


def _safe_rel_cd(words):
    """True for `cd <relative-subdir>` that stays strictly inside the current workspace."""
    if len(words) != 2 or words[0] != 'cd':
        return False
    target = words[1]
    if not target or target.startswith(('/', '~', '-')) or re.match(r'^[A-Za-z]:', target):
        return False
    return '..' not in target.replace('\\', '/').split('/')


def _strip_stderr_redirects(words):
    """Remove harmless `2>&1` and `2>/dev/null` redirections without touching stdout redirects."""
    out, i, n = [], 0, len(words)
    while i < n:
        if i + 2 < n and words[i] == '2' and words[i + 1] == '>&' and words[i + 2] == '1':
            i += 3
            continue
        if i + 2 < n and words[i] == '2' and words[i + 1] == '>' and words[i + 2] == '/dev/null':
            i += 3
            continue
        out.append(words[i])
        i += 1
    return out


_NO_CHECK_FLAGS = frozenset(('--help', '-h', '--version', '-V', '--collect-only', '--collectonly',
                             '--dry-run', '--no-run', '--listTests', '--showConfig', '--exec-path'))


def _single_command_kind(words, _depth=0):
    if not words or _depth > 2:
        return None
    while len(words) > 1 and _ENV_ASSIGN.match(words[0]):
        words = words[1:]
    exe, args = re.sub(r'\.(?:exe|cmd|bat)$', '', re.split(r'[\\/]', words[0])[-1], flags=re.I), words[1:]
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', exe.lower()):
        exe = 'python3'
    if exe in ('python', 'python3') and args and os.path.abspath(args[0]) == os.path.join(paths.REPO, 'bin', 'honey'):
        exe, args = 'honey', args[1:]
    if exe == 'honey':
        if args[:1] in (['doctor'], ['status'], ['delusional']) or args[:2] == ['experiment', 'compare']:
            return 'read'
        if len(args) > 1 and args[0] == 'task' and args[1] in TASK_ACTIONS:
            return 'read'  # bookkeeping changes evidence, not the task's target state
        if len(args) > 1 and args[0] == 'run':
            if args[1] in ('status', 'next', 'lessons', 'handoff', 'check'):
                return 'read'  # an explicit integration check records its own evidence
            if args[1] in ('start', 'amend', 'reconcile', 'claim', 'dispatch', 'renew', 'fail', 'retry', 'pause', 'resume',
                           'cancel', 'deliver', 'finish', 'feedback', 'forget'):
                return 'state'  # changes coordination or delivery state, never the source tree
    # A redirected project/test path needs an explicitly mapped check, not automatic credit.
    external = any(a.split('=', 1)[-1].startswith(('/', '../', '~/', '..\\')) or re.match(r'[A-Za-z]:[\\/]', a.split('=', 1)[-1])
                   or a.split('=', 1)[0] in ('-C', '--cwd', '--prefix', '--directory', '--rootdir', '--git-dir', '--work-tree')
                   for a in args)
    no_check = any(a in _NO_CHECK_FLAGS or '..' in a.replace('\\', '/').split('/') for a in args)
    if exe == 'go' and any(a.split('=', 1)[0] in ('-list', '-n') for a in args):
        no_check = True
    check = None if external or no_check else 'check'
    if exe in ('uv', 'poetry', 'pipenv') and args[:1] == ['run'] and len(args) > 1:
        return check if _single_command_kind(args[1:], _depth + 1) == 'check' else None
    if exe in ('npx', 'pnpx', 'bunx'):
        inner = [a for a in args if a not in ('--no', '--no-install')]
        if inner and inner[0] in _CHECK_EXES:
            return check
        if inner[:2] in (['playwright', 'test'], ['biome', 'check'], ['biome', 'lint'], ['astro', 'check'], ['next', 'lint']) or inner[:1] == ['svelte-check']:
            return check
    if exe in _CHECK_EXES:
        return check
    if exe == 'biome' and args[:1] in (['check'], ['lint']):
        return check
    if exe in ('python', 'python3') and (
            args[:2] in (['-m', 'pytest'], ['-m', 'unittest'], ['-m', 'mypy'])
            or args[:3] == ['-m', 'ruff', 'check']
            or args[:2] in (['manage.py', 'test'], ['manage.py', 'check'])
            or args and re.match(r'^(?:\./)?tests/[^ ]+\.py$', args[0])):
        return check
    if exe in ('npm', 'pnpm', 'yarn', 'bun') and args and (
            args[0] in ('test', 'lint', 'typecheck', 'check', 'build')
            or len(args) > 1 and args[0] == 'run' and args[1] in ('test', 'lint', 'typecheck', 'check', 'build')):
        return check
    if (exe == 'cargo' and args[:1] in (['test'], ['check'], ['clippy'])
            or exe == 'go' and args[:1] in (['test'], ['vet'])
            or exe == 'ruff' and args[:1] == ['check']
            or exe in ('make', 'just') and args[:1] in (['test'], ['check'], ['lint'], ['typecheck'])):
        return check
    if exe == 'git':
        direct_diff = args[:1] == ['diff']
        while args and args[0].startswith('-'):
            n = 2 if args[0] in ('-C', '-c', '--git-dir', '--work-tree') else 1
            args = args[n:]
        options = args[:args.index('--')] if '--' in args else args
        if direct_diff and '--check' in options and not any(a.startswith('--output') for a in options):
            return check
        if args and args[0] in ('apply', 'checkout', 'restore', 'reset', 'clean', 'merge', 'rebase', 'cherry-pick'):
            return 'mutation'
        if args and args[0] in ('status', 'diff', 'log', 'show', 'ls-files', 'rev-parse') and not any(a.startswith('--output') for a in args):
            return 'read'
        if args[:1] == ['branch'] and all(a in ('--list', '--show-current', '-a', '--all', '-r', '--remotes', '-v', '-vv') for a in args[1:]):
            return 'read'
    if exe == 'gh' and len(args) >= 2 and args[0] in _GH_READ_SUBS and args[1] in _GH_READ_SUBS[args[0]]:
        return 'read'
    if exe in ('rm', 'mv', 'cp', 'mkdir', 'rmdir', 'touch', 'install'):
        return 'mutation'
    if exe in ('sed', 'perl') and any(a == '-i' or a.startswith('-i') or a == '--in-place' for a in args):
        return 'mutation'
    if exe == 'sed' and not any(a in ('-f', '--file') or a.startswith(('-f', '--file=')) for a in args):
        # Allow read-only sed slicing (e.g. `sed -n '1,60p' file`), reject write/exec scripts.
        scripts = [args[i + 1] for i, a in enumerate(args) if a == '-e' and i + 1 < len(args)]
        if not scripts:
            positional = [a for a in args if not a.startswith('-')]
            scripts = positional[:1]
        if scripts and not any(re.search(r'(?:^|[;\s])(?:w|e)\b', s) for s in scripts):
            return 'read'
    if exe == 'find' and not any(a in _FIND_UNSAFE for a in args):
        return 'read'
    if exe == 'sort' and not any(a == '-o' or a.startswith(('-o', '--output')) for a in args):
        return 'read'
    if exe == 'command' and args[:1] == ['-v']:
        return 'read'
    if exe in _SAFE_READ_EXES:
        return 'read'
    if exe in ('rg', 'grep') and not any(a.startswith(('--pre', '--hostname-bin')) for a in args):
        return 'read'
    if exe == 'launchctl' and args[:1] in (['print'], ['list'], ['print-disabled']):
        return 'read'
    return None


def check_argv(argv):
    """No shell is involved. Quoted operators are arguments and can never start a second command."""
    if (not argv or any(not isinstance(a, str) or '\0' in a or '\n' in a or '\r' in a
                        or re.fullmatch(r'[;&|<>()]+', a)
                        for a in argv)):
        return False
    return _single_command_kind(list(argv)) == 'check'


def command_kind(command):
    """Recognize direct check/mutation commands and safe read/&& check chains; arbitrary code stays unknown."""
    if not isinstance(command, str) or any(c in command for c in ('\n', '\r', '$', '`')):
        return None
    if re.search(r"""['"\\][;&|<>]""", command):
        return None  # Shlex otherwise turns a quoted operator into a chain separator.
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = _strip_stderr_redirects(list(lexer))
    except ValueError:
        return None
    if not words:
        return None
    segments, ops, current = [], [], []
    for w in words:
        if re.fullmatch(r'[;&|<>()]+', w):
            if w not in ('|', '&&', ';') or not current:
                return None  # redirections, subshells, backgrounding and `||` stay unknown
            segments.append(current)
            ops.append(w)
            current = []
        else:
            current.append(w)
    if not current:
        return None
    segments.append(current)
    if len(segments) == 1:
        return _single_command_kind(segments[0])
    kinds = ['cd' if _safe_rel_cd(seg) else _single_command_kind(seg) for seg in segments]
    if any(k is None or k == 'mutation' for k in kinds):
        return None
    # Pure read-only pipelines/chains never mutate the workspace or invalidate verification proof.
    if all(k in ('read', 'cd') for k in kinds) and 'read' in kinds:
        return 'read'
    # Strict `&&` chains fail closed if any step fails; pipes/semicolons can mask a check's exit code.
    if all(op == '&&' for op in ops) and 'check' in kinds and all(k in ('check', 'read', 'cd') for k in kinds):
        return 'check'
    return None


def mutation(event):
    return event.get('kind') == 'edit' or command_kind(event.get('command')) == 'mutation'


def _outcome(task, fingerprint, status):
    outcomes = task.setdefault('check_outcomes', {})
    outcomes[fingerprint] = status
    if len(outcomes) > 40:
        task['check_overflow'] = True
        del outcomes[next(iter(outcomes))]
    # A rerun withdraws every name linked to that command, leaving independent checks intact.
    for name, proof in list(task['evidence'].items()):
        if proof.get('fingerprint') == fingerprint:
            del task['evidence'][name]


def _tracked(task, command):
    return (command_kind(command) == 'check'
            or sha256((command or '').encode()).hexdigest() in task.get('check_outcomes', {}))


def _may_change(task, event):
    if event.get('kind') in ('edit', 'opaque'):
        return True
    if event.get('kind') != 'shell':
        return False
    cmd = event.get('command')
    kind = command_kind(cmd)
    return kind == 'mutation' or kind is None and not _tracked(task, cmd)


def _invalidate(ctx, task, preserve_runner=False):
    task['mutation'] += 1
    if not preserve_runner:
        task['source_mutation'] = task['mutation']
    task['evidence'] = {name: proof for name, proof in task['evidence'].items()
                        if preserve_runner and proof.get('source') == 'runner'}
    ctx.dirty = True


def _in_workspace(path, cwd):
    """Compare checkout roots, including nested worktrees and subdirectories."""
    def root(value):
        while not os.path.lexists(os.path.join(value, '.git')):
            parent = os.path.dirname(value)
            if parent == value:
                return None
            value = parent
        return value

    path, cwd = (os.path.normcase(os.path.realpath(v)) for v in (path, cwd))
    checkout, target = root(cwd), root(path)
    if checkout or target:
        return checkout == target
    try:
        return os.path.commonpath([path, cwd]) == cwd
    except ValueError:  # Different Windows drives.
        return False


def child_mutation(ctx, event):
    """A child can invalidate shared proof. Its own successful checks cannot certify the parent."""
    task = ctx.state.get('task')
    if not task or event.get('kind') not in ('edit', 'shell', 'opaque'):
        return
    cmd = event.get('command') or ''
    if event['kind'] == 'shell' and command_kind(cmd) in ('read', 'check', 'state'):
        return
    cwd = _absolute(event.get('cwd') or task['cwd'], task['cwd'])
    files = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', cmd, re.M)
    files = files or [event.get('path') or cwd]
    if event['kind'] == 'shell' and not _in_workspace(cwd, task['cwd']):
        # A worker in a separate checkout can still explicitly target the shared one.
        try:
            words = shlex.split(cmd, posix=os.name != 'nt')
        except ValueError:
            words = []
        for word in words[1:]:
            path = word.split('=', 1)[-1].strip('"\'')
            if os.path.isabs(path) or path.startswith(('../', '..\\', '~/')):
                files.append(path)
    if any(_in_workspace(_absolute(path, cwd), task['cwd']) for path in files):
        _invalidate(ctx, task)
        ctx.state['edited'] = True


def begin_attempt(task, fingerprint, call_id):
    """Start order, not completion order, owns the outcome of each command."""
    attempts = task.setdefault('latest_attempts', {})
    attempts.pop(fingerprint, None)
    attempts[fingerprint] = call_id
    if len(attempts) > 80:
        del attempts[next(iter(attempts))]


def start_tool(ctx, event):
    """Remember task/generation before a tool runs, including across a later task change."""
    task = ctx.state.get('task')
    if not task or event.get('kind') != 'shell':
        return
    call_id = event.get('call_id')
    fingerprint = sha256(event['command'].encode()).hexdigest()
    local = _absolute(event.get('cwd') or ctx.payload.get('cwd') or task['cwd'], task['cwd']) == task['cwd']
    if call_id:
        starts = ctx.state.setdefault('tool_starts', {})
        if call_id in starts or call_id in task['seen_calls']:
            return
        starts[call_id] = {'task': task['id'], 'mutation': task['mutation'],
                           'turn': ctx.state.get('turn', 0), 'task_revision': task.get('scope_revision'),
                           'fingerprint': fingerprint, 'local': local}
        if len(starts) > 80:
            ctx.state['tool_start_overflow'] = True
            del starts[next(iter(starts))]
    if local:
        begin_attempt(task, fingerprint, call_id)
        if _tracked(task, event['command']):
            _outcome(task, fingerprint, 'unknown')
    ctx.dirty = True


def record_tool(ctx, event):
    task = ctx.state.get('task')
    if not task:
        return
    call_id = event.get('call_id')
    if call_id and call_id in task['seen_calls']:
        return
    cmd = event.get('command') or ''
    fingerprint = sha256(cmd.encode()).hexdigest()
    cwd = _absolute(event.get('cwd') or ctx.payload.get('cwd') or task['cwd'], task['cwd'])
    start = ctx.state.get('tool_starts', {}).get(call_id)
    if (not call_id and event.get('kind') == 'shell' and event.get('exit_code') == 0
            and not event.get('error') and task['check_outcomes'].get(fingerprint) in ('unknown', 'failed')):
        # Without an ID a completion cannot be matched to an outstanding attempt or prove a retry.
        return
    if start and (start['task'] != task['id'] or start.get('fingerprint') != fingerprint
                  or start.get('local') != (cwd == task['cwd'])
                  or start['local'] and task.get('latest_attempts', {}).get(fingerprint) != call_id):
        # An obsolete check cannot supersede newer evidence. A late edit still
        # changes the workspace even if a newer call finished first.
        if _may_change(task, event) and _in_workspace(cwd, task['cwd']):
            _invalidate(ctx, task)
        if event.get('completed'):
            ctx.state['tool_starts'].pop(call_id, None)
            task['seen_calls'] = (task['seen_calls'] + [call_id])[-80:]
            ctx.dirty = True
        return
    if event.get('kind') == 'shell' and not start:
        # Some hosts deliver only a PostToolUse, possibly incomplete first.
        start_tool(ctx, event)
    # Starting an unverified rerun cannot preserve an earlier claim that this check passed.
    if event.get('kind') == 'shell' and event.get('exit_code') is None and not event.get('error'):
        if not _tracked(task, cmd) and command_kind(cmd) not in ('read', 'state'):
            _invalidate(ctx, task)
        return
    if call_id:
        task['seen_calls'] = (task['seen_calls'] + [call_id])[-80:]
    before_mutation = task['mutation']
    if _may_change(task, event):
        _invalidate(ctx, task, preserve_runner=event.get('kind') == 'opaque' and not event.get('failed'))
        if event.get('path'):
            target = _absolute(event['path'], task['cwd'])
            if target not in task['targets'] and len(task['targets']) < 20:
                task['targets'].append(target)
                task.setdefault('observed_targets', []).append(target)
    ctx.state.get('tool_starts', {}).pop(call_id, None)
    fresh = (start['mutation'] == before_mutation if start is not None
             else not ctx.state.get('tool_start_overflow'))
    check = _tracked(task, cmd) and cwd == task['cwd']
    good = (event.get('exit_code') == 0 and not event.get('error') and event.get('supported')
            and cwd == task['cwd'] and fresh and not (check and ownership_lost(ctx.state)))
    item = {'id': call_id, 'mutation': task['mutation'], 'success': bool(good),
            'command': text.redact(cmd, 160), 'fingerprint': fingerprint, 'cwd': cwd}
    if good and check:
        from honey import check_quality
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        if check_argv(argv):
            output = next((ctx.payload[k] for k in ('tool_response', 'tool_result', 'result') if k in ctx.payload), '')
            if isinstance(output, dict):
                output = '\n'.join(v for k, v in output.items() if k in ('stdout', 'stderr', 'output') and isinstance(v, str))
            lines = output[-20000:].splitlines() if isinstance(output, str) else ()
            item.update(check_quality.observe(check_quality.kind(argv, cwd), 0, lines))
            good = item['success'] = check_quality.reusable(dict(item, exit_code=0))
    if call_id:
        task['calls'] = (task['calls'] + [item])[-40:]
    if check:
        _outcome(task, item['fingerprint'], 'passed' if good else 'failed')
        if good and 'verification' in task['checks']:
            task['evidence']['verification'] = item
    ctx.dirty = True


def _observed_path(path, observation):
    if not isinstance(path, str) or not os.path.isabs(path) or observation not in ('present', 'absent'):
        return False
    try:
        (os.lstat if observation == 'absent' else os.stat)(path)
        return observation == 'present'
    except (FileNotFoundError, NotADirectoryError):
        return observation == 'absent'
    except (OSError, ValueError):
        return False


def _fresh(task, proof, outcomes):
    if not isinstance(proof, dict) or proof.get('success') is not True:
        return False
    if not isinstance(task.get('cwd'), str) or not os.path.isabs(task['cwd']):
        return False
    if 'source' in proof:
        from honey import verification
        return verification.valid(task, proof)
    if (type(task.get('mutation')) is not int or type(proof.get('mutation')) is not int or
            proof['mutation'] != task['mutation']):
        return False
    if 'observation' in proof or 'path' in proof:
        target = proof.get('path')
        return target in task.get('targets', []) and _observed_path(target, proof.get('observation'))
    fingerprint = proof.get('fingerprint')
    return (proof.get('cwd') == task.get('cwd') and isinstance(fingerprint, str)
            and outcomes.get(fingerprint) == 'passed')


def ownership_lost(state):
    """Previously saved or recovered work can be superseded in another session."""
    task, info = state.get('task'), state.get('automation')
    if not isinstance(task, dict):
        return False
    if (not isinstance(info, dict) or not task.get('id')
            or task['id'] not in (info.get('saved_task'), info.get('resumed_task'))):
        return False
    from honey import automatic
    return not automatic.owns(state)


def missing(state):
    if not isinstance(state, dict):
        return ['invalid-task-record']
    task = state.get('task')
    if task is None or isinstance(task, dict) and task.get('mode') == 'inspect':
        return []
    if not isinstance(task, dict) or task.get('mode') != 'execute':
        return ['invalid-task-record']
    checks = task.get('checks')
    if (not isinstance(checks, list) or not checks or len(checks) > 12
            or any(not isinstance(name, str) or not NAME.fullmatch(name) for name in checks)):
        return ['invalid-task-checks']
    evidence = task.get('evidence', {})
    outcomes = task.get('check_outcomes', {})
    if (not isinstance(evidence, dict) or not isinstance(outcomes, dict)
            or not isinstance(task.get('targets', []), list)):
        return list(checks) + ['invalid-check-history']
    if ownership_lost(state):
        return list(checks) + ['recovery-ownership-lost']
    pending = [name for name in checks if not _fresh(task, evidence.get(name), outcomes)]
    if any(status != 'passed' for status in outcomes.values()):
        pending.append('failed-or-incomplete-check')
    if task.get('scope_incomplete'):
        pending.append('scope-incomplete')
    if task.get('check_overflow'):
        pending.append('check-history-overflow (start an explicit bounded task)')
    return pending


def declared_targets(task):
    # Observed edits are inputs to freshness, not changes to the user's request.
    return [p for p in task.get('targets', []) if p not in task.get('observed_targets', [])]


def _amend(state, a):
    from honey import scope
    task = state.get('task')
    contract = scope.from_task(task)
    if (ownership_lost(state) or not contract.get('requirements') or contract.get('scope_incomplete')
            or task.get('id') != a.task_id or contract['scope_revision'] != a.revision):
        raise ValueError('a current execution task with matching --task-id and --revision is required')
    row = next((r for r in contract['requirements'] if r['id'] == a.requirement), None)
    if (not row or row['operation'] not in ('code', 'generic') or not a.request
            or not a.request.strip() or len(a.request) > 300 or '\n' in a.request):
        raise ValueError('choose an existing software --requirement and a one-line --request up to 300 characters')
    row.update(title=text.redact(a.request.strip(), 300), revision=row['revision'] + 1)
    request = '\n'.join(r['title'] for r in contract['requirements'])
    if len(request) > REQUEST_LIMIT:
        raise ValueError('amended request exceeds the task limit')
    task.update(request=request, requirements=contract['requirements'], scope_revision=a.revision + 1,
                calls=[], approved_actions=[])
    task.pop('latest_attempts', None)
    for name in row['checks']:
        task['evidence'].pop(name, None)


def main(argv):
    import argparse
    from honey import local
    p = argparse.ArgumentParser(prog='honey task')
    p.add_argument('action', choices=TASK_ACTIONS)
    local.session_args(p)
    p.add_argument('--name', help='immutable checkpoint name')
    p.add_argument('--task-id', help='task amend: the expected task ID')
    p.add_argument('--requirement', help='task amend: the existing ask ID')
    p.add_argument('--revision', type=int, help='task amend: the expected scope_revision')
    p.add_argument('--mode', choices=['inspect', 'execute'])
    p.add_argument('--cwd', help='bind a task contract to its actual workspace')
    p.add_argument('--request', help='task set: a nonempty summary of at most 300 characters')
    p.add_argument('--operation', choices=list(CHECKS), default='generic')
    p.add_argument('--target', action='append', default=[])
    p.add_argument('--check', action='append', default=[])
    limits = p.add_mutually_exclusive_group()
    limits.add_argument('--constraint', action='append', default=[], help='task set: scope to retain across compaction')
    limits.add_argument('--clear-constraints', action='store_true', help='task set: remove carried constraints')
    p.add_argument('--tool-call')
    p.add_argument('--absent')
    p.add_argument('--present')
    separator = argv.index('--') if '--' in argv else len(argv)
    command = argv[separator + 1:] if separator < len(argv) else []
    a = p.parse_args(argv[:separator])
    try:
        sid = local.session_id(a)
        file = local.session_file(a.agent, sid) if sid or a.action != 'checkpoints' else None
        if a.name is not None and a.action not in ('checkpoint', 'resume'):
            p.error('--name applies to checkpoint or resume')
        if a.action == 'amend':
            if (a.mode or a.cwd or a.target or a.check or a.constraint or a.clear_constraints or a.tool_call
                    or a.absent or a.present or '--operation' in argv[:separator]):
                p.error('amend changes only one requirement title')
        elif a.requirement is not None or a.revision is not None or a.task_id is not None:
            p.error('--requirement and --revision apply to task amend')
        if (a.constraint or a.clear_constraints or a.request is not None) and a.action not in ('set', 'amend'):
            p.error('--constraint, --clear-constraints and --request apply to task set')
        if command and a.action != 'run':
            p.error('commands are accepted only by task run')
        if a.action == 'handoff':
            from honey import scope
            view = scope.handoff(local.read_session(file))
            print(json.dumps(view, indent=2) if a.json else scope.markdown(view))
            return 0
        if a.action in ('checkpoint', 'checkpoints', 'resume'):
            from honey import checkpoints
            result = checkpoints.operate(a, file)
            if a.json:
                print(json.dumps(result, indent=2))
            elif a.action == 'checkpoints':
                print('\n'.join(c['name'] for c in result['checkpoints']) or 'No checkpoints in this workspace.')
            else:
                print(('Saved ' if a.action == 'checkpoint' else 'Resumed ') + result['name'])
            return 0
        if a.action in ('run', 'status'):
            return _operate(a, file, command)
        with store.session_lock(file):
            return _operate(a, file, command)
    except (ValueError, OSError) as exc:
        p.exit(2, f'honey task: {exc}\n')


def _operate(a, file, command):
    from honey import local
    state = local.read_session(file)
    task = state.get('task')
    if task is not None and not isinstance(task, dict):
        raise ValueError('invalid active task record')
    try:
        if a.action == 'run':
            from honey import verification
            if len(a.check) != 1:
                raise ValueError('Choose exactly one required check')
            return verification.run(file, a.check[0], command)
        if a.action == 'amend':
            _amend(state, a)
        elif a.action == 'set':
            if not a.mode:
                raise ValueError('--mode is required')
            if len(a.check) > 12 or len(a.target) > 20:
                raise ValueError('a bounded task allows at most 12 required checks and 20 targets')
            if len(set(a.check)) != len(a.check) or any(not NAME.fullmatch(c) for c in a.check):
                raise ValueError('check names must be short lowercase identifiers')
            cwd = os.path.abspath(os.path.expanduser(a.cwd)) if a.cwd else (task or {}).get('cwd') or os.getcwd()
            if not os.path.isdir(cwd):
                raise ValueError('task workspace must be an existing directory')
            if a.request is not None and (not text.redact(a.request).strip() or len(a.request) > 300):
                raise ValueError('--request must be nonempty text of at most 300 characters')
            old_cwd = (task or {}).get('cwd')
            same_workspace = isinstance(old_cwd, str) and (
                os.path.normcase(os.path.realpath(old_cwd)) == os.path.normcase(os.path.realpath(cwd)))
            carried = (task or {}).get('constraints', []) if same_workspace and not a.clear_constraints else []
            request = a.request if a.request is not None else (task or {}).get('request', '')
            approved = (task or {}).get('approved_actions', []) if same_workspace and a.request is None else ()
            contract, checks = None, a.check
            if same_workspace and a.request is None and a.mode == 'execute' and task.get('requirements'):
                from honey import scope
                contract = scope.from_task(task)
                if checks:
                    contract['requirements'][0]['checks'] = checks
                    contract['checks'] = [c for row in contract['requirements'] for c in row['checks']]
                    contract = scope.validate(contract)
                checks = contract['checks']
            task = create(state, request, a.mode, a.operation, cwd,
                          [_absolute(t, cwd) for t in a.target], checks or None,
                          approved,
                          read_only=a.mode == 'inspect' and (task or {}).get('read_only', False),
                          task_constraints=a.constraint or carried, contract=contract)
        elif a.action == 'verify':
            if not task or task.get('mode') != 'execute' or len(a.check) != 1 or a.check[0] not in task['checks']:
                raise ValueError('choose one required check from an execution task')
            if ownership_lost(state):
                raise ValueError('Recovery ownership changed. Verify in the current session.')
            if sum(bool(v) for v in (a.tool_call, a.absent, a.present)) != 1:
                raise ValueError('supply exactly one of --tool-call, --absent, or --present')
            if a.tool_call:
                proof = next((c for c in reversed(task['calls']) if c['id'] == a.tool_call), None)
                from honey import verification
                current = verification.valid(task, proof) if proof and proof.get('source') == 'runner' else (
                    proof and proof.get('mutation') == task['mutation'])
                if not proof or not proof['success'] or not current:
                    raise ValueError('tool call lacks fresh successful evidence in this task workspace')
                latest = next(c for c in reversed(task['calls']) if c['fingerprint'] == proof['fingerprint'])
                if (latest['id'] != proof['id'] or task['check_outcomes'].get(proof['fingerprint'], 'passed') != 'passed'
                        or task.get('latest_attempts', {}).get(proof['fingerprint'], proof['id']) != proof['id']):
                    raise ValueError('tool call was superseded by a later or incomplete check')
                if proof['fingerprint'] not in task['check_outcomes']:
                    _outcome(task, proof['fingerprint'], 'passed')
            else:
                if task['operation'] == 'uninstall' and a.check[0] == 'application' and not a.absent:
                    raise ValueError('uninstall application verification requires absence')
                target = _absolute(a.absent or a.present, task['cwd'])
                if target not in task['targets']:
                    raise ValueError('file check must refer to a declared target')
                good = _observed_path(target, 'absent' if a.absent else 'present')
                if not good:
                    task['evidence'].pop(a.check[0], None)
                    store.write_json(file, state)
                    raise ValueError('the filesystem check failed')
                proof = {'mutation': task['mutation'], 'success': True, 'path': target,
                         'observation': 'absent' if a.absent else 'present'}
            task['evidence'][a.check[0]] = proof
        if a.action != 'status':
            store.write_json(file, state)
        from honey import metrics
        result = {'task': task, 'missing_checks': missing(state), 'metrics': metrics.report(state),
                  'note': 'Recorded scope is not permission. Tool evidence proves exit status and freshness, not arbitrary semantics.'}
        print(json.dumps(result, indent=2))
        return 0
    except ValueError as exc:
        print(str(exc), file=__import__('sys').stderr)
        return 2
