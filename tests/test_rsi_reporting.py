"""The report counts unique sessions, measured exposure and explicit decisions."""
import os
import unittest
from unittest.mock import patch

from helpers import TempHome
from honey import paths
from honey.rsi import coach, review, store, text


class Reporting(unittest.TestCase):
    def setUp(self):
        tmp = TempHome()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, HONEY_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_split_session_mixed_modes_bound_old_and_future_events(self):
        prompt = dict(e="prompt", origin="user", q="Please fix the parser", ts=text.now())
        store.write_jsonl(paths.path("events", "01", "claude-one.jsonl"), [
            dict(prompt, ts="2020-01-01T00:00:00Z", t=1),
            dict(prompt, t=2, delusional=True, sig=["correction"]),
            dict(e="tool", t=2, ts=text.now(), metrics={"tool_calls": 3})])
        store.write_jsonl(paths.path("events", "02", "claude-one.jsonl"), [
            dict(e="tool_fail", t=2, ts=text.now()), dict(prompt, t=3, delusional=False),
            dict(e="receipt_gap", t=3, ts=text.now()), dict(prompt, ts="2099-01-01T00:00:00Z", t=4)])
        store.write_json(paths.path("state", "sessions", "claude-one.json"), {"delusional": True})
        data = coach.analyze(1)
        self.assertEqual(data["sessions"]["real"], 1)
        self.assertEqual(data["sessions"]["total"], 1)
        on, off = [data["delusional"][key] for key in ("delusional_on", "delusional_off")]
        for arm in (on, off):
            self.assertEqual((arm["turns"], arm["sessions"]), (1, 1))
        self.assertEqual((on["tool_calls"], on["tool_fails"], on["corrections"]), (3, 1, 1))
        self.assertEqual((off["tool_calls"], off["receipt_gaps"], off["corrections"]), (0, 1, 0))
        self.assertIn("inconclusive", data["delusional"]["verdict"])

    def test_holdouts_are_not_exposure_and_automatic_is_not_human(self):
        current = coach._weeks(1)[0]
        store.write_json(paths.path("profile.json"), {"weekly": {
            current + ":codex": {"sessions": 3, "user_turns": 25, "correction": 13, "holdout_turns": 10,
                                 "holdout_correction": 10, "exposed_turns": 10, "exposed_correction": 0},
            "2020-W03:claude": {"sessions": 30, "holdout_turns": 300, "holdout_correction": 300}}})
        for n in range(4):
            p = review.add(1, "instr_line", "item", "", "", [], str(n))
            if n == 0:
                p.update(status="applied", decision_source="automatic")
            elif n == 1:
                p.update(status="applied")
            else:
                review.decide(p["id"], "skip" if n == 2 else "apply")
                continue
            store.write_json(paths.path("proposals", p["id"] + ".json"), p)
        store.append_jsonl(paths.path("costs.jsonl"), {"ts": text.now(), "ok": True, "usd": None})
        report = coach.report().lower()
        self.assertIn("holdout 10/10", report)
        self.assertIn("exposed 0/10", report)
        self.assertIn("other 3/5", report)
        self.assertIn("inconclusive", report)
        self.assertIn("review acceptance 1/2", report)
        self.assertIn("automatic 1", report)
        self.assertIn("unknown source 1", report)
        self.assertEqual(coach.analyze()["rsi_health"]["llm_calls"]["unknown"], 1)

    def test_pre_window_start_supplies_mode_but_duplicate_turn_is_counted_once(self):
        old = dict(e="start", ts="2020-01-01T00:00:00Z", delusional=True)
        prompt = dict(e="prompt", origin="user", q="Fix the parser", ts=text.now(), t=9, task="alpha")
        store.write_jsonl(paths.path("events", "01", "codex-one.jsonl"), [old, prompt])
        store.write_jsonl(paths.path("events", "02", "codex-one.jsonl"),
                          [prompt, dict(prompt, task="beta", q="Try the billing flow", delusional=False),
                           dict(e="tool_fail", ts=text.now(), t=9, task="alpha")])
        arms = coach.analyze()["delusional"]
        self.assertEqual((arms["delusional_on"]["turns"], arms["delusional_on"]["tool_fails"]), (1, 1))
        self.assertEqual((arms["delusional_off"]["turns"], arms["delusional_off"]["tool_fails"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
