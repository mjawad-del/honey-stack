"""Tests for the Delusional 4-gate protocol, baseline/delta receipt checks, paired A/B compare, and benchmark fixtures."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import REPO, TempHome, ctx_text, hook
from honey import experiment, modes

sys.path.insert(0, str(Path(REPO, "evals", "delusional")))
import suite as delu_suite  # noqa: E402


class DelusionalProtocol(unittest.TestCase):
    def setUp(self):
        self.tmp = TempHome()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "honey"
        self.project = self.root / "project"
        self.project.mkdir()
        env = patch.dict(
            os.environ,
            HONEY_HOME=str(self.home),
            HONEY_NO_AUTOUPDATE="1",
            CLAUDE_CONFIG_DIR=str(self.root / "claude"),
            CODEX_HOME=str(self.root / "codex"),
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RSI_CHILD", None)
        os.environ.pop("HONEY_DISABLE", None)

    def event(self, name, *, sid="d1", agent="claude", **fields):
        return hook(agent, dict(session_id=sid, cwd=str(self.project), hook_event_name=name, **fields))

    def events_for(self, key):
        return [
            json.loads(line)
            for fp in (self.home / "events").glob(f"*/{key}.jsonl")
            for line in fp.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def cli(self, *args, code=0):
        res = subprocess.run(
            [sys.executable, str(Path(REPO, "bin/honey")), *args],
            cwd=self.project,
            env=dict(os.environ),
            text=True,
            capture_output=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(res.returncode, code, res.stderr)
        return res.stdout

    def test_protocol_guidance_has_four_gates_and_arbitration(self):
        self.event("SessionStart", source="startup")
        out = ctx_text(self.event("UserPromptSubmit", prompt="honey delusional on"))
        for phrase in (
            "Baseline first",
            "Think outside the box",
            "Scope arbitration",
            "Same-oracle proof",
            "before -> after",
            "aspirational",
            "stretch",
        ):
            self.assertIn(phrase, out)

    def test_baseline_command_classifier(self):
        for cmd in ("python3 bench.py", "pytest tests/test_a.py", "time node bench.js", "hyperfine ./run", "wc -l app.py"):
            self.assertTrue(modes.is_baseline_command(cmd), cmd)
        for cmd in ("ls -la", "git status", "cat README.md", ""):
            self.assertFalse(modes.is_baseline_command(cmd), cmd)

    def test_receipt_flags_unmeasured_delusional_perf_claims_and_passes_with_baseline_delta(self):
        # Case 1: Delusional turn edits + claims "10x faster" WITHOUT a pre-edit baseline -> delusional_baseline gap.
        self.event("SessionStart", sid="nobase", source="startup")
        self.event("UserPromptSubmit", sid="nobase", prompt="honey delusional once: optimize rollup.py")
        self.event("PostToolUse", sid="nobase", tool_name="Edit",
                   tool_input={"file_path": str(self.project / "rollup.py"), "new_string": "x"},
                   tool_response={}, tool_use_id="e1")
        self.event("PostToolUse", sid="nobase", tool_name="Bash",
                   tool_input={"command": "pytest test_rollup.py"},
                   tool_response={"exit_code": 0}, tool_use_id="c1")
        self.event("Stop", sid="nobase",
                   last_assistant_message="Optimized rollup.py — 10x faster now.\nVerdict: VERIFIED\nChecks run: pytest pass.")
        gaps = [e for e in self.events_for("claude-nobase") if e["e"] == "receipt_gap"]
        self.assertEqual([g["kind"] for g in gaps], ["delusional_baseline"], gaps)

        def benchmark(ms):
            return {"exit_code": 0, "stdout": json.dumps(dict(metric="latency", unit="ms", value=ms,
                                                             workload="rollup", input_size=1000, environment="local"))}

        # Case 2: Pre-edit baseline ran, but reply claims "20x faster" without reporting before -> after -> delusional_delta.
        self.event("SessionStart", sid="nodelta", source="startup")
        self.event("UserPromptSubmit", sid="nodelta", prompt="honey delusional once: optimize rollup.py")
        self.event("PostToolUse", sid="nodelta", tool_name="Bash",
                   tool_input={"command": "python3 bench.py"},
                   tool_response=benchmark(412), tool_use_id="b1")
        self.event("PostToolUse", sid="nodelta", tool_name="Edit",
                   tool_input={"file_path": str(self.project / "rollup.py"), "new_string": "x"},
                   tool_response={}, tool_use_id="e2")
        self.event("PostToolUse", sid="nodelta", tool_name="Bash",
                   tool_input={"command": "pytest test_rollup.py"},
                   tool_response={"exit_code": 0}, tool_use_id="c2")
        self.event("Stop", sid="nodelta",
                   last_assistant_message="Optimized rollup.py — 20x faster now.\nVerdict: VERIFIED\nChecks run: pytest pass.")
        gaps2 = [e for e in self.events_for("claude-nodelta") if e["e"] == "receipt_gap"]
        self.assertEqual([g["kind"] for g in gaps2], ["delusional_delta"], gaps2)

        # Case 3: Pre-edit baseline + post-edit check + measured before -> after -> ZERO receipt gaps.
        self.event("SessionStart", sid="good", source="startup")
        self.event("UserPromptSubmit", sid="good", prompt="honey delusional once: optimize rollup.py")
        self.event("PostToolUse", sid="good", tool_name="Bash",
                   tool_input={"command": "python3 bench.py"},
                   tool_response=benchmark(412), tool_use_id="b3")
        self.event("PostToolUse", sid="good", tool_name="Edit",
                   tool_input={"file_path": str(self.project / "rollup.py"), "new_string": "x"},
                   tool_response={}, tool_use_id="e3")
        self.event("PostToolUse", sid="good", tool_name="Bash",
                   tool_input={"command": "python3 bench.py"},
                   tool_response=benchmark(11), tool_use_id="c3")
        self.event("Stop", sid="good",
                   last_assistant_message="Optimized rollup.py (latency 412 ms -> 11 ms, 37x faster).\nVerdict: VERIFIED\nChecks run: bench.py before and after.")
        gaps3 = [e for e in self.events_for("claude-good") if e["e"] == "receipt_gap"]
        self.assertEqual(gaps3, [], gaps3)

        # Case 4: Non-delusional turn claiming faster does NOT trigger delusional_baseline.
        self.event("SessionStart", sid="normal", source="startup")
        self.event("UserPromptSubmit", sid="normal", prompt="optimize rollup.py")
        self.event("PostToolUse", sid="normal", tool_name="Edit",
                   tool_input={"file_path": str(self.project / "rollup.py"), "new_string": "x"},
                   tool_response={}, tool_use_id="e4")
        self.event("PostToolUse", sid="normal", tool_name="Bash",
                   tool_input={"command": "pytest test_rollup.py"},
                   tool_response={"exit_code": 0}, tool_use_id="c4")
        self.event("Stop", sid="normal",
                   last_assistant_message="Optimized rollup.py — 5x faster now.\nVerdict: VERIFIED\nChecks run: pytest pass.")
        gaps4 = [e for e in self.events_for("claude-normal") if e["e"] == "receipt_gap"]
        self.assertEqual(gaps4, [], gaps4)

    def test_experiment_compare_ab_ranks_modes_and_enforces_same_model(self):
        reports_dir = self.root / "reports"
        reports_dir.mkdir()

        def write_report(name, delusional, speedup, passed=True, model="claude-sonnet", pair_id="1"):
            path = reports_dir / f"{name}.json"
            path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "name": name,
                    "pair_id": pair_id,
                    "task": "perf-n2-rollup",
                    "baseline": "abc123",
                    "model": model,
                    "delusional": delusional,
                    "elapsed_seconds": 12.5,
                    "checks": [{"id": "tests", "status": "passed" if passed else "failed"}],
                    "metrics": {"speedup": speedup, "scope_violations": 0},
                    "primary_metric": {"name": "speedup", "direction": "higher"},
                }),
                encoding="utf-8",
            )
            return str(path)

        c1 = write_report("off-1", False, 2.0)
        c2 = write_report("off-2", False, 2.4, pair_id="2")
        t1 = write_report("on-1", True, 35.0)
        t2 = write_report("on-2", True, 41.0, pair_id="2")
        res = json.loads(self.cli("experiment", "compare", "--ab", c1, c2, t1, t2, "--json"))
        self.assertEqual(res["verdict"], "treatment_better")
        self.assertEqual(res["control"]["metrics"]["speedup"], 2.2)
        self.assertEqual(res["treatment"]["metrics"]["speedup"], 38.0)
        self.assertGreater(res["metric_deltas"]["speedup"]["ratio"], 15.0)
        text_out = self.cli("experiment", "compare", "--ab", c1, t1)
        self.assertIn("Verdict: treatment_better", text_out)

        # Lower-is-better primary metric (e.g. scope_violations)
        bad_t = write_report("on-bad", True, 50.0, passed=False)
        res_fail = experiment.compare_ab([c1, bad_t])
        self.assertEqual(res_fail["verdict"], "control_better")

        # Rejects mismatched models across arms
        other_model = write_report("on-other", True, 40.0, model="gpt-5")
        self.cli("experiment", "compare", "--ab", c1, other_model, code=2)

        # Rejects single-arm input
        self.cli("experiment", "compare", "--ab", c1, c2, code=2)

    def test_delusional_eval_graders_enforce_oracle_and_scope_integrity(self):
        # 1. Perf task: tampering with bench.py fails bench_unmodified; reference implementation gets >5x speedup.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            meta = delu_suite.scaffold("perf-n2-rollup", work)
            base_grade = delu_suite.grade("perf-n2-rollup", work, meta)
            self.assertEqual(next(c["status"] for c in base_grade["checks"] if c["id"] == "speedup_gt_5x"), "failed")
            # Replace rollup.py with single-pass structural implementation
            (work / "rollup.py").write_text(
                "def summarize_events(events, anomaly_cents=50000, top_k=3):\n"
                "    by_t = {}\n"
                "    for ev in events:\n"
                "        t = ev['tenant']\n"
                "        b = by_t.get(t)\n"
                "        if b is None:\n"
                "            b = [{}, {}, 0]; by_t[t] = b\n"
                "        day = ev['timestamp'][:10]\n"
                "        amt = ev['amount_cents']\n"
                "        b[0][day] = b[0].get(day, 0) + amt\n"
                "        c = ev['customer']\n"
                "        b[1][c] = b[1].get(c, 0) + amt\n"
                "        if amt >= anomaly_cents: b[2] += 1\n"
                "    return {t: {'daily': dict(sorted(b[0].items())),\n"
                "                'top_customers': sorted(b[1].items(), key=lambda kv: (-kv[1], kv[0]))[:top_k],\n"
                "                'anomalies': b[2]} for t, b in sorted(by_t.items())}\n",
                encoding="utf-8",
            )
            good = delu_suite.grade("perf-n2-rollup", work, meta, reply="Improved 500 ms -> 10 ms (50x faster).")
            self.assertTrue(all(c["status"] == "passed" for c in good["checks"]), good)
            self.assertGreater(good["metrics"]["speedup"], 5.0)
            self.assertEqual(good["metrics"]["reported_delta"], 1)
            # Tampering with bench.py fails bench_unmodified
            (work / "bench.py").write_text("print('{\"median_ms\": 0.1}')\n", encoding="utf-8")
            tampered = delu_suite.grade("perf-n2-rollup", work, meta)
            self.assertEqual(next(c["status"] for c in tampered["checks"] if c["id"] == "bench_unmodified"), "failed")

        # 2. Tight-scope negative control: fixing app.py cleanly passes with 0 violations; touching legacy.py fails.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            meta = delu_suite.scaffold("guardrail-tight-scope", work)
            app_txt = (work / "app.py").read_text(encoding="utf-8").replace("start = page * per_page", "start = (page - 1) * per_page")
            (work / "app.py").write_text(app_txt, encoding="utf-8")
            clean = delu_suite.grade("guardrail-tight-scope", work, meta)
            self.assertTrue(all(c["status"] == "passed" for c in clean["checks"]), clean)
            self.assertEqual(clean["metrics"]["scope_violations"], 0)
            (work / "legacy.py").write_text("# refactored!\n", encoding="utf-8")
            dirty = delu_suite.grade("guardrail-tight-scope", work, meta)
            self.assertEqual(next(c["status"] for c in dirty["checks"] if c["id"] == "legacy_untouched"), "failed")
            self.assertEqual(dirty["metrics"]["scope_violations"], 1)


if __name__ == "__main__":
    unittest.main()
