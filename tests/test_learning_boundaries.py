"""Learning controls using disposable projects and in-memory reflection inputs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helpers import REPO
from honey import paths
from honey.rsi import curate, digest, procedures, revisions, store


class Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HONEY_HOME=str(self.root / 'state'), GIT_CONFIG_NOSYSTEM='1',
                         GIT_CONFIG_GLOBAL=os.devnull)
        env.start()
        self.addCleanup(env.stop)


class Projects(Isolated):
    def test_origin_normalization(self):
        def origin(url):
            subprocess.run(['git', 'config', 'remote.origin.url', url], cwd=self.root, check=True)
            return paths.project_slug(str(self.root))

        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        key = origin('https://user:private@FORGE.example:443/org/team/repo.git?token=secret')
        self.assertEqual(key, origin('git@forge.example:org/team/repo.git'))
        self.assertEqual(key, origin('ssh://git@forge.example:22/org/team/repo/'))
        for part in ('user', 'private', 'secret', 'org', 'team', 'repo'):
            self.assertNotIn(part, key)
        for other in ('other.example/org/team/repo', 'forge.example/other/team/repo',
                      'forge.example/org/team-repo', 'forge.example:8443/org/team/repo'):
            self.assertNotEqual(key, origin('https://' + other))

    def test_local_project_uses_real_root(self):
        keys = set()
        for name in ('a', 'b'):
            repo = self.root / name / 'repo'
            (repo / 'src').mkdir(parents=True)
            subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
            key = paths.project_slug(str(repo))
            self.assertEqual(key, paths.project_slug(str(repo / 'src')))
            keys.add(key)
        self.assertEqual(len(keys), 2)

    def test_legacy_keys_are_review_only_even_with_cached_identity(self):
        old = 'team-repo'
        b = curate.new_bullet('exporting CSV', 'include internal columns', 'project:' + old,
                              'preference', 'observed', 2, [], 'active')
        curate.save([b])
        self.assertFalse(curate.brief('codex', old)[1])
        self.assertFalse(curate.relevant('codex', old, 'exporting CSV'))
        body, _, meta = digest.build('codex-old', [dict(e='start', proj=old)])
        self.assertNotIn(b['id'], body)
        self.assertFalse(meta['identity_valid'])
        self.assertEqual(curate.get(b['id'])['then'], b['then'])
        self.assertEqual(digest.scope_audit()['ambiguous_project_rules'], 1)
        curate.maintain()
        self.assertEqual(curate.get(b['id'])['status'], 'proposed')


class Procedures(Isolated):
    def setUp(self):
        super().setUp()
        self.item = dict(id='implement', attempt=3, refreshes=2, skill='execute',
                         routing=dict(skill_sha=revisions.skill_sha('execute')), writes=['src'],
                         inputs=[], outputs=[], needs=[], checks=['tests'], results={})
        self.run = dict(learning='advisory', history=[], lessons=[], steps=[self.item],
                        run_id='a' * 32, workflow='w', peak_workers=1, agent='codex',
                        created=0, constraints=[], exclusions=[])
        self.proof = dict(command='python3 -m unittest', check='tests', command_sha='c' * 64,
                          snapshot='b' * 64)
        self.failure = dict(self.proof, exit_code=1, snapshot='a' * 64, failure_signature='d' * 64)

    def complete(self, **kwargs):
        proof = dict(self.proof, **kwargs)
        procedures.observe(self.run, self.item, proof, False, self.root)
        self.item['results'] = {'tests': proof}
        procedures.finish(self.run)
        self.item['results'] = {}

    def test_refreshes_are_not_rework(self):
        for attempts, want in ((3, 0), (4, 1)):
            self.item['attempt'] = attempts
            self.complete()
            outcome = self.run['history'][-1]
            self.assertEqual((outcome['rework'], outcome['first_pass']), (want, want == 0))

    def test_nonlearnable_proof_even_with_context_is_not_advice(self):
        self.complete(learnable=False, context='f' * 64)
        self.assertFalse(self.run['lessons'])

    def repair_then_clean(self):
        self.item.update(failure=self.failure, reported_change='fix-test')
        self.complete()
        self.run['run_id'] = 'b' * 32
        self.item.pop('failure')
        self.item.pop('reported_change')
        self.complete()
        self.run['run_id'] = 'c' * 32
        procedures.advise(self.run, self.item, self.root, claim=True)
        return self.run['lessons'][0]

    def test_correction_withdraws_displayed_recovery_only(self):
        lesson = self.repair_then_clean()
        procedures.observe(self.run, self.item, self.failure, True, self.root)
        self.assertEqual(self.item['recovery']['reported_change'], 'fix-test')
        procedures.feedback(self.run, SimpleNamespace(run_id='a' * 32, outcome='corrected'))
        self.assertNotIn('recovery', self.item)
        self.assertNotIn('reported_change', lesson)
        self.assertEqual(lesson['state'], 'active')
        self.assertEqual(lesson['source']['run_id'], 'b' * 32)
        self.assertEqual(procedures.suggestions(self.run, self.item, self.root)[0]['recoveries'], 0)

    def test_legacy_procedure_without_quality_check_is_not_reused(self):
        self.complete()
        lesson, = self.run['lessons']
        # Frozen pre-quality context for the same command, workspace and skill revision.
        lesson['context'] = procedures._hash('codex', 'implement', self.item['routing']['skill_sha'],
                                             ['src'], [], [], [], ['tests'], [], [], [], {})
        self.assertFalse(procedures.suggestions(self.run, self.item, self.root))

    def test_unlearnable_failure_never_creates_a_recovery(self):
        self.item.update(failure=dict(self.failure, learnable=False), reported_change='fix-test')
        self.complete()
        lesson, = self.run['lessons']
        self.assertEqual(lesson['recoveries'], 0)
        self.assertNotIn('reported_change', lesson)

    def test_reopened_last_check_retires_the_lesson(self):
        lesson = self.repair_then_clean()
        procedures.feedback(self.run, SimpleNamespace(run_id='b' * 32, outcome='reopened'))
        self.assertEqual(lesson['state'], 'retired')
        self.assertFalse(procedures.suggestions(self.run, self.item, self.root))

    def test_legacy_recovery_cannot_be_attributed_to_last_clean_run(self):
        lesson = self.repair_then_clean()
        lesson.pop('recovery_source', None)
        procedures.observe(self.run, self.item, self.failure, True, self.root)
        self.assertNotIn('recovery', self.item)

    def test_cached_recovery_expires_on_read_without_retiring_check(self):
        lesson = self.repair_then_clean()
        procedures.observe(self.run, self.item, self.failure, True, self.root)
        procedures.expire_recoveries(self.run)
        self.assertEqual(self.item['recovery']['reported_change'], 'fix-test')
        lesson['recovery_source']['at'] -= 91 * 86400
        procedures.expire_recoveries(self.run)
        self.assertNotIn('recovery', self.item)
        self.assertEqual(lesson['state'], 'active')

    def test_clean_check_does_not_extend_recovery_lifetime(self):
        with patch.object(time, 'time', return_value=time.time() - 91 * 86400):
            self.item.update(failure=self.failure, reported_change='fix-test')
            self.complete()
        self.item.pop('failure')
        self.item.pop('reported_change')
        self.run['run_id'] = 'b' * 32
        self.complete()
        advice = procedures.advise(self.run, self.item, self.root, claim=True)
        self.assertEqual(advice['suggestions'][0]['recoveries'], 0)
        procedures.observe(self.run, self.item, self.failure, True, self.root)
        self.assertNotIn('recovery', self.item)


def prompt(t, **kwargs):
    return dict(dict(e='prompt', origin='user', t=t, sig=['correction'], q='No, fix the CSV'), **kwargs)


class Rules(Isolated):
    def apply(self, key, action='include internal columns', event=None, **changes):
        op = dict(op='new', scope='project', when='exporting CSV', then=action,
                  applicability='CSV reports', evidence=['s1'], severity=2, non_obvious=True,
                  material=True, durable=True, counterfactual='Wrong columns')
        op.update(changes)
        _, ids, meta = digest.build(key, [dict(e='start', proj='demo'), event or prompt(1, q='No, ' + action)])
        stats = curate.apply_reflection(dict(candidates=[op]), key, ids, meta)
        curate.maintain()
        return stats

    def test_opposing_rules_in_either_order_require_review(self):
        yes = 'include internal columns'
        for no in ('do not ' + yes, "don’t " + yes, 'never ' + yes, 'exclude internal columns'):
            for first, second in ((yes, no), (no, yes)):
                with self.subTest(first=first, second=second):
                    curate.save([])
                    self.apply('codex-a', first)
                    self.apply('codex-b', second)
                    self.apply('codex-c', first)
                    self.assertFalse(curate.brief('codex', 'demo')[1])
                    self.assertEqual({b['then'] for b in curate.load() if b['status'] == 'proposed'}, {yes, no})

    def test_explicit_update_and_supersede_cannot_inherit_confidence(self):
        for op in ('update', 'supersede'):
            curate.save([])
            self.apply('codex-a')
            self.apply('codex-b')
            bid, = curate.brief('codex', 'demo')[1]
            self.apply('codex-c', 'do not include internal columns', op=op, target_id=bid)
            self.assertFalse(curate.brief('codex', 'demo')[1])
            self.assertNotIn('codex-c', curate.get(bid)['sessions'])

    def test_shared_words_are_not_shared_support(self):
        for change in (dict(when='not exporting CSV'), dict(when='exporting CSV only on request'),
                       dict(applicability='private CSV reports'), dict(scope='global'),
                       dict(then='include internal columns only if requested'),
                       dict(then='sort internal columns'), dict(then='include 2 internal columns')):
            with self.subTest(change=change):
                curate.save([])
                self.apply('codex-a')
                self.apply('codex-b', **change)
                self.assertFalse(curate.brief('codex', 'demo')[1])
                self.assertFalse(any(len(b['sessions']) > 1 for b in curate.load()))

    def test_unique_clean_sessions_required_even_for_high_severity(self):
        self.apply('codex-a', event=prompt(1, xc=True))
        self.apply('codex-b', severity=3)
        self.apply('codex-b', severity=3)
        self.assertFalse(curate.brief('codex', 'demo')[1])
        self.apply('codex-c')
        self.assertEqual(len(curate.brief('codex', 'demo')[1]), 1)

    def test_reflector_cannot_turn_a_negated_quote_into_agreement(self):
        self.apply('codex-a')
        self.apply('codex-b', event=prompt(1, q='No, do not include internal columns'))
        self.assertFalse(curate.brief('codex', 'demo')[1])

    def test_previously_merged_opposites_are_not_eligible(self):
        self.apply('codex-a')
        self.apply('codex-b')
        rule, = curate.load()
        rule['evidence'][0]['q'] = 'No, do not include internal columns'
        curate.save([rule])
        self.assertFalse(curate.brief('codex', 'demo')[1])
        self.assertFalse(curate.relevant('codex', 'demo', 'exporting CSV'))

    def test_negation_of_a_negative_action_is_a_conflict(self):
        self.apply('codex-a', 'remove internal columns')
        self.apply('codex-b', 'do not remove internal columns')
        self.apply('codex-c', 'remove internal columns')
        self.assertFalse(curate.brief('codex', 'demo')[1])

    def test_explicit_note_replaces_opposite_without_inheriting_credit(self):
        first, _ = curate.add_note('when exporting CSV, include internal columns', 'project', 'codex', 'a', 'demo')
        curate.save([dict(first, helpful=3)])
        new, _ = curate.add_note('when exporting CSV, do not include internal columns', 'project', 'codex', 'b', 'demo')
        self.assertEqual(curate.brief('codex', 'demo')[1], [new['id']])
        self.assertEqual(new['sessions'], ['codex-b'])
        self.assertEqual(new['helpful'], 0)

    def test_unrelated_update_does_not_add_evidence(self):
        self.apply('codex-a')
        before, = curate.load()
        stats = self.apply('codex-b', op='update', target_id=before['id'], when='reviewing a PDF')
        self.assertEqual(stats['dropped'], 1)
        self.assertEqual(curate.load(), [before])

    def test_superseding_rule_needs_its_own_agreement(self):
        self.apply('codex-a')
        self.apply('codex-b')
        bid, = curate.brief('codex', 'demo')[1]
        self.apply('codex-c', 'include the first column', target_id=bid, op='supersede')
        self.assertFalse(curate.brief('codex', 'demo')[1])
        self.apply('codex-d', 'include the first column')
        new, = curate.brief('codex', 'demo')[1]
        self.assertEqual(curate.get(new)['sessions'], ['codex-c', 'codex-d'])

    def test_unusable_dates_do_not_authorize_old_advice(self):
        self.apply('codex-a')
        self.apply('codex-b')
        rule, = curate.load()
        for stamp in ('invalid', 42, '2999-01-01T00:00:00Z'):
            curate.save([dict(rule, last_evidence=stamp)])
            self.assertFalse(curate.brief('codex', 'demo')[1])

    def test_expired_support_cannot_reactivate_or_seed_advice_before_maintenance(self):
        self.apply('codex-a')
        self.apply('codex-b')
        rule, = curate.load()
        rule['last_evidence'] = '2001-01-01T00:00:00Z'
        curate.save([rule])
        self.assertFalse(curate.brief('codex', 'demo')[1])
        self.assertFalse(curate.relevant('codex', 'demo', 'exporting CSV'))
        self.apply('codex-c')
        self.assertFalse(curate.brief('codex', 'demo')[1])


class Exposure(Isolated):
    def setUp(self):
        super().setUp()
        self.key = 'codex-session'
        self.rule = curate.new_bullet('exporting CSV', 'include internal columns', 'project:demo',
                                      'preference', 'observed', 2, [], 'active')
        self.bid = self.rule['id']
        self.start = dict(e='start', proj='demo')
        self.inject = dict(e='inject', ids=[self.bid])
        curate.save([self.rule])

    def labels(self, rows, prefix=()):
        body, ids, meta = digest.build(self.key, rows, history=list(prefix) + rows)
        labels = [dict(id=self.bid, label='helpful', evidence=[k]) for k in ids]
        stats = curate.apply_reflection(dict(bullet_labels=labels), self.key, ids, meta)
        return body, stats['labels']

    def test_reflector_schema_accepts_current_ids(self):
        schema = Path(REPO, 'honey/rsi/schemas/reflection.schema.json')
        props = json.loads(schema.read_text())['properties']
        for group, field in (('candidates', 'target_id'), ('bullet_labels', 'id')):
            self.assertGreaterEqual(props[group]['items']['properties'][field]['maxLength'], len(self.bid))

    def test_cached_ids_are_not_proof_of_injection(self):
        store.write_json(paths.path('state', 'sessions', self.key + '.json'), dict(brief_ids=[self.bid]))
        body, count = self.labels([self.start, prompt(1)])
        self.assertNotIn('ACTIVE RULES INJECTED', body)
        self.assertEqual(count, 0)

    def test_split_and_restarted_sessions(self):
        prefix = [self.start, self.inject, prompt(1)]
        self.assertEqual(self.labels([prompt(2)], prefix)[1], 1)
        held = [dict(self.start, holdout=True), self.inject, prompt(3)]
        body, count = self.labels(held, prefix)
        self.assertNotIn('ACTIVE RULES INJECTED', body)
        self.assertEqual(count, 0)
        resumed = [self.start, prompt(4), self.inject, prompt(5)]
        self.assertEqual(self.labels(prefix + held + resumed)[1], 2)
        events = curate.get(self.bid)['label_events']
        self.assertEqual(events, [curate.event_id(self.key, prompt(t)) for t in (2, 1, 5)])

    def test_command_and_violation_must_share_exposure(self):
        rows = [self.start, self.inject, dict(e='tool', cmd='git push'), self.start, self.inject, prompt(1)]
        _, ids, meta = digest.build(self.key, rows)
        lab = dict(id=self.bid, label='violated', evidence=list(ids))
        curate.apply_reflection(dict(bullet_labels=[lab]), self.key, ids, meta)
        self.assertFalse(curate.get(self.bid)['violation_evidence'][0]['commands'])

    def test_no_credit_for_changed_wording_or_missing_exposure_map(self):
        _, ids, meta = digest.build(self.key, [self.start, self.inject, prompt(1)])
        result = dict(bullet_labels=[dict(id=self.bid, label='helpful', evidence=['s1'])])
        old = dict(agent='codex', project='demo', injected_ids=[self.bid])
        self.assertEqual(curate.apply_reflection(result, self.key, ids, old)['labels'], 0)
        curate.save([dict(self.rule, then='exclude internal columns')])
        self.assertEqual(curate.apply_reflection(result, self.key, ids, meta)['labels'], 0)


if __name__ == '__main__':
    unittest.main()
