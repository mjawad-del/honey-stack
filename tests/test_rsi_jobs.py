"""Slow work keeps one owner, without blocking notes or losing stale input checks."""
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from helpers import REPO, TempHome
from honey import paths
from honey.rsi import autonomy, improve, publish, reflect, review, store, weekly


class JobLock(unittest.TestCase):
    def setUp(self):
        tmp = TempHome()
        self.addCleanup(tmp.cleanup)
        context = patch.dict(os.environ, HONEY_HOME=tmp.name)
        context.start()
        self.addCleanup(context.stop)

    def test_weekly_releases_global_mutex_during_network_request(self):
        from honey.rsi import radar
        file = paths.path("test-sources.json")
        store.write_json(file, {"sources": [{"name": "test", "repo": "example", "maps": {}}]})
        seen = []

        real = subprocess.run
        def run(args, **kwargs):
            if "clone" in args:
                with store.lock(blocking=False) as got:
                    seen.append(got)
                seen.append(weekly.run())
                return subprocess.CompletedProcess(args, 1, "", "")
            if "rev-parse" in args:
                return real(args, **kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.dict(os.environ, HONEY_RADAR_SOURCES=file), patch.object(radar.subprocess, "run", side_effect=run):
            weekly.run()
        self.assertEqual(seen, [True, {"skipped": "locked"}])

    def test_exception_restores_global_lock_and_releases_job(self):
        with store.job_lock():
            with self.assertRaises(RuntimeError), store.unlocked():
                with store.lock(blocking=False) as held:
                    self.assertTrue(held)
                with self.assertRaisesRegex(SystemExit, "RSI job"):
                    with store.job_lock():
                        self.fail("second owner")
                raise RuntimeError("provider error")
            with store.lock(blocking=False) as held:
                self.assertFalse(held)
        with store.job_lock(blocking=False) as got:
            self.assertTrue(got)

    def test_a_queue_pass_reads_each_proposal_once_to_check_all_parents(self):
        autonomy.configure(True)
        for n in range(25):
            review.add(1, "toolkit_fix", "receipt warning", "", "", [], str(n))
        with patch.object(store, "read_json", wraps=store.read_json) as read:
            with store.job_lock():
                result = improve.run()
        self.assertEqual(result["skipped"], "no actionable skill evidence")
        reads = [call.args[0] for call in read.call_args_list
                 if os.path.dirname(call.args[0]) == paths.path("proposals")]
        self.assertEqual(len(reads), 25)
        self.assertEqual(len(set(reads)), 25)

    def test_all_linked_parents_are_checked(self):
        child = dict(id="p-child")
        rows = [dict(child="p-child", github_issue={"remote_state": state}) for state in ("open", "closed")]
        parents = review.parent_index(rows)
        self.assertIn("closed", review.remote_block_reason(child, parents))
        self.assertEqual(review.remote_block_reason(dict(id="p-other"), parents), "")

    def test_human_rejection_of_parent_cannot_be_bypassed_by_child(self):
        child = dict(id="p-child", status="pending")
        for status in ("skipped", "never"):
            parents = review.parent_index([dict(child="p-child", status=status)])
            with self.assertRaises(autonomy.Deferred):
                autonomy.validate_sources(child, parents)

    def test_failed_skill_search_reuses_incremental_index_and_per_pass_reads(self):
        autonomy.configure(True)
        for skill in ("debug", "verify"):
            review.add(1, "toolkit_fix", skill + " skill: workflow", "", "", [], skill)
        for i in range(6):
            file = paths.path("events", "month", f"codex-{i}.jsonl")
            store.write_jsonl(file, [{"e": "prompt", "q": "What changed?"}])
        reflect.due_sessions()
        with patch.object(store, "read_jsonl", wraps=store.read_jsonl) as read, store.job_lock():
            improve.run()
            self.assertFalse([c for c in read.call_args_list if c.args[0].startswith(paths.path("events"))])
            store.append_jsonl(file, {"e": "skill_outcome", "outcome": "neg", "name": "debug", "t": 1})
            improve.run()
            self.assertEqual([c.args[0] for c in read.call_args_list if c.args[0].startswith(paths.path("events"))], [file])

    def test_publication_network_relinquishes_ledger_but_keeps_job(self):
        def request(args, **kwargs):
            with store.lock(blocking=False) as available:
                self.assertTrue(available)
            with store.job_lock(blocking=False) as owner:
                self.assertFalse(owner)
            return subprocess.CompletedProcess(args, 0, "[]", "")
        with patch.object(paths, "source_repo", return_value=REPO), \
                patch.object(subprocess, "run", side_effect=request), store.job_lock():
            self.assertEqual(publish.gh("api", "fixture"), "[]")
            self.assertEqual(publish.git("fetch", "origin"), "[]")

    def test_revoking_a_proposal_during_a_remote_read_prevents_publication(self):
        settings = dict(enabled=True, suggestions=True, repository="example/honey", base="main")
        store.write_json(paths.path("config.json"), {"rsi": {"publish": settings}})
        row = review.add(1, "toolkit_fix", "receipt warning", "", "", [], "one")
        def request(*args):
            if args[0] == "api":
                review.decide(row["id"], "never")
                return "[[]]"
            return "https://github.com/example/honey/issues/1"
        with patch.object(publish, "repository", return_value=settings["repository"]), \
                patch.object(publish, "gh", side_effect=request) as gh, store.job_lock():
            result = publish.run()
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(result["suggestions"]["published"], [])
        self.assertEqual(review.all_proposals()[0]["status"], "never")

    def test_worker_crash_releases_both_locks(self):
        code = ("import os; from honey.rsi import store\n"
                "with store.job_lock():\n"
                "    with store.unlocked(): os._exit(77)")
        child = subprocess.run([sys.executable, "-c", code], cwd=REPO, timeout=10, capture_output=True)
        self.assertEqual(child.returncode, 77, child.stderr)
        with store.job_lock(blocking=False) as got:
            self.assertTrue(got)

    def test_off_can_interrupt_a_job_without_allowing_a_second_writer(self):
        settings = dict(enabled=True, suggestions=True, repository="example/honey", base="main")
        store.write_json(paths.path("config.json"), {"rsi": {"autonomous": True, "publish": settings}})
        with store.job_lock(), store.unlocked():
            for command in ("autonomy", "publish"):
                cmd = [sys.executable, os.path.join(REPO, "bin", "honey"), "rsi", command]
                with self.subTest(command=command):
                    result = subprocess.run([*cmd, "off"], capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
            with store.job_lock(blocking=False) as owner:
                self.assertFalse(owner)
        self.assertFalse(autonomy.enabled())
        self.assertFalse(publish.config()["enabled"])
        with self.assertRaises(publish.ChangedInputs):
            publish.require_current(settings)

    def test_a_paused_session_is_not_sent_to_a_fallback_provider(self):
        def first(*args, **kwargs):
            store.write_json(paths.path("state", "sessions", "claude-run.json"), {"rsi_off": True})
            raise RuntimeError("quota exceeded")
        with patch.object(reflect, "engines", return_value=[("claude","c"),("codex","x")]), \
                patch.object(reflect, "call_llm", side_effect=first) as model:
            with self.assertRaisesRegex(RuntimeError, "paused"):
                reflect.reflect_call("system", "user", {}, 0.05, "claude-run")
            self.assertEqual(model.call_count, 1)

    def test_recurrence_same_day_keeps_previous_application_and_review_history(self):
        first = review.add(1, "toolkit_fix", "Original warning", "", "", [], "one")
        review.decide(first["id"], "apply")
        second = review.add(1, "toolkit_fix", "Same issue again", "", "", [], "one")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(sorted(p["status"] for p in review.all_proposals()), ["applied", "pending"])

    def test_radar_rejects_results_if_sources_changed_during_network_io(self):
        from honey.rsi import radar
        file = paths.path("test-sources.json")
        state = paths.path("radar.json")
        store.write_json(file, {"sources": [{"name": "test", "repo": "example", "maps": {}}]})
        def request(*args, **kwargs):
            store.write_json(file, {"sources": []})
            return subprocess.CompletedProcess(args, 0, "a" * 40, "")
        with patch.dict(os.environ, HONEY_RADAR_SOURCES=file), \
                patch.object(radar, "_git", side_effect=request), store.job_lock():
            with self.assertRaisesRegex(ValueError, "changed"):
                radar.run()
        self.assertIsNone(store.read_json(state))


if __name__ == "__main__":
    unittest.main()
