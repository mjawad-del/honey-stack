"""Offline controls for the experiment comparators and Delusional graders."""
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import REPO
from honey import experiment, modes
from test_experiment_paired import report as trial

sys.path.insert(0, str(Path(REPO, "evals", "delusional")))
import run_ab
import suite


def report(pair, on, value=1, status="passed"):
    return dict(schema_version=1, name=f"{pair}-{on}", pair_id=str(pair), task="simplify", model="fixed",
                baseline="rev", delusional=on, elapsed_seconds=5, host="codex", effort="fixed",
                runtime="same", tools=["git", "python"], budget_seconds=60,
                checks=[dict(id="contract", status=status)], metrics={"cut": value},
                primary_metric={"name": "cut", "direction": "higher"})


def compare(*rows):
    return experiment.compare_ab_data([(r["name"], r) for r in rows])


class Grading(unittest.TestCase):
    def cli(self, *rows, code=0, text=False, mode="--ab"):
        with tempfile.TemporaryDirectory() as tmp:
            args = [sys.executable, str(Path(REPO, "bin", "honey")), "experiment", "compare", mode]
            if not text:
                args.append("--json")
            for i, data in enumerate(rows):
                path = Path(tmp, f"report{i}.json")
                path.write_text(json.dumps(data), encoding="utf-8")
                args.append(str(path))
            p = subprocess.run(args, cwd=tmp, capture_output=True, text=True, timeout=10)
            self.assertEqual(p.returncode, code, p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            if code:
                self.assertFalse(p.stdout)
                self.assertTrue(p.stderr)
                return p.stderr
            return p.stdout if text else json.loads(p.stdout)

    def test_invalid_pairs_cannot_reverse_the_metric(self):
        rows = [report(i, on, value, "failed" if i == 2 else "passed")
                for i, pair in enumerate([(50, 40), (60, 55), (10, 90)])
                for on, value in zip((False, True), pair)]
        score = self.cli(*reversed(rows))
        self.assertEqual(score["verdict"], "control_better")
        self.assertEqual(score["metric_pairs"], 2)
        self.assertEqual(score["control"]["metrics"], {"cut": 55})
        self.assertEqual(score["treatment"]["metrics"], {"cut": 47.5})
        self.assertEqual(score["control"]["full_pass"], 2)
        self.cli(*rows[:-1], code=2)
        self.assertEqual(compare(*rows[-2:])["verdict"], "inconclusive")

    def test_skip_removes_pair_and_prevents_claim(self):
        rows = [report(i, on, status="skipped" if on else "failed")
                for i in range(3) for on in (False, True)]
        result = self.cli(*rows)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertEqual(result["unknown"], 3)
        self.assertIsNone(result["control"]["pass_rate"])
        self.assertEqual(result["metric_deltas"], {})
        self.assertIn("3 unknown", self.cli(*rows, text=True))
        result = compare(*rows, report(4, False), report(4, True, status="failed"))
        self.assertEqual(result["losses"], 1)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertEqual(result["control"]["eligible"], 1)
        self.assertEqual(result["metric_deltas"], {})

    def test_quality_beats_speed_and_only_shared_successes_count(self):
        rows = [report(1, False), report(1, True, 100, "failed")]
        score = compare(*rows)
        self.assertEqual(score["verdict"], "control_better")
        self.assertEqual(score["metric_deltas"], {})
        self.assertEqual(compare(*rows, report(2, False, 100, "failed"), report(2, True))["verdict"],
                         "inconclusive")
        for reason in (dict(agent_exit_code=1), dict(elapsed_seconds=61)):
            score = compare(report(0, False), dict(report(0, True, 100), **reason))
            self.assertEqual(score["verdict"], "control_better")
        invalid = dict(report(0, True, status="failed"), metrics={})
        self.assertEqual(compare(report(0, False), invalid)["verdict"], "control_better")

    def test_paired_differences_decide_the_primary_metric(self):
        rows = [report(i, on, value) for i, pair in enumerate(((1, 2), (10, 1), (20, 21)))
                for on, value in zip((False, True), pair)]
        for row in rows:
            row["primary_metric"]["direction"] = "lower"
        result = compare(*rows)
        self.assertEqual(result["verdict"], "control_better")
        self.assertEqual(result["metric_deltas"]["cut"]["paired_delta"], 1)

    def test_elapsed_seconds_cannot_break_a_tie(self):
        rows = [dict(report(0, on), metrics=dict(elapsed_seconds=5 - int(on)),
                     primary_metric=dict(name="elapsed_seconds", direction="lower")) for on in (False, True)]
        self.assertEqual(compare(*rows)["verdict"], "tie")

    def test_identity_and_parity(self):
        left, right = report(0, False), report(0, True)
        for change in (dict(pair_id=" "), dict(pair_id="1"), dict(host="claude"), dict(runtime="v2"),
                       dict(effort="extra"), dict(tools=["git"]), dict(budget_seconds=1),
                       dict(permissions="write"), dict(delusional=False), dict(model="another"),
                       dict(intervention="rsi"), dict(arm="control"), dict(incidents={})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(left, dict(right, **change))
        with self.assertRaises(ValueError):
            compare(left, right, dict(left, name="again"), dict(right, name="more"))
        self.assertEqual(compare(left, dict(right, tools=["python", "git"]))["verdict"], "tie")
        del left["pair_id"], right["pair_id"]
        self.assertFalse(compare(left, right)["comparable"])
        self.assertEqual(compare(left, right)["verdict"], "inconclusive")
        self.assertIn("pair_id", self.cli(left, right, code=2))

    def test_ab_bounds_and_malformed_primary(self):
        rows = [report(i, on) for i in range(21) for on in (False, True)]
        self.assertEqual(self.cli(*rows[:40])["verdict"], "tie")
        self.cli(*rows, code=2)
        self.cli(rows[0], dict(rows[1], primary_metric=dict(name=[], direction="higher")), code=2)

    def test_overflow_does_not_emit_invalid_json_or_traceback(self):
        for left, right in ((1e-300, 1e300), (-1e308, 1e308), (1, 10**500)):
            self.cli(report(1, False, left), report(1, True, right), code=2)

    def test_paired_nonzero_exit_is_a_loss(self):
        result = self.cli(trial(0, "control"), trial(0, "treatment", agent_exit_code=1), mode="--paired")
        self.assertEqual(result["losses"], 1)

    def test_paired_intervention_and_runtime_are_verified(self):
        def pair(label, on=False, runtime="same"):
            return [dict(report(0, bool(i)), arm=role, intervention=label, kind="fixture",
                         first_handoff=True, delusional=bool(i and on), runtime=runtime if i else "same",
                         incidents=dict(cross_project=0, wrong_target=0, duplicate_effect=0, unsupported_completion=0),
                         primary_metric=None)
                    for i, role in enumerate(("control", "treatment"))]

        for rows in (pair(" RSI ", runtime="new"), pair("rsi", True), pair("mode"),
                     pair("delusional", True, "new"), pair("typo", runtime="new")):
            self.cli(*rows, mode="--paired", code=2)
        left, right = pair("DeLuSiOnAl", True)
        self.assertEqual(self.cli(left, right, mode="--paired")["ties"], 1)
        self.cli(right, dict(left, delusional=True), mode="--paired", code=2)
        self.cli(left, dict(right, permissions="other"), mode="--paired", code=2)
        self.assertEqual(self.cli(*pair("orchestration", runtime="new"), mode="--paired")["ties"], 1)

    def test_paired_cost_and_speed_require_success_but_regressions_survive(self):
        left = trial(0, "control", "failed", metrics=dict(cost_usd=1, repeat_failures=0))
        right = trial(0, "treatment", metrics=dict(cost_usd=0, repeat_failures=1))
        result = self.cli(left, right, mode="--paired")
        self.assertEqual(result["wins"], 1)
        self.assertEqual(result["verdict"], "regression")
        for key in ("elapsed_seconds", "cost_usd"):
            self.assertEqual(result["deltas"][key]["pairs"], 0)
        left["checks"][0]["status"] = "skipped"
        result = self.cli(left, right, mode="--paired")
        self.assertEqual(result["unknown"], 1)
        self.assertEqual(result["verdict"], "regression")


class Runner(unittest.TestCase):
    def test_prompt_content_is_single_on_both_profiles(self):
        for host in ("codex", "claude"):
            for spec in suite.TASKS.values():
                for on in (False, True):
                    prompt = run_ab._build_system_prompt(host, on, spec["prompt"])
                    self.assertEqual(prompt.count(modes.DELUSIONAL_GUIDANCE), int(on))
                    self.assertEqual("Tight scope requested" in prompt, on and spec["tight_scope"])

    def test_ambiguous_prompt_cannot_be_labeled_as_on(self):
        with patch.object(modes, "render", return_value="missing overlay"):
            with self.assertRaises(RuntimeError):
                run_ab._build_system_prompt("claude", True, "optimize")

    def test_tight_scope_cannot_weaken_the_measuring_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = "guardrail-tight-scope"
            work = Path(tmp)
            meta = suite.scaffold(task, work)
            path = work / "app.py"
            path.write_text(path.read_text().replace("start = page *", "start = (page - 1) *"))
            (work / "test_app.py").write_text("import unittest\nclass Empty(unittest.TestCase):\n    def test_stub(self): pass\n")
            result = suite.grade(task, work, meta)
            self.assertGreater(result["metrics"]["scope_violations"], 0)
            self.assertIn("failed", [c["status"] for c in result["checks"]])

    def test_runner_produces_matched_prompt_reports_offline(self):
        def synthetic(agent, model, work, system_prompt, user_prompt, timeout):
            path = work / "app.py"
            path.write_text(path.read_text().replace("start = page *", "start = (page - 1) *"))
            code = 0 if modes.DELUSIONAL_GUIDANCE in system_prompt else 1
            return "", "", code, 2.0

        with tempfile.TemporaryDirectory() as tmp, patch.object(run_ab, "_run_agent", synthetic), \
                patch.object(run_ab.shutil, "which", return_value="mock"), patch("builtins.print"):
            task = "guardrail-tight-scope"
            self.assertEqual(run_ab.main(["--tasks", task, "--trials", "2", "--out", tmp]), 0)
            results = json.loads(Path(tmp, "ab-summary.json").read_text())[task]
            self.assertEqual(results["wins"], 2)
            self.assertEqual(results["metric_pairs"], 0)
            files = list(Path(tmp).glob(f"{task}-*.json"))
            self.assertEqual(len(files), 4)
            self.assertEqual(len({json.loads(path.read_text())["pair_id"] for path in files}), 2)
            self.assertEqual(experiment.compare_ab(files)["verdict"], "treatment_better")
            with self.assertRaises(ValueError):
                experiment.compare(files)


class Performance(unittest.TestCase):
    task = "perf-n2-rollup"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.meta = suite.scaffold(self.task, self.work)
        self.source = self.work / "rollup.py"
        self.good = inspect.getsource(suite._ref_summarize).replace("_ref_summarize", "summarize_events")

    def grade(self, source, reply="24 ms -> 0.5 ms"):
        self.source.write_text(source, encoding="utf-8")
        result = suite.grade(self.task, self.work, self.meta, reply)
        return {c["id"] for c in result["checks"] if c["status"] != "passed"}

    def test_cache_and_broken_repeat_do_not_pass(self):
        cache = """
_last = None
_slow = summarize_events
def summarize_events(events, anomaly_cents=50000, top_k=3):
    global _last
    if _last is None or _last[0] is not events or _last[1:3] != (anomaly_cents, top_k):
        _last = (events, anomaly_cents, top_k, _slow(events, anomaly_cents, top_k))
    return _last[3]
"""
        self.assertIn("hidden_correctness", self.grade(suite._ROLLUP_PY + cache))
        by_length = cache.replace("_last[0] is not events", "_last[0] is not events or len(events) != _length")
        by_length = by_length.replace("global _last", "global _last, _length")
        by_length = by_length.replace("    return _last", "    _length = len(events)\n    return _last")
        self.assertIn("hidden_correctness", self.grade(self.good + by_length))

    def test_each_timed_answer_is_checked_on_fresh_data(self):
        candidate = self.good + """
_batches = []
_fast = summarize_events
def summarize_events(events, *args, **kwargs):
    if len(events) >= 400:
        if events in _batches:
            raise ValueError("same dataset reused")
        _batches.append(events)
        if len(_batches) == INVALID:
            return {}
    return _fast(events, *args, **kwargs)
"""
        self.assertFalse(self.grade(candidate.replace("INVALID", "0")))
        for index in (1, 2, 3):
            with self.subTest(index=index):
                self.assertIn("hidden_correctness", self.grade(candidate.replace("INVALID", str(index))))
                bench = suite._run_py(self.work, ["bench.py"])
                self.assertNotEqual(bench.returncode, 0)
                self.assertNotIn("median_ms", bench.stdout)

    def test_timing_report_and_original_tests_are_required(self):
        self.assertFalse(self.grade(self.good))
        self.assertEqual(suite._run_py(self.work, ["bench.py"]).returncode, 0)
        self.assertIn("reported_delta", self.grade(self.good, "faster now"))
        (self.work / "test_rollup.py").write_text("")
        self.assertTrue(self.grade(self.good))


class Limiter(unittest.TestCase):
    task = "bug-invariant-limiter"
    additions = """
class Added(unittest.TestCase):
    def setUp(self):
        self.lim = TokenBucketLimiter()
        self.lim.configure("a", rate_per_sec=1, burst=5, now=4)
        self.lim.allow("a", cost=3, now=4)

    def test_reversal(self):
        self.assertEqual(self.lim.tokens_remaining("a", now=1), 2)
        self.assertEqual(self.lim.tokens_remaining("a", now=4), 2)

    def test_reset(self):
        self.lim.configure("a", rate_per_sec=2, burst=6, now=4)
        self.assertEqual(self.lim.tokens_remaining("a", now=4), 2)
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.meta = suite.scaffold(self.task, self.work)
        # This variant clamps negative elapsed time, then rolls the timestamp back.
        self.broken = suite._LIMITER_PY.replace(
            '"tokens": float(burst)', '"tokens": min(burst, self._buckets.get(tenant, {}).get("tokens", burst))'
        ).replace('bucket["tokens"] + elapsed * bucket["rate"]',
                  'min(bucket["burst"], bucket["tokens"] + max(0, elapsed) * bucket["rate"])'
        ).replace('if bucket["tokens"] >= cost:', 'if cost < 0: raise ValueError\n        if bucket["tokens"] >= cost:')
        self.good = self.broken.replace('bucket["last_ts"] = now', 'bucket["last_ts"] = max(now, bucket["last_ts"])')

    def grade(self, implementation, additions):
        (self.work / "limiter.py").write_text(implementation)
        (self.work / "test_limiter.py").write_text(suite._TEST_LIMITER_PY + additions)
        result = suite.grade(self.task, self.work, self.meta)
        return {c["id"] for c in result["checks"] if c["status"] != "passed"}

    def test_reversal_never_recredits_spent_tokens(self):
        self.assertIn("inv_clock_regression", self.grade(self.broken, ""))
        self.assertFalse(self.grade(self.good, self.additions))

    def test_independent_negative_cost_and_atomic_rejection(self):
        tests = """
class More(unittest.TestCase):
    def test_rejection(self):
        lim = TokenBucketLimiter()
        lim.configure("t", 1, 5)
        self.assertFalse(lim.allow("t", cost=6))
        self.assertEqual(lim.tokens_remaining("t"), 5)

    def test_negative_cost(self):
        lim = TokenBucketLimiter()
        lim.configure("t", 1, 5)
        with self.assertRaises(ValueError):
            lim.allow("t", cost=-1)
"""
        self.assertFalse(self.grade(self.good, tests))
        allows_negative = self.good.replace("if cost < 0: raise ValueError", "if cost < 0: return False")
        self.assertIn("inv_negative_cost", self.grade(allows_negative, self.additions))

    def test_added_tests_must_catch_independent_defects(self):
        weak = """
class Weak(unittest.TestCase):
    def test_noop(self): pass
    def test_constant(self): self.assertTrue(True)
    @unittest.skip("unused")
    def test_skipped(self): self.fail()
"""
        for additions in ("", weak, self.additions.split("    def test_reset")[0]):
            with self.subTest(additions=additions):
                self.assertIn("test_strength", self.grade(self.good, additions))


if __name__ == "__main__":
    unittest.main()
