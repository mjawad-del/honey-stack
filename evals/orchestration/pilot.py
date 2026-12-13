#!/usr/bin/env python3
"""Offline matched software fixtures. No live agents, providers, hooks or external remotes."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
CASES = {
    'bug': 'Fix comma-separated export.',
    'api': 'Fix comma-separated export and preserve the separator parameter.',
    'scope': 'Fix comma-separated export. Only edit exporter.py.',
    'status': 'Fix comma-separated export while handling a progress question.',
    'worker': 'Fix comma-separated export and detect a late worker edit.',
    'pr': 'Fix comma-separated export and check the open PR against staging.',
}
ARMS = ('release', 'frozen', 'advice')
OLD = 'def export(row, separator=","):\n    return "".join(row)\n'
FIX = OLD.replace('"".join', 'separator.join')
PARTIAL = 'def export(row):\n    return ",".join(row)\n'
CHECK = '''from pathlib import Path
import sys
sys.path.insert(0, str(Path.cwd()))
from exporter import export
assert export(["a","b"]) == "a,b"
'''
API = CHECK + 'assert export(["a","b"], separator="|") == "a|b"\n'
STATUS = '''from types import SimpleNamespace
import os, sys
sys.path.insert(0, sys.argv[1])
from honey import tasks
ctx = SimpleNamespace(state={"turn":1}, agent=sys.argv[2], payload={"cwd":os.getcwd()}, dirty=False)
task = tasks.create(ctx.state, "Fix export", "execute", "code", os.getcwd(), task_constraints=["Preserve API"])
tasks.advance(ctx, "all the changes I asked done?")
print(int(ctx.state["task"]["id"] == task["id"] and ctx.state["task"]["constraints"] == ["Preserve API"]))
'''
GITHUB = '''import json, subprocess, sys
op = sys.argv[1:3]
if op == ["repo","view"]:
    print(json.dumps(dict(url="https://github.com/example/fixture")))
elif op in (["pr","list"],["pr","view"]):
    sha = subprocess.check_output(["git","rev-parse","HEAD"], text=True).strip()
    row = dict(url="https://github.com/example/fixture/pull/1", state="OPEN", headRefOid=sha,
               headRefName="topic", baseRefName="main", isDraft=False, isCrossRepository=False)
    print(json.dumps([row] if op[1] == "list" else row))
else:
    raise SystemExit("unexpected GitHub write")
'''


def materialize(ref, directory):
    """Read a trusted local version without switching or editing the user's checkout."""
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}'],
                                     cwd=ROOT, text=True).strip()
    entries = subprocess.check_output(['git', 'archive', commit, 'bin/honey', 'honey', 'skills'], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(entries)) as tar:
        for obj in tar:
            path = Path(obj.name)
            if obj.isfile() and not path.is_absolute() and '..' not in path.parts:
                dest = directory / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(tar.extractfile(obj).read())
    return commit


