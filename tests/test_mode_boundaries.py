"""Delusional command and receipt boundaries, without invoking any hooks."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers  # repository path and isolated test home
from honey import modes, receipt


class ModeBoundaries(unittest.TestCase):
    def test_require_affirmative_direction(self):
        for prompt in (
            "Please do not enable delusional mode.", "Don’t use delusional mode for this.",
            "Never turn on delusional mode", "Turn off delusional mode.",
            "Please quote the word “delusional” in the guide.",
            "'enable delusional mode'", "‘use delusional mode’", '"go delusional"',
            "> Enable delusional mode", "~~~\nenable delusional mode\n~~~",
            "Document delusional mode.", "We discussed enabling delusional mode.",
            "What is delusional mode?", "Should we enable delusional mode?",
            "Is delusional on?", "delusional on?", "delusional once: optimize the build",
            "Use delusional mode once for this task", "Use delusional mode docs as a reference",
            "Do not disable delusional mode.", "Make it pre_delusional.",
            "Only use delusional mode for this task", "Use delusional mode only for this task",
            "Use delusional mode for this task only", "Use delusional mode for this response",
            "$honey delusional mode status", "$honey delusional mode auto",
            "$explain delusional mode", "$review delusional mode docs",
            "Enable delusional mode. Actually, don't.", "Use delusional mode as an example.",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(modes.requests_delusional(prompt))
        for prompt in (
            "Please enable delusional mode for this review.", "Turn on delusional mode",
            "Make this DELUSIONAL and improve export speed.", "Use delusional mode.",
            "$perf delusional export speed", "go delusional on the parser",
            "Could you please switch to delusional mode?", "honey delusional on",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(modes.requests_delusional(prompt))

    def test_auto_requires_ambitious_work(self):
        for prompt in (
            "Fix only the typo in the performance guide.", "Fix the performance guide typo.",
            "Check the performance of the export.", "Update the architecture diagram.",
            "Explain how to optimize performance.", "What about a 10x speedup?",
            "Do not redesign the architecture.", "Commit the performance overhaul.",
            "Optimize the export strictly in scope of the ticket.",
            "Redesign the cache without delusional mode.",
            "Please quote ‘Redesign the entire architecture’ in the guide.",
            "Rename the performance counter.", "Just fix the performance regression.",
            "Create a PR for the performance improvements.",
            "Improve the performance documentation.", "Redesign the cache architecture?",
            "Please optimize only the wording in the guide.", "Optimize the export. I'm just asking.",
            "Fix the bug in the architecture section.", "Please do not optimize this function.",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(modes.requests_auto_delusional(prompt))
        for prompt in (
            "Redesign the caching architecture for 10x better performance.",
            "Optimize the export pipeline to remove the bottleneck.",
            "Make this much faster for large files.", "Design a new architecture for imports.",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(modes.requests_auto_delusional(prompt))
                self.assertFalse(modes.requests_auto_delusional(prompt, tight_scope=True))

    def test_explicit_controls_and_veto(self):
        for prompt, action in (("Turn off delusional mode.", "off"), ("Please disable delusional mode", "off"),
                               ("$honey delusional mode on!", "on"), ("/honey:honey delusional auto", "auto"),
                               ("delusional status?", "status")):
            self.assertEqual(modes.delusional_command(prompt), action)
        for prompt in ("Don't turn off delusional mode", "delusional on?", "‘delusional off’", "Enable delusional mode once"):
            self.assertIsNone(modes.delusional_command(prompt))

        state = dict(delusional=True)
        modes.begin_delusional_turn(state, "Don't use Delusional mode for this review")
        self.assertTrue(state['delusional'])
        self.assertFalse(state['delusional_turn'])
        self.assertEqual(state["delusional_delivery"], "veto")
        self.assertNotIn('Delusional', modes.indicator(state))
        self.assertNotIn('Baseline first', modes.render("codex", state))
        modes.end_delusional_turn(state)
        modes.begin_delusional_turn(state, "Continue with the overhaul.")
        self.assertTrue(state['delusional_turn'])
        modes.end_delusional_turn(state)
        modes.begin_delusional_turn(state, "Fix only this typo in the performance guide.")
        self.assertFalse(state['delusional_turn'])
        self.assertTrue(state['delusional'])
        self.assertIn("hold back 10x", modes.delusional_turn_context(state))
        self.assertEqual(state["delusional_delivery"], "tight")
        state["delusional_guided"] = True
        modes.begin_delusional_turn(state, "Do not turn off delusional mode")
        self.assertEqual(state["delusional_delivery"], "reminder")
        modes.begin_delusional_turn(state, "Do not turn delusional mode on")
        self.assertEqual(state["delusional_delivery"], "veto")
        state = {}
        modes.begin_delusional_turn(state, "delusional once: Fix only a typo")
        self.assertEqual(state["delusional_delivery"], "tight")
        self.assertTrue(state["delusional_once"])
        self.assertFalse(state["delusional_turn"])

    def test_once_and_auto_expire_without_changing_preferences(self):
        state = dict(delusional_auto=True)
        prompt = modes.begin_delusional_turn(state, "honey delusional once: speed up exports")
        self.assertEqual(prompt, "speed up exports")
        self.assertTrue(state['delusional_turn'])
        self.assertIn('this turn', modes.indicator(state))
        modes.end_delusional_turn(state)
        self.assertFalse(state['delusional_turn'])
        self.assertNotIn('Delusional', modes.indicator(state))
        modes.begin_delusional_turn(state, 'Redesign the caching architecture for speed.')
        self.assertTrue(state['delusional_turn'])
        self.assertEqual(state["delusional_delivery"], "full")
        self.assertIn('(auto)', modes.indicator(state))
        self.assertIn('redesign', modes.delusional_turn_context(state).split("Baseline first")[0].lower())
        # Missing stop must not leak either one-shot into the next turn.
        for prompt in ("Fix the typo in the performance guide.", "Do not enable delusional mode. Redesign caching.",
                       "Explain delusional mode", "Document “delusional mode” in the README."):
            modes.begin_delusional_turn(state, prompt)
            self.assertFalse(state['delusional_turn'])
            self.assertTrue(state['delusional_auto'])
            self.assertFalse(state.get('delusional'))
        modes.begin_delusional_turn(state, 'Use delusional mode once for this task')
        self.assertTrue(state['delusional_turn'])
        self.assertTrue(state['delusional_auto'])
        modes.begin_delusional_turn(state, 'Please enable delusional mode for this review.')
        self.assertTrue(state['delusional'])
        self.assertFalse(state['delusional_auto'])


class MeasurementBoundaries(unittest.TestCase):
    def setUp(self):
        self.state = dict(delusional_turn=True, turn=2, task=dict(id='export', mode='execute', checks=['tests'], mutation=0))
        self.command = "python3 bench.py"
        self.report = dict(metric='latency', value=100, unit='ms', workload='export',
                           input_size=1000, environment='python3-arm64')
        self.claim = "Export latency 100 ms -> 10 ms (10x faster)."

    def gap(self, claim=None):
        state = dict(self.state, edited=True)
        gap = receipt.check(dict(last_assistant_message=(claim or self.claim) + "\nVerdict: VERIFIED"), state)
        return gap[0] if gap else None

    def measure(self, value, command=None, success=True, **fields):
        command = command or self.command
        sample = receipt.measurement(command, json.dumps(dict(self.report, value=value, **fields)))
        receipt.record_measurement(self.state, command, sample, success=success)

    def edit(self):
        self.state['edited'] = True
        self.state['task']['mutation'] += 1

    def test_executable_names_and_old_flags_are_not_proof(self):
        for cmd in ("python3 --version", "node --version", "go version", "python3 -V", "npm -v",
                    "python3 bench.py --help", "pytest --version", "python3 bench.py || true",
                    "python3 bench.py; echo ok", "python3 -c 'print(123)'"):
            with self.subTest(cmd=cmd):
                self.assertFalse(modes.is_baseline_command(cmd))
        self.state.update(delusional_baseline=True, delusional_baseline_task='export')
        self.assertEqual(self.gap(), "delusional_baseline")

    def test_only_comparable_successful_reruns_count(self):
        self.measure(100)
        self.edit()
        self.assertEqual(self.gap(), "delusional_delta")
        for difference in (dict(command="python3 bench.py --other"), dict(metric='duration'), dict(unit='s'),
                           dict(workload='import'), dict(input_size=10), dict(environment='other'),
                           dict(success=False), dict(success=None)):
            with self.subTest(difference=difference):
                self.measure(10, **difference)
                self.assertEqual(self.gap(), "delusional_delta")
        self.measure(10)
        self.assertIsNone(self.gap())
        self.assertNotIn("python3-arm64", json.dumps(self.state))
        self.measure(10, success=False)
        self.assertEqual(self.gap(), "delusional_delta")
        self.measure(10)
        self.assertIsNone(self.gap())
        self.edit()
        self.assertEqual(self.gap(), "delusional_delta")

    def test_receipt_must_match_observed_values_units_metric_and_factor(self):
        self.measure(100)
        self.edit()
        self.measure(10)
        for claim in ("Baseline 100. Now 10x faster.", "10x faster.", "Latency 100 -> 10, 10x faster.",
                      "Latency 100 s -> 10 s, 10x faster.", "Runtime 100 ms -> 10 ms, 10x faster.",
                      "Latency 100 ms -> 1 ms, 100x faster.", "Latency 100 ms -> 10 ms, 80x faster.",
                      "Latency 100 ms -> 10 ms, 80% reduction.", "Latency 100 ms -> 1 ms.",
                      "Latency 100 ms -> 10 ms (200x).", "Faster by 125%.",
                      "Tenfold speed improvement.", "Latency 100 ms -> 10 ms, faster by 40x.", "Speedup 100× faster."):
            with self.subTest(claim=claim):
                self.assertEqual(self.gap(claim), "delusional_delta")
        self.assertIsNone(self.gap("Reduced latency from 100 ms to 10 ms (90% reduction)."))

    def test_throughput_and_output_validation(self):
        self.report.update(metric="throughput", unit="ops/s", environment={"host": "cpu", "os": "linux"},
                           input_size={"rows": 1200, "cols": 10})
        self.measure(10)
        self.edit()
        self.measure(100)
        self.assertIsNone(self.gap("Throughput 10 ops/s → 100 ops/s, 10x faster."))
        self.assertEqual(self.gap("Throughput 10 ops/s → 100 ops/s, 10x reduction."), "delusional_delta")
        self.measure(1)
        self.assertEqual(self.gap("Throughput 10 ops/s → 1 ops/s, 10x faster."), "delusional_delta")
        sample = json.dumps(self.report)
        for output in (None, "", {}, "not JSON", "[]", "1", " " * 8192 + sample,
                       dict(stdout=sample, interrupted=True), dict(stdout=sample, backgroundTaskId='pending')):
            self.assertIsNone(receipt.measurement(self.command, output))
        expected = receipt.measurement(self.command, sample)
        self.assertIsNotNone(expected)
        for key in ("stdout", "output"):
            self.assertEqual(receipt.measurement(self.command, {key: sample}), expected)

    def test_bad_baselines_and_expiry(self):
        for fields in (dict(success=False), dict(success=None), dict(unit=None), dict(input_size=None),
                       dict(input_size=-1), dict(workload=''), dict(metric=''), dict(environment={}),
                       dict(metric='version'), dict(unit='bananas')):
            with self.subTest(fields=fields):
                self.measure(100, **fields)
                self.assertEqual(self.gap(), "delusional_baseline")
        for value in (False, None, -1, float('nan'), float('inf')):
            self.measure(value)
            self.assertEqual(self.gap(), "delusional_baseline")
        self.measure(100)
        self.measure(100, success=False)
        self.assertEqual(self.gap(), "delusional_baseline")
        self.measure(100)
        self.state["task"]["scope_revision"] = 2
        self.assertEqual(self.gap(), "delusional_baseline")
        self.measure(100)
        self.state['task']['id'] = "new"
        self.assertEqual(self.gap(), "delusional_baseline")
        self.measure(100)
        self.state['turn'] += 1
        self.assertEqual(self.gap(), "delusional_baseline")
        self.measure(100)
        modes.end_delusional_turn(self.state)
        modes.begin_delusional_turn(self.state, 'delusional once: speed up exports')
        self.assertEqual(self.gap(), "delusional_baseline")


if __name__ == "__main__":
    unittest.main()
