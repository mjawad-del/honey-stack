"""Public reflection/lifecycle checks with isolated session data and no paid calls."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from helpers import REPO
from honey import paths
from honey.rsi import cli, curate, digest, guards, instructions, observe, reflect, store, text


def lesson(scope='project:alpha', tag='alpha', source='observed'):
    return curate.new_bullet('reviewing ' + tag, 'Preserve ' + tag + ' formatting', scope, 'preference',
                             source, 2, [dict(sid='codex-old', ts=text.now(), quarantined=False)], 'active')


def prompt(t):
    return dict(e='prompt', origin='user', t=t, ts=text.now(), sig=['correction'], q='Preserve formatting.')


def candidate(op='new', target='', scope='project'):
    return dict(op=op, target_id=target, scope=scope, when='reviewing output', then='Preserve approved spacing',
                evidence=['s1'], non_obvious=True, durable=True, material=True, severity=2,
                counterfactual='Formatting could drift')


class Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, HONEY_HOME=str(self.root / 'state'), CODEX_HOME=str(self.root / 'codex'),
                         CLAUDE_CONFIG_DIR=str(self.root / 'claude'), HONEY_FAKE_LLM=str(self.root / 'fake.json'))
        env.start()
        self.addCleanup(env.stop)
        store.write_json(os.environ['HONEY_FAKE_LLM'], {})


class RuleScopes(Isolated):
    def test_unknown_or_mismatched_note_scope_never_becomes_global(self):
        for scope, project in [('project', ''), ('project:alpha', 'beta'), ('typo', 'beta')]:
            b, _ = curate.add_note('Preserve the approved choices', scope, 'codex', 'one', project)
            self.assertIsNone(b)
        self.assertFalse(curate.load())

    def test_legacy_graduations_are_reported_without_reactivation(self):
        b = lesson('global')
        b.update(status='archived', why='reviewed [graduated to instructions]')
        curate.save([b])
        self.assertEqual(digest.scope_audit()['legacy_global_graduations'], 1)
        self.assertEqual(curate.load(), [b])

    def test_truncated_signal_cannot_be_cited_by_a_reflector(self):
        rows = [dict(e='start', proj='beta'), dict(prompt(1), q='removed by truncation', sig=[]),
                dict(prompt(2), q='newer correction ' * 50)]
        with patch.object(digest, 'DIGEST_MAX', 450):
            body, ids, _ = digest.build('codex-long', rows)
        self.assertNotIn('removed by truncation', body)
        self.assertNotIn('s1', ids)

    def test_fuzzy_match_cannot_promote_another_session_using_quarantined_evidence(self):
        key = 'codex-beta'
        op = candidate()
        _, ids, meta = digest.build(key, [dict(e='start', proj='beta'), prompt(1)])
        curate.apply_reflection(dict(candidates=[op]), key, ids, meta)
        before = curate.load()
        key = 'codex-untrusted'
        _, ids, meta = digest.build(key, [dict(e='start', proj='beta'), dict(prompt(1), xc=True)])
        curate.apply_reflection(dict(candidates=[op]), key, ids, meta)
        curate.maintain()
        self.assertEqual(curate.load(), before)

    def test_incremental_reflection_keeps_identity_and_detects_conflicting_identity(self):
        key = 'codex-beta'
        rows = [dict(e='start', proj='beta'), prompt(1), prompt(2), prompt(3)]
        reflect._mark(key, 'skipped:no-signal', 1)
        store.write_json(os.environ['HONEY_FAKE_LLM'], {'candidates': [candidate()]})
        self.assertEqual(reflect.reflect_session(key, rows), 'ok')
        meta = store.read_json(paths.path('digests', key + '.json'))['meta']
        self.assertEqual(meta['project'], 'beta')
        self.assertEqual([b['scope'] for b in curate.load()], ['project:beta'])
        for inputs in ([], [{'e': 'start', 'proj': 'beta'}, {'e': 'start', 'proj': 'alpha'}]):
            _, ids, meta = digest.build('codex-unknown', inputs + [prompt(1)])
            self.assertFalse(meta['project'])
            self.assertEqual(curate.apply_reflection({'candidates': [candidate()]}, 'codex-unknown', ids, meta)['dropped'], 1)
        store.write_json(paths.path('state', 'sessions', key + '.json'), {'project': 'alpha'})
        self.assertFalse(digest.build(key, rows)[2]['project'])

    def test_candidates_injected_and_forgotten_rules_are_filtered_before_ranking(self):
        outside = [lesson(tag='private' + str(i)) for i in range(13)] + [lesson('agent:claude', 'other-host')]
        inside = [lesson('project:beta', 'local'), lesson('global', 'shared'), lesson('agent:codex', 'mine')]
        curate.save(outside + inside)
        store.write_json(paths.path('state', 'sessions', 'codex-beta.json'),
                         {'brief_ids': [r['id'] for r in outside + inside]})
        store.write_jsonl(paths.path('never.jsonl'), [{'id': outside[0]['id'], 'text': 'hidden hint'},
                                                       {'scope': 'project:beta', 'text': 'local hint'}])
        body, _, _ = digest.build('codex-beta', [dict(e='start', proj='beta'), prompt(1)])
        for b in outside:
            self.assertNotIn(b['id'], body)
        for b in inside:
            self.assertIn(b['id'], body.split('EXISTING RULES')[-1])
        self.assertNotIn('hidden hint', body)
        self.assertIn('local hint', body)

    def test_cross_scope_and_user_stated_updates_do_not_mutate_or_inherit(self):
        protected = [lesson(), lesson('global', 'shared'), lesson('agent:claude', 'other-host'),
                     lesson('project:beta', 'personal', 'user-stated')]
        curate.save(protected)
        _, ids, meta = digest.build('codex-beta', [dict(e='start', proj='beta'), prompt(1)])
        for original in protected:
            for op in ('update', 'supersede'):
                change = candidate(op, original['id'])
                stats = curate.apply_reflection({'candidates': [change]}, 'codex-beta', ids, meta)
                self.assertEqual(stats['dropped'], 1)
            self.assertEqual(curate.get(original['id']), original)
        for scope in ('project:alpha', 'agent:claude', 'invalid'):
            self.assertEqual(curate.apply_reflection({'candidates': [candidate(scope=scope)]}, 'codex-beta', ids, meta)['dropped'], 1)
        self.assertEqual(len(curate.load()), len(protected))

    def test_labels_require_matching_scope_and_an_actual_injection(self):
        rules = [lesson(), lesson('global', 'shared'), lesson('project:beta', 'local')]
        curate.save(rules)
        key = 'codex-beta'
        store.write_json(paths.path('state', 'sessions', key + '.json'), {'brief_ids': [b['id'] for b in rules[:2]]})
        rows = [dict(e='start', proj='beta'), dict(e='inject', ids=[b['id'] for b in rules[:2]]), prompt(1)]
        _, ids, meta = digest.build(key, rows)
        labels = [dict(id=b['id'], label='helpful', evidence=['s1']) for b in rules]
        result = curate.apply_reflection({'bullet_labels': labels}, key, ids, meta)
        self.assertEqual(result['labels'], 1)
        self.assertEqual([curate.get(b['id'])['helpful'] for b in rules], [0, 1, 0])

    def test_late_injection_cannot_receive_credit_for_an_earlier_outcome(self):
        rule = lesson()
        curate.save([rule])
        rows = [dict(e='start', proj='alpha'), prompt(1), dict(e='inject', ids=[rule['id']]), prompt(2)]
        _, ids, meta = digest.build('codex-late', rows)
        labels = [dict(id=rule['id'], label='helpful', evidence=[k]) for k in ids]
        result = curate.apply_reflection({'bullet_labels': labels}, 'codex-late', ids, meta)
        self.assertEqual(result['labels'], 1)
        self.assertEqual(curate.get(rule['id'])['label_events'], [curate.event_id('codex-late', rows[-1])])

    def test_ambiguous_project_cannot_create_global_rules_or_modify_a_shared_one(self):
        rule = lesson('global')
        curate.save([rule])
        rows = [dict(e='start', proj='alpha'), dict(e='start', proj='beta'), dict(e='inject', ids=[rule['id']]), prompt(1)]
        _, ids, meta = digest.build('codex-split', rows)
        labels = [dict(id=rule['id'], label='harmful', evidence=['s1'])]
        result = curate.apply_reflection(dict(candidates=[candidate(scope='global')], bullet_labels=labels),
                                         'codex-split', ids, meta)
        self.assertEqual((result['candidates'], result['labels']), (0, 0))
        self.assertEqual(curate.load(), [rule])

    def test_conflicting_identity_is_quarantined_before_persisting_or_sending_a_digest(self):
        key = 'codex-time'
        rows = [dict(e='start', proj='alpha'), prompt(1), dict(e='start', proj='beta'), prompt(2), prompt(3)]
        with patch.object(reflect, 'call_llm', return_value=({}, 0, 'fake')) as model:
            self.assertEqual(reflect.reflect_session(key, rows), 'skipped')
            model.assert_not_called()
        self.assertFalse(os.path.exists(paths.path('digests', key + '.json')))
        self.assertNotIn('Preserve formatting.', digest.build(key, rows)[0])

    def test_scope_audit_counts_references_without_rewriting_or_echoing_input(self):
        same = lesson('project:beta', 'local')
        foreign = lesson()
        foreign['id'] = 'b-abc123'  # older ledgers used six hex digits
        foreign['projects'] = ['alpha', 'beta']
        curate.save([same, foreign])
        key = 'codex-historical'
        header = f"EXISTING RULES (legacy): {foreign['id']} [active] WHEN private THEN example | {same['id']} [active] WHEN yes THEN ok"
        store.write_json(paths.path('digests', key + '.json'), {'meta': {}, 'digest': header})
        store.write_jsonl(observe.events_file(key), [dict(e='start', proj='beta')])
        files = lambda: {f: f.read_bytes() for f in self.root.rglob('*') if f.is_file()}
        before, out = files(), io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['scope-audit', '--json']), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['missing_project'], 1)
        self.assertEqual(report['recoverable_project'], 1)
        self.assertEqual(report['foreign_references'], 1)
        self.assertEqual(report['retained_project_references'], 1)
        self.assertEqual(report['ambiguous_project_rules'], 1)
        self.assertNotIn('private', out.getvalue())
        self.assertNotIn('beta', out.getvalue())
        self.assertEqual(before, files())

    def test_valid_global_and_scoped_target_are_not_lost(self):
        rules = [lesson(), lesson('global', 'shared')]
        curate.save(rules)
        _, ids, meta = digest.build('codex-alpha', [dict(e='start', proj='alpha'), prompt(1)])
        changes = [dict(candidate('update', b['id'], b['scope']), when=b['when'], then=b['then']) for b in rules]
        self.assertEqual(curate.apply_reflection({'candidates': changes}, 'codex-alpha', ids, meta)['candidates'], 2)
        self.assertTrue(all('codex-alpha' in b['sessions'] for b in curate.load()))

class GuardReplay(Isolated):
    def test_scoped_warning_only_while_active(self):
        b = lesson()
        curate.save([b])
        guards.save([dict(id='g-temp', bullet=b['id'], regex='^npm', action='warn', status='active', message='test')])
        self.assertEqual(guards.check('npm test', '', agent='codex', project='beta'), (None, None))
        self.assertEqual(guards.check('npm test', '', agent='codex', project='alpha'), ('test', 'warn'))
        self.assertTrue(curate.forget(b['id']))
        self.assertEqual(guards.check('npm test', '', agent='codex', project='alpha'), (None, None))
        self.assertNotEqual(guards.load()[0]['status'], 'active')

    def test_forget_disables_linked_global_warning(self):
        b = lesson('global')
        curate.save([b])
        guards.save([dict(id='g-forget', bullet=b['id'], regex='^npm', action='warn', status='active', message='test')])
        self.assertEqual(guards.check('npm test', ''), ('test', 'warn'))
        self.assertTrue(curate.forget(b['id']))
        self.assertEqual(guards.check('npm test', ''), (None, None))

class Graduation(Isolated):
    def graduated(self):
        source = lesson('global', 'shared')
        source.update(activated='2024-01-01T00:00:00Z', helpful=3)
        curate.save([source])
        self.claude = instructions.target('claude')
        store.write_text(self.claude, '# User notes\n')
        proposal = instructions.graduate()[0]
        instructions.apply(proposal)
        return source['id'], proposal['id']

    def test_only_host_with_managed_line_loses_brief_and_revert_restores_it(self):
        bid, pid = self.graduated()
        self.assertNotIn(bid, curate.brief('claude', 'alpha')[1])
        self.assertIn(bid, curate.brief('codex', 'alpha')[1])
        self.assertEqual(instructions.graduate(), [])
        instructions.revert(pid)
        self.assertIn(bid, curate.brief('claude', 'alpha')[1])
        self.assertIn(bid, curate.brief('codex', 'alpha')[1])

    def test_replaying_a_graduation_preserves_undo_and_ownership(self):
        bid, pid = self.graduated()
        path = paths.path('proposals', pid + '.json')
        saved = store.read_json(path)
        instructions.apply(saved)
        self.assertTrue(curate.get(bid)['deliveries']['claude']['inserted'])
        self.assertEqual(store.read_json(path)['before'], '# User notes\n')
        instructions.revert(pid)
        self.assertEqual(Path(self.claude).read_text(encoding='utf-8'), '# User notes\n')

    def test_prepared_edit_recovers_after_process_loss_without_overwriting_new_text(self):
        source = lesson('global', 'shared')
        source.update(activated='2024-01-01T00:00:00Z', helpful=3)
        curate.save([source])
        fp = instructions.target('claude')
        store.write_text(fp, '# Personal\n')
        row = instructions.graduate()[0]
        with patch.object(store, 'write_text', side_effect=OSError('disk full')), self.assertRaises(OSError):
            instructions.apply(row)
        saved = store.read_json(paths.path('proposals', row['id'] + '.json'))
        self.assertEqual(saved['before'], '# Personal\n')
        store.write_text(fp, '# Later edits\n')
        with self.assertRaises(ValueError):
            instructions.apply(saved)
        self.assertEqual(Path(fp).read_text(encoding='utf-8'), '# Later edits\n')
        store.write_text(fp, '# Personal\n')
        instructions.apply(saved)
        self.assertIn('Preserve shared', Path(fp).read_text(encoding='utf-8'))

    def test_graduated_rule_retains_uncovered_host_after_decay(self):
        bid, _ = self.graduated()
        rule = curate.get(bid)
        rule['last_evidence'] = '2020-01-01T00:00:00Z'
        curate.save([rule])
        curate.maintain()
        self.assertIn(bid, curate.brief('codex', '')[1])

    def test_user_rejection_removes_only_the_linked_delivery(self):
        bid, _ = self.graduated()
        with patch.object(store, 'git_commit'), contextlib.redirect_stdout(io.StringIO()):
            cli.decide(bid, 'never')
        self.assertNotIn('Preserve shared', Path(self.claude).read_text(encoding='utf-8'))
        self.assertNotIn(bid, curate.brief('codex', '')[1])

    def test_explicit_forget_can_withdraw_a_proven_legacy_graduation_without_migration(self):
        bid, pid = self.graduated()
        old = curate.get(bid)
        del old['deliveries']
        old.update(status='archived', why='legacy [graduated to instructions]')
        curate.save([old])
        path = paths.path('proposals', pid + '.json')
        proposal = store.read_json(path)
        proposal['status'] = 'applied'
        del proposal['edit']['version']
        store.write_json(path, proposal)
        with open(self.claude, 'a', encoding='utf-8') as handle:
            handle.write('- Later user addition\n')
        curate.forget(bid)
        after = Path(self.claude).read_text(encoding='utf-8')
        self.assertIn('Later user addition', after)
        self.assertNotIn('Preserve shared', after)

    def test_forget_removes_only_its_managed_line_and_preserves_later_user_edits(self):
        bid, _ = self.graduated()
        with open(self.claude, 'a', encoding='utf-8') as handle:
            handle.write('- My later edit\n')
        curate.forget(bid)
        after = Path(self.claude).read_text(encoding='utf-8')
        self.assertIn('- My later edit', after)
        self.assertNotIn('Preserve shared formatting', after)
        self.assertNotIn(bid, curate.brief('codex', 'alpha')[1])

    def test_forget_does_not_touch_a_line_edited_by_user(self):
        bid, _ = self.graduated()
        changed = Path(self.claude).read_text(encoding='utf-8').replace('Preserve shared', 'Preserve custom')
        store.write_text(self.claude, changed)
        self.assertIn(bid, curate.brief('claude', 'alpha')[1])
        curate.forget(bid)
        self.assertEqual(Path(self.claude).read_text(encoding='utf-8'), changed)

    def test_changed_source_blocks_pending_graduation(self):
        source = lesson('global')
        source.update(activated='2024-01-01T00:00:00Z', helpful=3)
        curate.save([source])
        proposal = instructions.graduate()[0]
        source['then'] = 'New wording'
        curate.save([source])
        with self.assertRaises(ValueError):
            instructions.apply(proposal)
        self.assertFalse(Path(instructions.target('claude')).exists())

class Violations(Isolated):
    def setUp(self):
        super().setUp()
        self.b = lesson()
        curate.save([self.b])
        store.write_json(os.environ['HONEY_FAKE_LLM'], dict(enforceable=True, regex='^npm test', action='warn', message='use fixtures'))
        for i, (project, command) in enumerate([('alpha', 'ls'), ('beta', 'npm test private')]):
            store.write_jsonl(observe.events_file('codex-other-' + str(i)),
                              [dict(e='start', proj=project), dict(e='tool', cmd=command)])

    def violation(self, name):
        sid = 'codex-' + name
        rows = [dict(e='start', proj='alpha'), dict(e='inject', ids=[self.b['id']]),
                dict(e='tool', cmd='git status', t=2), dict(e='tool', cmd='npm test ' + name, t=2), prompt(3)]
        store.write_jsonl(observe.events_file(sid), rows)
        _, ids, meta = digest.build(sid)
        evidence = [k for k, v in ids.items() if v.get('e') == 'prompt' or v.get('cmd') == 'npm test ' + name]
        lab = dict(id=self.b['id'], label='violated', evidence=evidence)
        for _ in range(2):
            curate.apply_reflection(dict(bullet_labels=[lab]), sid, ids, meta)

    def test_origin_is_not_a_violation_and_exact_events_are_not_negatives(self):
        self.violation('a')
        self.violation('b')
        rule = curate.get(self.b['id'])
        self.assertEqual(rule['violations'], 2)
        self.assertTrue(all('npm test a' != c for c in guards._commands(exclude=set(rule['sessions']))))
        self.assertEqual(len(guards.propose_all()), 1)
        g = guards.load()[0]
        self.assertEqual(g['verify']['replay_hits'], 2)
        self.assertEqual(g['verify']['replay_n'], 2)
        self.assertEqual(g['verify']['fp_n'], 1)
        guards.activate(g['id'])
        self.assertEqual(guards.check('npm test', '', project='alpha')[1], 'warn')
        self.violation('c')
        self.assertIsNone(guards.check('npm test', '', project='alpha')[1])
        with self.assertRaises(ValueError):
            guards.activate(g['id'])
        self.assertEqual(len(guards.propose_all()), 1)
        self.assertEqual(guards.load()[-1]['verify']['replay_n'], 3)

    def test_origin_sessions_without_linked_evidence_cannot_supply_positives(self):
        self.b.update(violations=2, sessions=['codex-legacy'])
        curate.save([self.b])
        store.write_jsonl(observe.events_file('codex-legacy'), [dict(e='tool', cmd='npm test')])
        with patch.object(reflect, 'call_llm', side_effect=AssertionError('origin evidence is not a violation')):
            self.assertEqual(guards.propose_all(), [])

    def test_replay_includes_prompt_exemptions_and_rejects_changed_expressions(self):
        self.violation('one')
        self.violation('two')
        store.write_json(os.environ['HONEY_FAKE_LLM'], dict(enforceable=True, regex='^npm test',
                         unless_prompt='.*', action='warn', message='always exempt'))
        self.assertFalse(guards.propose_all())
        self.violation('three')
        store.write_json(os.environ['HONEY_FAKE_LLM'], dict(enforceable=True, regex='^npm test',
                         unless_prompt='approved', action='warn', message='ask first'))
        self.assertEqual(len(guards.propose_all()), 1)
        guard = guards.load()[0]
        guard['regex'] = '^ls'
        guards.save([guard])
        with self.assertRaises(ValueError):
            guards.activate(guard['id'])

class ReflectionBudgets(Isolated):
    def test_estimates_are_not_reported_as_measured_spending(self):
        store.write_jsonl(paths.path('costs.jsonl'), [
            dict(job='patch', ts=text.now(), usd=0.25, estimated=True),
            dict(job='reflect', ts=text.now(), usd=0.01),
            dict(job='audit', ts=text.now(), usd=None)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.status(True)
        status = json.loads(out.getvalue())
        self.assertEqual(status['unknown_cost_calls_this_month'], 2)
        self.assertEqual(status['usd_this_month'], 0.01)
        self.assertEqual(status['reserved_usd_this_month'], 0.25)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(['costs'])
        self.assertIn('known subtotal $0.0100', out.getvalue())
        self.assertIn('2 calls with unknown cost', out.getvalue())

    def test_auxiliary_provider_attempts_are_timed_and_counted_once(self):
        b = lesson('global')
        curate.save([b])
        store.write_text(instructions.target('claude'), '# personal preferences\n')
        providers = [('claude', 'first'), ('codex', 'second')]
        with patch.object(reflect, 'engines', return_value=providers), \
                patch.object(reflect, 'call_llm', side_effect=[RuntimeError('quota'), ({}, None, 'codex')]):
            instructions.llm_audit()
        costs = store.read_jsonl(paths.path('costs.jsonl'))
        self.assertEqual([(c['job'], c['engine'], c['attempt'], c['ok']) for c in costs],
                         [('audit', 'claude', 1, False), ('audit', 'codex', 2, True)])
        self.assertTrue(all(c['duration_ms'] >= 0 and c['usd'] is None for c in costs))

    def test_cap_evaluated_per_provider_and_all_caps_defer_without_attempt(self):
        def exhaust(engine):
            for _ in range(reflect.budgets()['max_failed_reflections_per_day']):
                store.append_jsonl(paths.path('costs.jsonl'), dict(ts=text.now(), job='reflect', engine=engine,
                                                                 ok=False, usd=None))
        exhaust('claude')
        providers = [('claude', 'one'), ('codex', 'two')]
        with patch.object(reflect, 'engines', return_value=providers), \
                patch.object(reflect, 'call_llm', return_value=({}, None, 'codex')) as model:
            self.assertEqual(reflect.reflect_session('claude-one', [prompt(i) for i in range(3)]), 'ok')
            self.assertEqual(model.call_args.kwargs['only'], 'codex')
            last = store.read_jsonl(paths.path('costs.jsonl'))[-1]
            self.assertIsNone(last['usd'])
            self.assertEqual(last['engine'], 'codex')
            self.assertGreaterEqual(last['duration_ms'], 0)
            self.assertEqual(last['attempt'], 1)
            exhaust('codex')
            self.assertEqual(reflect.reflect_session('claude-two', [prompt(i) for i in range(3)]), 'deferred')
            self.assertEqual(model.call_count, 1)

    def test_no_change_rerun_is_an_idempotent_skip(self):
        rows = [prompt(i) for i in range(3)]
        with patch.object(reflect, 'call_llm', return_value=({}, 0, 'fake')) as model:
            self.assertEqual(reflect.reflect_session('codex-done', rows), 'ok')
            self.assertEqual(reflect.reflect_session('codex-done', rows), 'skipped')
            self.assertEqual(model.call_count, 1)

    def test_model_does_not_hold_ledger_lock_and_changed_input_defers(self):
        key = 'codex-racing'
        rows = [dict(e='start', proj='alpha'), prompt(1), prompt(2), prompt(3)]
        store.write_jsonl(observe.events_file(key), rows)
        locks = []
        def model(*args, **kwargs):
            with store.lock(blocking=False) as got:
                locks.append(got)
            with store.job_lock(blocking=False) as second_owner:
                locks.append(second_owner)
            store.append_jsonl(observe.events_file(key), prompt(4))
            return {'candidates': [candidate()]}, 0, 'fake'
        with store.job_lock(), patch.object(reflect, 'call_llm', side_effect=model):
            result = reflect.reflect_session(key, rows)
        self.assertEqual(locks, [True, False])
        self.assertEqual(result, 'deferred')
        self.assertFalse(curate.load())
        self.assertEqual(reflect._processed()[key], 0)

class ReflectionQueue(Isolated):
    def test_session_that_changes_behind_an_unlocked_job_waits_for_a_new_snapshot(self):
        from honey.rsi import autonomy, improve
        keys = ['codex-older', 'codex-newer']
        for i, key in enumerate(keys):
            file = observe.events_file(key)
            store.write_jsonl(file, [dict(e='start', proj='alpha'), prompt(1), prompt(2), prompt(3), dict(e='end')])
            os.utime(file, (1700000000 + i, 1700000000 + i))
        def provider(*args, **kwargs):
            store.append_jsonl(observe.events_file(keys[1]), dict(e='start', proj='other'))
            return {}, None, 'fake'
        with patch.object(reflect, 'call_llm', side_effect=provider) as model, \
                patch.object(improve, 'run'), patch.object(autonomy, 'run'), patch.object(store, 'git_commit'):
            reflect.run_pending()
        self.assertEqual(model.call_count, 1)
        self.assertEqual([key for key, _ in reflect.due_sessions()], [keys[1]])

    def test_session_argument_cannot_glob_multiple_sources(self):
        store.write_jsonl(observe.events_file('codex-one'), [prompt(1)])
        store.write_jsonl(observe.events_file('codex-two'), [prompt(1)])
        self.assertEqual(digest.load_events('codex-*'), [])
        self.assertEqual(digest.load_events('../one'), [])

    def test_index_retains_negative_skill_names_without_storing_event_payload(self):
        key = 'codex-skill'
        rows = [dict(e='skill_outcome', outcome=outcome, name='honey:' + name, q='private')
                for name, outcome in [('ship', 'neg'), ('ship', 'neg'), ('debug', 'misfire'), ('verify', 'pos')]]
        store.write_jsonl(observe.events_file(key), rows)
        reflect.due_sessions()
        entry = store.read_json(paths.path('state', 'reflection-index.json'))[key]
        self.assertEqual(entry['negative_skills'], ['debug', 'ship'])
        self.assertNotIn('private', json.dumps(entry))

    def test_cold_scan_then_unchanged_and_changed_files_avoid_history_reads(self):
        files = [observe.events_file(k) for k in ('codex-other', 'codex-changes')]
        for fp in files:
            store.write_jsonl(fp, [dict(e='start', proj='alpha'), dict(e='end')])
        prior = paths.path('events', '1998-01', 'codex-changes.jsonl')
        store.write_jsonl(prior, [dict(e='start', proj='alpha')])
        for key, rows in reflect.due_sessions():
            self.assertEqual(reflect.reflect_session(key, rows), 'skipped')
        with patch.object(store, 'read_jsonl', wraps=store.read_jsonl) as reads:
            self.assertEqual(reflect.due_sessions(), [])
            self.assertFalse(any(call.args[0] in files + [prior] for call in reads.call_args_list))
            store.append_jsonl(files[1], dict(e='end'))
            self.assertEqual([(k, len(rows)) for k, rows in reflect.due_sessions()], [('codex-changes', 4)])
            self.assertEqual([call.args[0] for call in reads.call_args_list if call.args[0] in files], files[1:])

    def test_deferred_and_previously_open_sessions_are_reconsidered(self):
        file = observe.events_file('codex-open')
        store.write_jsonl(file, [dict(e='start', proj='alpha')])
        self.assertFalse(reflect.due_sessions())
        with patch.object(reflect.time, 'time', return_value=os.path.getmtime(file) + 86400):
            self.assertEqual(reflect.due_sessions()[0][0], 'codex-open')
            reflect._mark('codex-open', 'deferred:weekly budget', 0)
            self.assertEqual(reflect.due_sessions()[0][0], 'codex-open')

    def test_invalid_cache_is_safe_to_rebuild(self):
        key = 'codex-new'
        store.write_jsonl(observe.events_file(key), [dict(e='end')])
        store.write_json(paths.path('state', 'reflection-index.json'), {key: {'count': 'oops'}})
        self.assertEqual([k for k, rows in reflect.due_sessions()], [key])

class ObservationAccounting(Isolated):
    def test_observer_and_reflector_share_one_failure_for_the_invoked_revision(self):
        from types import SimpleNamespace
        from honey.rsi import revisions
        ctx = SimpleNamespace(key='codex-one', agent='codex', sid='one',
                              state={'turn': 1, 'task': {'id': 'a'}})
        observe.skill_invoked(ctx, 'honey:ship', 'model', 'fixture')
        version = revisions.skill_sha('ship')
        self.assertTrue(version)
        ctx.state['turn'] = 2
        observe.user_prompt(ctx, 'No, the ship skill failed: I said do not open a PR.', ['correction'])
        rows = digest.load_events(ctx.key)
        self.assertEqual([r['e'] for r in rows], ['skill', 'prompt', 'skill_outcome'])
        self.assertTrue(all(r.get('skill_sha') == version for r in rows))
        self.assertIs(rows[1].get('delusional'), False)
        _, ids, meta = digest.build(ctx.key, rows)
        res = {'skill_feedback': [dict(skill='honey:ship', outcome='failed', evidence=['s2'], issue='opened PR')]}
        for _ in range(2):
            curate.observe_only(ctx.key, rows)
            curate.apply_reflection(res, ctx.key, ids, meta)
        sc = store.read_json(paths.path('scorecards.json'))['ship']
        self.assertEqual((sc['inv_model'], sc['neg'], sc['failed']), (1, 1, 0))
        feedback = store.read_jsonl(paths.path('skill-feedback.jsonl'))
        self.assertEqual(len(feedback), 1)
        self.assertEqual(feedback[0]['skill_sha'], version)
        self.assertEqual(feedback[0]['evidence'][0]['skill_sha'], version)

    def test_split_sessions_actual_exposure_modes_holdout_and_replay(self):
        with patch('time.time_ns', return_value=1):
            local, foreign = lesson(), lesson('project:beta')
        self.assertNotEqual(local['id'], foreign['id'])
        curate.save([local, foreign])
        first = [dict(e='start', proj='alpha', delusional=True), prompt(1),
                 dict(e='inject', ids=[local['id'], foreign['id']])]
        tail = [dict(prompt(2), delusional=False), dict(e='inject', ids=[local['id']]),
                dict(prompt(3), delusional=True, sig=[])]
        for _ in range(2):
            curate.observe_only('codex-a', first)
            curate.observe_only('codex-a', tail, history=first + tail)
            curate.observe_only('codex-b', [dict(e='start', proj='alpha', holdout=True), prompt(1)])
        week = next(iter(store.read_json(paths.path('profile.json'))['weekly'].values()))
        self.assertEqual((week['sessions'], week['user_turns'], week['correction']), (2, 4, 3))
        self.assertEqual((week['exposed_sessions'], week['exposed_turns'], week['exposed_correction']), (1, 2, 1))
        self.assertEqual((week['holdout_sessions'], week['holdout_turns'], week['holdout_correction']), (1, 1, 1))
        self.assertEqual((week['plain_sessions'], week['plain_turns'], week['delusional_sessions'],
                          week['delusional_turns']), (2, 2, 1, 2))
        self.assertEqual([curate.get(b['id'])['injected'] for b in (local, foreign)], [1, 0])

    def test_prior_week_is_not_fresh_evidence_or_a_current_correction(self):
        rows = [dict(prompt(1), ts='2017-07-03T12:00:00Z'), dict(prompt(2), sig=[])]
        curate.observe_only('claude-week', rows)
        weeks = store.read_json(paths.path('profile.json'))['weekly']
        self.assertEqual(len(weeks), 2)
        self.assertEqual(weeks.pop('2017-W27:claude')['correction'], 1)
        self.assertEqual(next(iter(weeks.values()))['correction'], 0)

    def test_crash_after_ledger_commit_before_mark_does_not_reapply_or_repay(self):
        rows = [dict(e='start', proj='alpha'), prompt(1), prompt(2), prompt(3)]
        res = dict(candidates=[candidate()], progress=[dict(domain='tests', direction='growing', evidence=['s1'])])
        with patch.object(reflect, 'call_llm', return_value=(res, 0.05, 'fake')) as model:
            with self.assertRaises(OSError), patch.object(reflect, '_mark', side_effect=OSError('disk full')):
                reflect.reflect_session('claude-crash', rows)
            reflect.reflect_session('claude-crash', rows)
            self.assertEqual(model.call_count, 1)
        self.assertEqual(reflect._processed()['claude-crash'], len(rows))
        self.assertEqual(len(curate.load()[0]['evidence']), 1)
        self.assertEqual(store.read_json(paths.path('profile.json'))['domains']['tests']['growing'], 1)

class AuxiliaryJobs(Isolated):
    def test_legacy_golden_rebuilds_scoped_input_without_answers_and_checks_caps(self):
        from honey.rsi import golden
        rule = lesson()
        curate.save([rule])
        for key, project in [('codex-eligible', 'alpha'), ('codex-foreign', 'beta'), ('codex-missing', '')]:
            store.append_jsonl(paths.path('golden.jsonl'), dict(id=rule['id'], sessions=[key], decision='apply',
                                                               when=rule['when'], then=rule['then']))
            store.write_json(paths.path('digests', key + '.json'), dict(digest='foreign private text', meta={}))
            if project:
                store.write_jsonl(observe.events_file(key), [dict(e='start', proj=project), prompt(1)])
        with patch.object(reflect, 'call_llm', return_value=({}, None, 'fake')) as model:
            golden.run()
            self.assertEqual(model.call_count, 1)
            body = model.call_args.args[1]
            self.assertIn('Preserve formatting.', body)
            self.assertNotIn('foreign private text', body)
            self.assertNotIn(rule['then'], body)
            model.reset_mock()
            store.write_json(paths.path('config.json'), dict(budgets=dict(weekly_usd=0)))
            golden.run()
            model.assert_not_called()

    def test_bootstrap_partitions_source_projects_and_rechecks_unlocked_inputs(self):
        from honey.rsi import bootstrap
        def memory(project, note):
            fp = Path(paths.claude_dir()) / 'projects' / project / 'memory' / 'feedback.md'
            store.write_text(str(fp), '---\ntype: feedback\n---\n' + note)
            return fp
        memory('alpha', 'For alpha')
        memory('beta', 'For beta')
        memory('foreign', '').write_bytes(b'\xfa\xff')  # opening foreign text as UTF-8 would raise
        claims, requests = [], []
        def model(system, body, schema, max_usd, **kwargs):
            with store.lock(blocking=False) as got:
                claims.append(got)
            with store.job_lock(blocking=False) as got:
                claims.append(got)
            requests.append((body, max_usd))
            if 'For alpha' in body:
                memory('alpha', 'Updated during request')
            return {'rules': [dict(when='always', then='Preserve user choices', scope='global', sources=[0])]}, None, 'fake'
        personal = dict(src='codex-memory:memory_summary.md', project='codex', text='Personal preference')
        with patch.object(paths, 'project_slug', return_value='alpha'), \
                patch.object(bootstrap, 'codex_memories', return_value=[personal]), \
                patch.object(bootstrap, 'history_baseline', return_value={'weeks': {}}), \
                patch.object(bootstrap.review, 'audit', return_value=[]), \
                patch.object(reflect, 'call_llm', side_effect=model), patch.object(store, 'git_commit'), \
                contextlib.redirect_stdout(io.StringIO()):
            bootstrap.run()
        self.assertEqual(claims, [True, False])
        self.assertEqual(len(requests), 1)
        body = requests[0][0]
        self.assertIn('For alpha', body)
        self.assertIn('Personal preference', body)
        self.assertNotIn('For beta', body)
        self.assertLessEqual(sum(cap for _, cap in requests), bootstrap.MAX_USD)
        self.assertFalse(curate.load())

if __name__ == "__main__":
    unittest.main()