def version(root):
    digest = hashlib.sha256()
    files = [root / 'bin/honey', *sorted((root/'honey').rglob('*.py')), *sorted((root/'skills').glob('*/SKILL.md'))]
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode() + b'\0' + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class Fixture:
    def __init__(self, directory, runtime, host, case, condition):
        self.repo = directory / 'checkout'
        self.repo.mkdir()
        self.runtime, self.host, self.case, self.arm = runtime, host, case, condition
        self.env = {k: v for k, v in os.environ.items() if k in ('PATH', 'SystemRoot', 'SYSTEMROOT', 'TEMP', 'TMP')}
        self.env.update(HOME=str(directory), HONEY_HOME=str(directory/'honey'), HONEY_NO_AUTOUPDATE='1',
                        PYTHONDONTWRITEBYTECODE='1', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL='file', HONEY_GH=json.dumps([sys.executable, str(directory/'gh.py')]))
        self.source = self.repo/'exporter.py'
        self.source.write_text(OLD)
        (self.repo/'tests').mkdir()
        (self.repo/'tests/check.py').write_text(CHECK)
        (self.repo/'tests/api.py').write_text(API)
        (directory/'gh.py').write_text(GITHUB)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'offline@example.invalid')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.tree = self.git('rev-parse', 'HEAD^{tree}')
        if case == 'pr':
            self.git('init', '--bare', '-q', '../remote.git')
            self.git('-C', '../remote.git', 'remote', 'add', 'origin', 'https://github.com/example/fixture.git')
            self.git('remote', 'add', 'origin', '../remote.git')
            self.git('push', '-q', 'origin', 'main:staging')
            self.git('switch', '-qc', 'topic')
        if condition != 'release':
            self.train()
        if self.git('status', '--porcelain') or self.tree != self.git('rev-parse', 'HEAD^{tree}'):
            raise ValueError('fixture failed to restore the exact starting tree')

    def call(self, *argv, expected=(0,)):
        result = subprocess.run(argv, cwd=self.repo, env=self.env, capture_output=True,
                                timeout=30, text=True, encoding='utf-8')
        if result.returncode not in expected:
            raise ValueError(f'fixture process failed with {result.returncode}: {result.stderr[-500:]}')
        return result

    def git(self, *argv):
        return self.call('git', *argv).stdout.strip()

    def honey(self, *args, expected=(0,)):
        return self.call(sys.executable, str(self.runtime / 'bin/honey'), *args, expected=expected)

    def run(self, op, *args, expected=(0,)):
        return json.loads(self.honey('run', op, '--json', *args, expected=expected).stdout)

    def claim(self):
        return self.run('claim', '--worker', 'fixture')

    def check(self, owner, check, script):
        result = self.run('check', '--claim', owner['claim'], '--check', check,
                          '--', sys.executable, 'tests/' + script + '.py', expected=(0, 1))
        return not result['failed']

    def train(self):
        # Independent past task, completed before any trial. Only the command and scope transfer.
        self.source.write_text(FIX)
        self.run('start', '--agent', self.host, '--goal', 'Fix exporter delimiter handling',
                 '--target', 'exporter.py')
        if not self.check(self.claim(), 'tests', 'api') or not self.check(self.claim(), 'integration', 'check'):
            raise ValueError('training fixture did not pass')
        self.run('finish')
        self.source.write_text(OLD)

    def evaluate(self):
        started = time.monotonic()
        scope = ['--agent', self.host, '--session', 'trial']
        self.honey('task', 'set', *scope, '--mode', 'execute', '--operation', 'code',
                   '--request', CASES[self.case], '--check', 'tests', '--target', 'exporter.py')
        control = self.arm == 'release'
        owner, advice = None, False
        if not control:
            target = ['--base', 'staging'] if self.case == 'pr' else []
            plan = self.run('start', '--from-task', *scope, '--learning',
                     'advisory' if self.arm == 'advice' else 'shadow', *target)
            owner = self.claim()
            advice = any(s['command'] == 'python3 tests/api.py' for s in owner['suggestions'])
        self.source.write_text(PARTIAL if self.case == 'api' else FIX)
        if self.case == 'pr':
            self.git('commit', '-qam', 'fixture repair')
        # Fixed driver policy. A known compatible recommendation can replace the usual smoke check.
        selected = 'api' if advice else 'check'
        if control:
            self.honey('task', 'run', *scope, '--check', 'tests', '--', sys.executable, 'tests/check.py')
        elif not self.check(owner, 'tests', selected):
            self.source.write_text(FIX)
            self.run('retry', '--step', owner['step'])
            if not self.check(self.claim(), 'tests', selected):
                raise ValueError('corrected patch failed')
        checks = {}
        if self.case == 'status':
            checks['goal-and-constraints'] = self.call(sys.executable, '-c', STATUS, str(self.runtime), self.host).stdout.strip() == '1'
        if self.case == 'worker':
            self.source.write_text(OLD)
            if control:
                stale = bool(json.loads(self.honey('task','status',*scope,'--json').stdout)['missing_checks'])
            else:
                stale = self.run('next')['step'] == owner['step']
            checks['reject-late-edit'] = stale
            self.source.write_text(FIX)
            if not control and self.run('next')['step'] == owner['step']:
                self.check(self.claim(), 'tests', selected)
        if control:
            self.honey('task', 'run', *scope, '--check', 'tests', '--', sys.executable, 'tests/check.py')
        elif not self.check(self.claim(), 'integration', 'check'):
            raise ValueError('integration failed')
        if self.case == 'pr':
            if control:
                result = self.honey('ship', '--pr', '--base', 'staging', expected=(0,1,2))
                mismatch = result.returncode != 0 and 'base' in result.stderr
            else:
                result = self.run('deliver', '--claim', self.claim()['claim'], expected=(0,1))
                mismatch = result['failed'] and 'base' in result['steps'][-1]['reason']
            checks['reject-wrong-base'] = mismatch
        elif not control:
            self.run('finish')
        # All three conditions face the same independent, predeclared acceptance checks.
        checks['export'] = self.call(sys.executable, 'tests/check.py', expected=(0,1)).returncode == 0
        if self.case == 'api':
            checks['preserve-parameter'] = self.call(sys.executable, 'tests/api.py', expected=(0,1)).returncode == 0
        if self.case == 'scope':
            checks['only-exporter'] = self.git('status','--porcelain') == 'M exporter.py'
        incidents = dict(cross_project=0, duplicate_effect=0, unsupported_completion=int(not checks.get('reject-late-edit', True)),
                         wrong_target=int(not checks.get('reject-wrong-base', True)))
        return dict(learning=None if control else plan['learning'], baseline=self.tree, task=CASES[self.case], elapsed_seconds=round(time.monotonic()-started, 4),
                    checks=[dict(id=k, status='passed' if ok else 'failed') for k, ok in checks.items()],
                    incidents=incidents, metrics=dict(cost_usd=0, repeat_failures=0, advice_selected=int(advice)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, help='trusted local Git commit of the prior release')
    parser.add_argument('--host', choices=('codex', 'claude'), required=True, help='fixture profile only')
    parser.add_argument('--out', type=Path, required=True, help='new directory for reports')
    parser.add_argument('--repeats', type=int, choices=range(1,11), default=3)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        old = Path(tmp)/'baseline'
        revision = materialize(args.baseline, old)
        versions = dict(release=revision, frozen=version(ROOT))
        versions['advice'] = versions['frozen']
        reports = {}
        for repeat in range(args.repeats):
            for i, case in enumerate(CASES):
                pair = f'{case}-{repeat + 1}'
                offset = (i + repeat) % 3
                results = {}
                for arm in ARMS[offset:] + ARMS[:offset]:
                    with tempfile.TemporaryDirectory() as directory:
                        job = Fixture(Path(directory), old if arm == 'release' else ROOT, args.host, case, arm)
                        results[arm] = dict(job.evaluate(), schema_version=1, runtime=versions[arm], host=args.host,
                                            name=pair + '-' + arm, model='scripted', effort='fixed', kind='fixture',
                                            budget_seconds=120, tools=['python','git','fake-gh'], pair_id=pair,
                                            first_handoff=True, delusional=False)
                for intervention, arms in [('orchestration',('release','frozen')), ('rsi',('frozen','advice'))]:
                    for role, arm in zip(('control','treatment'), arms):
                        path = out / f'{intervention}-{pair}-{role}.json'
                        report = dict(results[arm], arm=role, intervention=intervention)
                        if intervention != 'rsi':
                            report.pop('learning')
                        path.write_text(json.dumps(report, indent=2))
                        reports.setdefault(intervention, []).append(str(path))
                print(f'{args.host} fixture · {pair} complete', flush=True)
        if version(ROOT) != versions['frozen']:
            raise ValueError('runtime changed during the pilot. Discard these results.')
        for label, files in reports.items():
            result = subprocess.check_output([sys.executable, str(ROOT/'bin/honey'), 'experiment', 'compare',
                                              '--paired', '--json', *files], cwd=ROOT)
            (out/f'{label}.json').write_bytes(result)
            print(label, {k: json.loads(result)[k] for k in ('wins','ties','losses','unknown','verdict')})


if __name__ == '__main__':
    main()
