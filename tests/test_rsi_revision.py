"""Patch candidates represent observations of the current revision only."""
import hashlib
import os
from pathlib import Path
import unittest
from unittest.mock import patch as mock

from helpers import TempHome
from honey import paths
from honey.rsi import patch, review, store


class Revision(unittest.TestCase):
    def setUp(self):
        tmp = TempHome()
        self.addCleanup(tmp.cleanup)
        home = mock.dict(os.environ, HONEY_HOME=tmp.name)
        home.start()
        self.addCleanup(home.stop)
        self.fp = paths.path("scorecards.json")
        self.data = Path(paths.REPO, "skills", "debug", "SKILL.md").read_bytes()
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.evidence = dict(event="prompt", origin="user", quarantined=False, feedback_kind="behavior",
                             attribution="explicit", attributed_skill="debug", ts="2024-01-01T00:00:00Z",
                             q="The debug skill failed to reproduce the problem")

    def feedback(self, **fields):
        ev = dict(self.evidence, **fields)
        store.append_jsonl(paths.path("skill-feedback.jsonl"),
                           dict(skill="debug", outcome="failed", ts="2026-10-01T00:00:00Z", evidence=[ev]))

    def test_waiting_cannot_rearm_pre_patch_observations(self):
        store.write_json(self.fp, {"debug": {"patched_at": "2025-01-01T00:00:00Z", "inv_user": 4, "neg": 2}})
        self.feedback()
        review.add(1, "toolkit_fix", "debug skill: issue", "", "", [self.evidence], "test")
        store.write_jsonl(paths.path("events", "test", "codex-s.jsonl"), [
            dict(self.evidence, e="prompt", t=1), {"e": "skill_outcome", "name": "debug", "t": 1, "outcome": "neg"}])
        self.assertEqual(patch.evidence_for("debug"), [])
        self.assertEqual(patch.candidates(), [])
        self.assertEqual(len(store.read_jsonl(paths.path("skill-feedback.jsonl"))), 1)

    def test_conflicting_content_revision_cannot_drive_draft(self):
        store.write_json(self.fp, {"debug": {"skill_sha": "a" * 64, "inv_user": 4, "neg": 2}})
        self.feedback(skill_sha="a" * 64)
        self.assertEqual(patch.candidates(), [])
        self.assertEqual(patch.evidence_for("debug"), [])

    def test_unknown_first_use_initializes_the_card_without_rearming_old_failures(self):
        from honey.rsi import revisions
        store.write_json(self.fp, {"newskill": {"patched_at": "2025-01-01T00:00:00Z", "neg": 8}})
        for _ in range(2):
            revisions.bump("newskill", "inv_model", "codex", event_id="event1")
        card = store.read_json(self.fp)["newskill"]
        self.assertEqual(card["agents"], {"codex": 1})
        self.assertEqual((card["inv_model"], card["neg"]), (1, 0))
        self.assertEqual(patch.candidates(), [])

    def test_monthly_fragments_share_only_same_task_and_turn_outcomes(self):
        prompt = dict(self.evidence, e="prompt", task="old", t=8, skill_sha=self.sha)
        bad = dict(e="skill_outcome", task="old", t=8, name="debug", outcome="neg", skill_sha=self.sha)
        store.write_jsonl(paths.path("events", "01", "codex-a.jsonl"), [bad])
        store.write_jsonl(paths.path("events", "02", "codex-a.jsonl"), [prompt])
        self.assertEqual(patch.evidence_for("debug"), [prompt["q"]])
        store.write_jsonl(paths.path("events", "01", "codex-a.jsonl"), [bad, dict(prompt, task="new")])
        store.write_jsonl(paths.path("events", "02", "codex-a.jsonl"), [])
        self.assertEqual(patch.evidence_for("debug"), [])

    def test_feedback_envelope_cannot_hide_an_older_skill_hash(self):
        store.append_jsonl(paths.path("skill-feedback.jsonl"), dict(
            skill="debug", outcome="failed", skill_sha="b" * 64, evidence=[self.evidence]))
        self.assertEqual(patch.evidence_for("debug"), [])

    def test_new_observations_survive_replay_after_sync(self):
        from honey.rsi import revisions
        store.write_json(self.fp, {"debug": {"patched_at": "2025-01-01T00:00:00Z", "inv_user": 4, "neg": 2}})
        for _ in range(2):
            for i in range(4):
                revisions.bump("debug", "inv_user", "claude", version=self.sha, ts="2026-01-01T00:00:00Z", event_id=str(i))
            for i in range(2):
                for field in ("neg", "failed"):
                    revisions.bump("debug", field, "claude", version=self.sha, ts="2026-01-01T00:00:00Z", event_id=str(i))
        card = store.read_json(self.fp)["debug"]
        self.assertEqual(card["agents"], {"claude": 4})
        self.assertEqual(card["inv_user"], 4)
        self.assertEqual(card["neg"] + card.get("failed", 0), 2)
        self.assertEqual(card["skill_sha"], self.sha)
        self.assertEqual(patch.candidates(), [("debug", "patch-candidate")])
        self.feedback(ts="2026-01-01T00:00:00Z", skill_sha=self.sha)
        self.assertEqual(patch.evidence_for("debug"), [self.evidence["q"]])


if __name__ == "__main__":
    unittest.main()
