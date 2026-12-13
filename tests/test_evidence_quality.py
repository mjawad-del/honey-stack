"""Exercise real verification commands in disposable Git repositories and isolated state."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helpers import TempHome
from honey import check_quality, local, run_checks, runbook, scheduler, tasks, verification
from honey.rsi import store


SUITE = '''import unittest
class ExportTest(unittest.TestCase):
    def test_csv(self):
        self.assertEqual("ab", "a,b")
'''


class Evidence(unittest.TestCase):
    def setUp(self):
        folder = TempHome()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / 'repo'
        self.cwd = str(self.repo)
        self.script = self.repo / 'tests/test_export.py'
        self.script.parent.mkdir(parents=True)
        self.script.write_text(SUITE)
        self.argv = [sys.executable, 'tests/test_export.py']
        self.file = str(self.root / 'task.json')
        env = patch.dict(os.environ, HONEY_HOME=str(self.root / 'state'), HONEY_NO_AUTOUPDATE='1',
                         PYTHONDONTWRITEBYTECODE='1', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        env.start()
        self.addCleanup(env.stop)
        self.git('init', '-q')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
        state = {}
        tasks.create(state, 'Fix CSV', 'execute', 'code', self.cwd, checks=['regression'])
        store.write_json(self.file, state)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo)

    def task(self, argv=None):
        with redirect_stdout(io.StringIO()):
            code = verification.run(self.file, 'regression', argv or self.argv)
        return code, store.read_json(self.file, {})['task']

    def assignment(self, lease=30, origin=None):
        spec = dict(goal='Fix CSV', steps=[dict(id='fix', title='Fix CSV', checks=['regression'])])
        run = runbook.new(self.cwd, spec, 'codex', 1, 3, lease)
        run.update(learning='off')
        if origin:
            from honey import run_scope
            run_scope.bind(run, 'origin', origin, [])
        runbook.save(run, 'started', starting=True)
        item = scheduler.transition(run, SimpleNamespace(action='claim', worker='writer', step='fix'), self.cwd)
        runbook.save(run, 'claim', item)
        return run, SimpleNamespace(task_check=None, session=None, check='regression',
                                    claim=item['claim'], argv=self.argv)

    def test_skips_failures_and_repository_summary(self):
        for lines in (['Ran 2 tests in 0.1s', 'OK (skipped=2)'], ['1 failed in 0.01s'],
                      ['FAILED (failures=1)'], ['Ran 1 test', 'OK (skipped=1)']):
            proof = check_quality.observe('command', 0, lines)
            self.assertFalse(check_quality.reusable(dict(proof, exit_code=0)), lines)
        proof = check_quality.observe('command', 0, ['Ran 4 tests', 'OK (skipped=3)'])
        self.assertEqual(proof['test_count'], 1)
        proof = check_quality.observe('no-tests', 0, ['python 3.15.2: all passed (6 files (33 processes) in 93.7s)'])
        self.assertTrue(proof['learnable'])
        self.assertIsNone(proof['test_count'])

    def test_posted_script_without_entry_point_is_not_automatic_proof(self):
        ctx = SimpleNamespace(state={}, payload={'cwd': self.cwd})
        task = tasks.create(ctx.state, 'Fix CSV', 'execute', 'code', self.cwd)
        tasks.record_tool(ctx, dict(kind='shell', completed=True, call_id='zero', supported=True,
                                    exit_code=0, command='python3 tests/test_export.py'))
        self.assertNotIn('verification', task['evidence'])
        self.assertFalse(task['calls'][-1]['success'])

    def test_direct_unrun_suite_is_not_proof(self):
        code, task = self.task()
        self.assertNotEqual(code, 0)
        self.assertFalse(task['evidence'])
        self.assertFalse(task['calls'][-1]['success'])
        self.assertEqual(task['calls'][-1]['exit_code'], 0)
        self.assertEqual(task['calls'][-1]['test_count'], 0)

    def test_setup_prints_do_not_run_declared_tests(self):
        self.script.write_text('import sys\nsys.path.insert(0, ".")\n' + SUITE + 'print("loaded")\n')
        code, task = self.task()
        self.assertNotEqual(code, 0)
        self.assertEqual(task['calls'][-1]['test_count'], 0)

    def test_failing_unittest_cannot_be_masked_by_exit_false(self):
        self.script.write_text(SUITE + 'unittest.main(exit=False)\n')
        code, task = self.task()
        self.assertNotEqual(code, 0)
        proof = task['calls'][-1]
        self.assertEqual((proof['test_count'], proof['exit_code']), (1, 0))
        self.assertFalse(proof['learnable'])
        self.assertFalse(check_quality.reusable(proof))

    def test_run_unrun_suite_is_not_proof(self):
        run, args = self.assignment()
        result, failed = run_checks.verify(run, args, self.cwd)
        self.assertTrue(failed)
        item = result['steps'][0]
        self.assertFalse(item['results'])
        self.assertEqual(item['failure']['exit_code'], 0)
        self.assertFalse(item['failure']['learnable'])

    def controlled(self, variant, script=None):
        self.script.write_text(
            'from pathlib import Path\nassert Path("output").read_text() == "a::b"\n')
        (self.repo / 'output').write_text('a::b')
        control = self.root / 'variant'
        (control / 'tests').mkdir(parents=True)
        (control / self.argv[1]).write_text(script or self.script.read_text())
        if variant is not None:
            (control / 'output').write_text(variant)
        run, args = self.assignment()
        args.control_dir = str(control)
        result, failed = run_checks.verify(run, args, self.cwd)
        return result['steps'][0], failed

    def test_exporter_wrong_repairs_and_alternate_correct_implementations(self):
        default = 'from exporter import export\nassert export(["a","b"]) == "a,b"\n'
        api = default + 'assert export(["a","b"], separator="|") == "a|b"\n'
        independent = api + 'assert export(["","b","c"], separator="::") == "::b::c"\n'
        # Each row is the implementation and the expected default/API/independent outcomes.
        for definition, expected in (
                ('(row, separator=","): return "".join(row)', [1, 1, 1]),
                ('(row): return ",".join(row)', [0, 1, 1]),
                ('(row, separator=","): return ",".join(row)', [0, 1, 1]),
                ('(row, separator=","): return ("|" if separator == "|" else ",").join(row)', [0, 0, 1]),
                ('(row, separator=","): return separator.join(row)', [0, 0, 0]),
                ('(row, separator=","): return str.join(separator, row)', [0, 0, 0])):
            (self.script.parent / 'exporter.py').write_text('def export' + definition)
            actual = []
            for script in (default, api, independent):
                self.script.write_text(script)
                proof, reason, _, _ = verification.observe(self.argv, self.cwd, deadline=time.monotonic() + 10,
                                                           lease=lambda: 10)
                self.assertEqual(check_quality.reusable(proof), not reason)
                actual.append(proof['exit_code'])
            self.assertEqual(actual, expected, definition)

    def test_control_requires_same_script_and_observed_assertion_failure(self):
        item, failed = self.controlled('a,b')
        self.assertFalse(failed, item['reason'])
        proof = item['results']['regression']
        self.assertEqual(proof['quality'], 'controlled')
        self.assertTrue(proof['learnable'])

    def test_control_accepting_wrong_variant_denies_credit(self):
        item, failed = self.controlled('a::b')
        self.assertTrue(failed)
        self.assertFalse(item['failure']['learnable'])
        self.assertEqual(item['failure']['exit_code'], 0)

    def test_missing_input_is_not_a_failing_control(self):
        item, failed = self.controlled(None)
        self.assertTrue(failed)
        self.assertFalse(item['results'])

    def test_other_script_cannot_run_as_control(self):
        with self.assertRaisesRegex(ValueError, 'identical'):
            self.controlled('ab', 'from pathlib import Path\nPath("../ran").touch()\nassert False')
        self.assertFalse((self.root / 'ran').exists())

    def test_zero_tests_even_with_exit_zero_are_not_reusable(self):
        self.script.write_text('import unittest\nunittest.main(exit=False)\n')
        code, task = self.task()
        self.assertNotEqual(code, 0)
        proof = task['calls'][-1]
        self.assertEqual(proof['exit_code'], 0)
        self.assertEqual(proof['quality'], 'no-tests')
        self.assertFalse(verification.valid(task, dict(proof, success=True)))

    def test_discovery_count_and_reuse(self):
        self.script.write_text(SUITE.replace('"ab"', '"a,b"'))
        code, task = self.task([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'])
        self.assertEqual(code, 0)
        proof = task['evidence']['regression']
        self.assertEqual((proof['test_count'], proof['quality'], proof['outcome']), (1, 'tests', 'succeeded'))
        self.assertTrue(verification.valid(task, proof))
        for changes in (dict(test_count=0), dict(test_count=True), dict(outcome='failed'), dict(quality='other')):
            self.assertFalse(verification.valid(task, dict(proof, **changes)))
        self.assertFalse(verification.valid(task, {k: v for k, v in proof.items() if k not in check_quality.FIELDS}))

    def test_scripts_and_non_test_commands_have_distinct_evidence(self):
        for source, quality, learnable in (
                ('assert 1 + 1 == 2', 'assertion', True),
                ('raise SystemExit(int(1 + 1 != 2))', 'assertion', True),
                ('def test_csv():\n    assert 1 + 1 == 2\ntest_csv()', 'assertion', True),
                ('print("done")', 'command', False)):
            self.script.write_text(source)
            code, task = self.task()
            self.assertEqual(code, 0)
            proof = task['evidence']['regression']
            self.assertEqual((proof['quality'], proof['learnable'], proof['test_count']), (quality, learnable, None))
        code, task = self.task(['git', 'diff', '--check'])
        self.assertEqual(code, 0)
        self.assertEqual(task['evidence']['regression']['quality'], 'non-test')
        with self.assertRaises(ValueError):
            self.task([sys.executable, '-c', 'print("1 passed")'])

    def test_conditional_exit_is_an_assertion_only_when_the_branches_can_disagree(self):
        script = "import sys\nsys.exit('bad CSV' if open('data').read()=='bad' else 0)\n"
        self.script.write_text(script)
        for content, expected in [('bad', 1), ('ok', 0)]:
            (self.repo / 'data').write_text(content)
            code, task = self.task()
            self.assertEqual(code, expected)
            self.assertTrue(task['calls'][-1]['learnable'])
        for expr, eligible in (('0', False), ('0 if 1 == 2 else 0', False),
                               ('0 if open("data").read() else 1', True)):
            self.script.write_text('import sys\nsys.exit(' + expr + ')')
            code, task = self.task()
            self.assertEqual(code, 0)
            self.assertIs(task['calls'][-1]['learnable'], eligible)

    def test_runner_summaries_and_non_test_diagnostics(self):
        for line in ('Ran 0 tests in 0.1s', '=== no tests ran in 0.01s ===', 'No tests found, exiting with code 0',
                     'Tests: 0 total', 'test result: ok. 0 passed; 0 failed', 'pkg [no test files]',
                     '0 passed in 0.2s', 'No tests collected', 'no affected tests', 'No test files found', 'running 0 tests'):
            with self.subTest(line=line):
                result = check_quality.observe('command', 0, [line])
                self.assertEqual(result['test_count'], 0)
                self.assertFalse(check_quality.reusable(dict(result, exit_code=0)))
                self.assertTrue(check_quality.reusable(dict(check_quality.observe('non-test', 0, [line]), exit_code=0)))
        for line in ('=== 2 passed in 0.01s ===', 'Tests: 2 passed, 2 total', 'Ran 2 tests in 0.2s'):
            self.assertEqual(check_quality.observe('command', 0, [line])['test_count'], 2)

    def subfolder_integration(self):
        file = local.session_file('codex', 'origin')
        state = store.read_json(self.file, {})
        task = state['task']
        task['cwd'] = str(self.script.parent)
        store.write_json(file, state)
        run, args = self.assignment(origin=task)
        args.argv = ['git', 'diff', '--check']
        run, failed = run_checks.verify(run, args, self.cwd)
        self.assertFalse(failed)
        item = scheduler.transition(run, SimpleNamespace(action='claim', worker='reader', step='integrate'), self.cwd)
        runbook.save(run, 'claim', item)
        args.claim, args.check, args.argv = item['claim'], 'integration', self.argv
        args.task_check, args.session = 'regression', 'origin'
        return file, run, args

    def test_joint_check_accepts_equivalent_paths_but_rejects_other_workspaces(self):
        file, run, args = self.subfolder_integration()
        args.argv = ['git', 'diff', '--check']
        with self.assertRaisesRegex(ValueError, 'origin task'):
            run_checks.verify(run, args, str(self.root))
        self.assertFalse(store.read_json(file, {})['task']['calls'])
        alias = os.path.join(self.cwd, 'tests', '..')
        if os.name == 'nt':
            drive, path = os.path.splitdrive(alias)
            alias = drive.upper() + path
        result, failed = run_checks.verify(run, args, alias)
        self.assertFalse(failed)
        self.assertEqual(result['steps'][-1]['state'], 'passed')
        self.assertIn('regression', store.read_json(file, {})['task']['evidence'])

    def test_session_in_subfolder_cannot_inherit_an_empty_integration_check(self):
        file, run, args = self.subfolder_integration()
        result, failed = run_checks.verify(run, args, self.cwd)
        self.assertTrue(failed)
        proof = result['steps'][1]['failure']
        task = store.read_json(file, {})['task']
        self.assertFalse(task['evidence'])
        self.assertEqual(len(task['calls']), 1)
        for key in (*check_quality.FIELDS, 'exit_code', 'output_sha'):
            self.assertEqual(proof[key], task['calls'][0][key])
        self.assertEqual((proof['test_count'], proof['exit_code']), (0, 0))

    def test_legacy_result_is_refreshed_and_cannot_close_a_run(self):
        run, args = self.assignment()
        args.argv = ['git', 'diff', '--check']
        run, failed = run_checks.verify(run, args, self.cwd)
        self.assertFalse(failed)
        item = run['steps'][0]
        for key in check_quality.FIELDS:
            del item['results']['regression'][key]
        run_checks.refresh(run, self.cwd)
        self.assertEqual(item['state'], 'stale')
        self.assertFalse(item['results'])

    def test_revocation_stops_a_running_process_before_it_can_finish(self):
        self.script.write_text('from pathlib import Path\nimport time\nPath("../started").touch()\n'
                               'time.sleep(3)\nPath("../finished").touch()\n')
        run, args = self.assignment()
        with ThreadPoolExecutor(max_workers=1) as pool:
            check = pool.submit(run_checks.verify, run, args, self.cwd)
            deadline = time.monotonic() + 5
            while not (self.root / 'started').exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            latest = runbook.read(self.cwd)
            scheduler.transition(latest, SimpleNamespace(action='pause'), self.cwd)
            runbook.save(latest, 'pause')
            with self.assertRaisesRegex(ValueError, 'discarded'):
                check.result(timeout=5)
        self.assertFalse((self.root / 'finished').exists())
        latest = runbook.read(self.cwd)
        self.assertEqual(latest['events'][-1]['event'], 'discarded')
        self.assertFalse(latest['steps'][0]['results'])

    def test_renewals_cannot_move_absolute_deadline(self):
        self.script.write_text('import time\ntime.sleep(2)\n')
        result, reason, _, _ = verification.observe(self.argv, self.cwd, deadline=time.monotonic() + .2,
                                                    lease=lambda: 60)
        self.assertEqual(result['exit_code'], 124)
        self.assertEqual(reason, 'Check timed out')
        self.assertFalse(result['learnable'])

    def test_renewed_lease_outlasts_original_expiry(self):
        self.script.write_text('''from pathlib import Path
import time
Path("../started").touch()
renewed = Path("../renewed")
deadline = time.monotonic() + 15
while not renewed.exists() and time.monotonic() < deadline:
    time.sleep(.02)
assert renewed.exists()
''')
        remaining = run_checks._remaining
        renewed = self.root / 'renewed'

        # Advance the lease clock at a real poll while the child is running.
        # Process startup and Git I/O must not consume the renewal window.
        def poll(*params):
            if renewed.exists() or not (self.root / 'started').exists():
                return remaining(*params)
            clock.return_value = expiry - 1
            latest = runbook.read(self.cwd)
            item = scheduler.transition(latest, SimpleNamespace(action='renew', claim=args.claim), self.cwd)
            runbook.save(latest, 'renew', item)
            clock.return_value = expiry + .5
            left = remaining(*params)
            self.assertEqual(left, .5)
            renewed.touch()
            return left

        with patch('time.time', return_value=time.time()) as clock, patch.object(run_checks, '_remaining', poll):
            run, args = self.assignment(lease=2)
            expiry = run['steps'][0]['expires']
            result, failed = run_checks.verify(run, args, self.cwd)
        self.assertFalse(failed, result['steps'][0]['reason'])
        self.assertEqual(result['steps'][0]['state'], 'passed')

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX permissions')
    def test_mode_only_changes_invalidate_file_and_workspace(self):
        self.git('config', 'core.filemode', 'false')
        item = dict(writes=['tests'], inputs=[], outputs=[])
        before = run_checks.snapshot(item, self.cwd), verification.snapshot(self.cwd)
        self.script.chmod(0o755)
        self.assertEqual(self.git('status', '--porcelain'), b'')
        self.assertNotEqual(before[0], run_checks.snapshot(item, self.cwd))
        self.assertNotEqual(before[1], verification.snapshot(self.cwd))


if __name__ == '__main__':
    unittest.main()
