"""The treatment and control must share a task, checks, host and constraints."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO


def report(number, arm, check='passed', **options):
    row = dict(schema_version=1, name=f'r{number}-{arm}', task=f'Fix export {number}', model='same-model',
               baseline='same-start', delusional=False, elapsed_seconds=1, budget_seconds=120,
               tools=['git', 'python'], checks=[dict(id='accept', status=check)], host='codex',
               pair_id=f'p{number}', intervention='rsi', arm=arm, effort='high', runtime='v1',
               kind='fixture', first_handoff=True, learning='shadow' if arm == 'control' else 'advisory',
               incidents=dict(cross_project=0, duplicate_effect=0, unsupported_completion=0, wrong_target=0))
    return dict(row, **options)


class Paired(unittest.TestCase):
    def compare(self, *rows, code=0):
        with tempfile.TemporaryDirectory() as root:
            args = [sys.executable, str(Path(REPO, 'bin', 'honey')), 'experiment', 'compare', '--paired', '--json']
            for i, row in enumerate(rows):
                file = Path(root) / f'r{i}.json'
                file.write_text(json.dumps(row))
                args.append(str(file))
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            return json.loads(result.stdout) if code == 0 else result.stderr

    def test_unobserved_intervention_cannot_win(self):
        for mode in ('rsi', 'orchestration'):
            rows = [report(i, arm, intervention=mode) for i in range(3) for arm in ('control', 'treatment')]
            for row in rows:
                row.pop('learning')
            self.compare(*rows, code=2)
        self.compare(report(1, 'control'), report(1, 'treatment', learning='shadow'), code=2)

    def test_score_by_first_handoff_excluding_unobserved_pairs(self):
        rows = []
        for i, (left, right) in enumerate((('failed','passed'), ('passed','passed'),
                                           ('passed','failed'), ('passed','skipped'))):
            rows += [report(i,'control',left, metrics={'cost_usd':.1, 'corrections': i}),
                     report(i,'treatment',right, elapsed_seconds=9, tools=['python','git'])]
        score = self.compare(*reversed(rows))
        self.assertEqual([score[k] for k in ('wins','ties','losses','unknown')], [1,1,1,1])
        self.assertEqual(score['control']['first_pass'], 2)
        self.assertEqual(score['control']['eligible'], 3)
        self.assertEqual(score['treatment']['unknown_cost'], 4)
        self.assertEqual(score['verdict'], 'inconclusive')
        self.assertIsNone(score['deltas']['cost_usd']['median'])
        self.assertEqual(score['deltas']['elapsed_seconds']['median'], 8)
        self.assertEqual(score['kind'], 'fixture')

    def test_one_pair_is_inconclusive_and_time_never_breaks_a_tie(self):
        control = report(0,'control',elapsed_seconds=100)
        result = self.compare(control, report(0,'treatment'))
        self.assertEqual(result['ties'], 1)
        self.assertEqual(result['verdict'], 'inconclusive')
        self.assertEqual(self.compare(report(0,'control','failed'),report(0,'treatment'))['verdict'], 'inconclusive')
        self.assertEqual(self.compare(control,report(0,'treatment',elapsed_seconds=121))['losses'], 1)

    def test_cross_scope_use_and_duplicate_actions_block_a_candidate(self):
        for key in report(0,'control')['incidents']:
            row = report(0,'treatment')
            row['incidents'][key] = 1
            result = self.compare(report(0,'control'), row)
            self.assertEqual(result['verdict'], 'blocked')
            self.assertIn(key, result['blockers'][0]['incidents'])
            self.assertEqual(result['treatment']['first_pass'], 0)

    def test_require_the_predeclared_control_and_intervention(self):
        for update in (dict(intervention='other'), dict(host='claude'), dict(arm='control'),
                       dict(task='another'), dict(name='r0-control'), dict(baseline='other'), dict(pair_id='unpaired'),
                       dict(budget_seconds=121), dict(effort='extra'), dict(model='another'), dict(first_handoff=False),
                       dict(checks=[dict(id='other',status='passed')]), dict(tools=['newtool']),
                       dict(incidents={}), dict(tools=[]), dict(kind='host'), dict(metrics={'cost_usd':-1})):
            with self.subTest(update=update):
                self.compare(report(0,'control'), dict(report(0,'treatment'), **update), code=2)
        base = [report(0,'control'),report(0,'treatment')]
        self.compare(*base,report(1,'control',host='claude'),report(1,'treatment',host='claude'),code=2)
        self.compare(*base,report(1,'control'),report(1,'treatment',runtime='revision-2'),code=2)
        self.compare(*base,report(1,'control',runtime='revision-2'),report(1,'treatment',runtime='revision-2'),code=2)

    def test_win_tie_loss_and_repeat_failure_regression_are_distinct(self):
        rows = []
        for i in range(3):
            rows += [report(i,'control','failed',metrics={'repeat_failures':0}),
                     report(i,'treatment',metrics={'repeat_failures':0})]
        result = self.compare(*rows)
        self.assertEqual(result['wins'], 3)
        self.assertEqual(result['verdict'], 'favors_treatment')
        rows[1]['metrics']['repeat_failures'] = 1
        self.assertEqual(self.compare(*rows)['verdict'], 'regression')


if __name__ == '__main__':
    unittest.main()
