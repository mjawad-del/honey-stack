"""Evidence about observed commands. Exit status alone says nothing about test coverage."""
from __future__ import annotations

import ast
import os
import re

FIELDS = ('outcome', 'test_count', 'quality', 'learnable')
_REJECTED = ('no-tests', 'control-failed', 'failed-tests')
_WEAK = ('command', *_REJECTED)
_QUALITIES = (*_WEAK, 'assertion', 'tests', 'non-test', 'controlled', 'suite')


def _fields(code, quality, count=None):
    return dict(outcome='failed' if code else 'succeeded', quality=quality, test_count=count,
                learnable=quality not in _WEAK)


def validate(proof, *, failure):
    """Allow old journals to load. Only new evidence can be reused."""
    if not any(key in proof for key in FIELDS):
        return
    quality = proof.get('quality')
    count = proof.get('test_count')
    if (not all(key in proof for key in FIELDS) or quality not in _QUALITIES
            or type(proof['learnable']) is not bool or type(proof.get('exit_code')) is not int
            or count is not None and (type(count) is not int or not 0 <= count <= 10**9)
            or (count == 0) != (quality == 'no-tests')
            or quality == 'tests' and not count
            or quality in ('controlled', 'control-failed', 'failed-tests') and proof['exit_code']
            or quality in ('command', 'non-test', 'assertion', 'suite') and count is not None
            or not failure and (proof['exit_code'] or quality in _REJECTED)
            or any(proof[k] != v for k, v in _fields(proof['exit_code'], quality, count).items())):
        raise ValueError('invalid check evidence')


def reusable(proof):
    if not all(k in proof for k in FIELDS):
        return False
    try:
        validate(proof, failure=False)
    except ValueError:
        return False
    return True


def _program(argv):
    exe = re.split(r'[\\/]', argv[0])[-1].lower().removesuffix('.exe').removesuffix('.cmd').removesuffix('.bat')
    args = list(argv[1:])
    if exe in ('uv', 'pipenv', 'poetry') and args[:1] == ['run']:
        return _program(args[1:])
    if exe in ('npx', 'pnpx', 'bunx'):
        return _program([arg for arg in args if arg not in ('--no', '--no-install')])
    if exe.startswith('python') and args[:1] == ['-m']:
        return args[1], args[2:]
    return exe, args


def script_path(argv):
    exe, args = _program(argv)
    if exe.startswith('python') and args and args[0].removeprefix('./').startswith('tests/'):
        return args[0]
    return None


def _conditional_exit(node):
    if isinstance(node, ast.Raise):
        call = node.exc
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'SystemExit'):
            return False
    elif isinstance(node, ast.Expr):
        call = node.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'exit'
                and isinstance(call.func.value, ast.Name) and call.func.value.id == 'sys'):
            return False
    else:
        return False
    if len(call.args) != 1:
        return False
    code = call.args[0]
    if isinstance(code, ast.IfExp):
        # A string passed to sys.exit, including an empty string, means failure.
        return (isinstance(code.body, ast.Constant) and isinstance(code.orelse, ast.Constant)
                and (code.body.value in (None, 0)) != (code.orelse.value in (None, 0)))
    if isinstance(code, ast.Call) and isinstance(code.func, ast.Name) and code.func.id == 'int' and len(code.args) == 1:
        code = code.args[0]
    return isinstance(code, ast.Compare) or (isinstance(code, ast.Call) and isinstance(code.func, ast.Name)
                                            and code.func.id in ('any', 'all'))


def _statements(body):
    """Only descend into the standard script entry point. Avoid counting dead code."""
    for node in body:
        if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name) and node.test.left.id == '__name__'
                and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Eq)
                and isinstance(node.test.comparators[0], ast.Constant) and node.test.comparators[0].value == '__main__'):
            yield from node.body
        else:
            yield node


def _asserts(node):
    return ((isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant)
             and os.getenv('PYTHONOPTIMIZE', '') in ('', '0')) or _conditional_exit(node))


def _script_kind(path):
    """Recognize a definitions-only suite, without importing or evaluating project code."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > 2 * 1024 * 1024:
            return 'command'
        with open(path, 'rb') as f:
            tree = ast.parse(f.read(2 * 1024 * 1024 + 1))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return 'command'
    functions = {}
    tests = executable = False
    for node in _statements(tree.body):
        if _asserts(node):
            return 'assertion'
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            tests |= node.name.startswith('test_') or any(
                isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith('test')
                for method in node.body)
            if isinstance(node, ast.FunctionDef):
                functions[node.name] = node
        elif not (isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.Pass))
                  or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            executable = True
            if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id in functions):
                function = functions[node.value.func.id]
                if any(_asserts(statement) for statement in function.body):
                    return 'assertion'
    return 'no-tests' if tests or not executable else 'command'


def kind(argv, cwd):
    script = script_path(argv)
    if script:
        return _script_kind(os.path.join(cwd, script))
    exe, args = _program(argv)
    if (exe in ('pytest', 'py.test', 'unittest', 'vitest', 'jest') or 'test' in args[:2]):
        return 'command'
    return 'non-test'


# Match summary lines rather than arbitrary occurrences of '0 tests' in diagnostics.
_ZERO = re.compile(r'^(?:no test files found|running 0 tests?|no tests? (?:ran|found|collected|were found|to run)\b|no affected tests$|'
                   r'collected 0 items?\b|0 tests?\b|.*\[(?:no test files|no tests to run)\]$)', re.I)
_COUNTS = (
    re.compile(r'^Ran (\d{1,9}) tests?\b'),
    re.compile(r'^(?:Tests?:?\s+|# tests )(\d{1,9})(?: total)?$'),
    re.compile(r'^Tests?:\s+.*?\b(\d{1,9}) total$'),
    re.compile(r'^test result: \w+\. (\d{1,9}) passed;'),
    re.compile(r'^(?:Tests\s+)?(\d{1,9}) passed\b'),
)


def _count(line):
    for pattern in _COUNTS:
        match = pattern.match(line)
        if match:
            return int(match[1])
    if _ZERO.match(line) or re.fullmatch(r'\d+ (?:skipped|deselected)(?: in [\d.]+s)?', line):
        return 0
    return None


def observe(kind, code, lines):
    """An empty shard doesn't negate another shard's real tests. Never infer counts from filenames."""
    count, failed, suite = None, False, False
    last_unittest = 0
    if kind != 'non-test':
        for line in lines:
            line = re.sub(r'\x1b\[[0-9;]*m', '', line).strip(' \t\r\n=')
            if re.fullmatch(r'python [\d.]+: all passed \(.*[1-9]\d* processes.* in [\d.]+s\)', line):
                suite = True  # Process counts are not test counts.
            skipped = re.fullmatch(r'OK \(skipped=(\d{1,9})\)', line)
            if skipped and last_unittest:
                count -= min(int(skipped[1]), last_unittest, count)
                last_unittest = 0
            if line.startswith('FAILED (') or re.match(r'^[1-9]\d* (?:failed|errors?)\b', line):
                failed = True
            n = _count(line)
            if n is not None:
                last_unittest = n if line.startswith('Ran ') else 0
                count = min((count or 0) + n, 10**9)
    if failed and not code and count != 0:
        kind = 'failed-tests'
    elif count is not None:
        kind = 'tests' if count else 'no-tests'
    elif suite:
        kind = 'suite'
    elif kind == 'no-tests':
        count = 0
    return _fields(code, kind, count)
