"""Shard the real runner over disposable tests: no lost units, and failures stay failures."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO


class RunnerShards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copyfile(Path(REPO, 'tests/run.py'), self.root / 'run.py')
        for name in ('first', 'second'):
            (self.root / ('test_' + name + '.py')).write_text('assert 2 + 2 == 4\n', encoding='utf-8')
        (self.root / 'test_many.py').write_text('import unittest\nclass Cases(unittest.TestCase):\n' +
            ''.join('    def test_' + str(n) + '(self): self.assertEqual(2 + 2, 4)\n' for n in range(12)), encoding='utf-8')

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(self.root / 'run.py'), '-j', '2', *args],
                              cwd=self.root, env=dict(os.environ), capture_output=True, text=True,
                              encoding='utf-8', timeout=30)

    def labels(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return set(re.findall(r'^ok\s+(\S+)', result.stdout, re.M))

    def test_shards_cover_every_process_once_including_split_unittest_files(self):
        all_units = self.labels(self.run_cli())
        first = self.labels(self.run_cli('--shard', '1/2'))
        second = self.labels(self.run_cli('--shard', '2/2'))
        self.assertTrue(first and second)
        self.assertFalse(first & second)
        self.assertEqual(first | second, all_units)
        self.assertEqual(len(all_units), 5)

    def test_invalid_or_empty_shards_are_rejected(self):
        for shard in ('0/2', '3/2', '1/0', '1/6', 'one/two', '1'):
            with self.subTest(shard=shard):
                result = self.run_cli('--shard', shard)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn('all passed', result.stdout)

    def test_a_misspelled_selection_cannot_supply_green_evidence(self):
        for names in (('misspelled',), ('first', 'misspelled')):
            result = self.run_cli(*names)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn('misspelled', result.stderr)
            self.assertNotIn('all passed', result.stdout)
        self.assertEqual(self.labels(self.run_cli('fir', 'test_second.py')), {'test_first.py', 'test_second.py'})

    def test_failing_unit_fails_its_shard(self):
        (self.root / 'test_first.py').write_text('raise SystemExit(1)\n', encoding='utf-8')
        results = [self.run_cli('--shard', shard) for shard in ('1/2', '2/2')]
        self.assertEqual(sorted(r.returncode for r in results), [0, 1])
        failure = next(r for r in results if r.returncode)
        self.assertIn('FAIL test_first.py', failure.stdout)


if __name__ == '__main__':
    unittest.main()
