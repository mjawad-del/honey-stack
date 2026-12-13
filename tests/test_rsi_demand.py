"""Historical demand is rechecked before a public issue or a daily draft."""
import os
import unittest
from unittest.mock import patch

from helpers import TempHome
from honey import paths
from honey.rsi import autonomy, coach, improve, publish, review, store


class Demand(unittest.TestCase):
    def setUp(self):
        tmp = TempHome()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, HONEY_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        autonomy.configure(True)
        self.settings = dict(enabled=True, suggestions=True, repository="example/honey", base="main")
        self.quotes = ["Compare contract terms before drafting a bid.", "Compare contract terms and draft a bid."]

    def proposal(self, key, quotes):
        evidence = [dict(sid=f"codex-{key}-{i}", q=q, origin="user", quarantined=False)
                    for i, q in enumerate(quotes)]
        return review.add(2, "skill_new", "New workflow " + key, "Recurring", "", evidence, key)

    def saved(self, row):
        return store.read_json(paths.path("proposals", row["id"] + ".json"))

    def test_existing_operation_across_three_groups_cannot_be_drafted_or_published(self):
        for i, operation in enumerate(("open a PR", "create a pull request", "commit and push")):
            old = self.proposal(str(i), [f"{operation} against base-{n}" for n in range(5)])
        old["preparation"] = {"skipped": "no distinct skill: use ship"}
        publish.save(old)
        expected = [{"skill": "ship", "asks": 15, "sessions": 15}]
        self.assertEqual(coach.analyze()["covered_skills"], expected)
        self.assertEqual(len(review.pending()), 3)  # Preview cannot mutate the queue.
        with patch.object(publish, "repository", return_value="example/honey"), \
                patch.object(publish, "gh", return_value="[[]]") as gh, \
                patch.object(improve.patch, "propose_new", return_value={"skipped": "unexpected"}) as draft:
            self.assertEqual(publish.suggestions(self.settings)["published"], [])
            improve.run()
            self.assertEqual(improve.run(), {"skipped": "no actionable skill evidence"})
            draft.assert_not_called()
            gh.assert_not_called()
        self.assertNotIn("attempted_at", store.read_json(paths.path("state", "improvement-last.json")))
        self.assertEqual([row["status"] for row in review.all_proposals()], ["covered"] * 3)
        self.assertEqual(coach.analyze()["covered_skills"], expected)

    def test_recheck_only_on_changed_inputs_preserves_user_decisions(self):
        proposal = self.proposal("new", self.quotes)
        proposal["preparation"] = {"skipped": "no distinct skill: keep current workflow"}
        publish.save(proposal)
        with patch.object(improve.patch, "propose_new", return_value={"skipped": "no distinct skill: no change"}) as draft:
            improve.run()
            improve.run()
            draft.assert_not_called()
            current = self.saved(proposal)
            self.assertEqual(current["status"], "covered")
            current["evidence"][0]["q"] = "Compare legal terms and exclusions before drafting a bid"
            publish.save(current)
            improve.run()
            draft.assert_called_once()
            self.assertEqual(self.saved(proposal)["status"], "covered")
            review.decide(proposal["id"], "never")
            current = self.saved(proposal)
            current["evidence"][0]["q"] = self.quotes[0]
            publish.save(current)
            improve.run()
            self.assertEqual(self.saved(proposal)["status"], "never")

    def test_skill_change_releases_covered_demand_without_a_stale_attempt(self):
        source = paths.path("source")
        skill = os.path.join(source, "skills", "ship", "SKILL.md")
        store.write_text(skill, "---\nname: ship\ndescription: Open a PR\n---\n")
        proposal = self.proposal("old", ["Open a PR against main", "Open a PR for this change"])
        with patch.object(paths, "source_repo", return_value=source), \
                patch.object(improve.patch, "propose_new", return_value={"proposed": "p-child"}) as draft:
            improve.run()
            draft.assert_not_called()
            self.assertEqual(self.saved(proposal)["status"], "covered")
            os.remove(skill)
            improve.run()
            draft.assert_called_once()
            self.assertEqual(self.saved(proposal)["child"], "p-child")

    def test_unrelated_workflow_remains_eligible_and_receives_only_unserved_user_actions(self):
        self.proposal("old", ["open a PR", "commit and push"])
        row = self.proposal("new", self.quotes + ["Never open a PR", "open a PR"])
        with patch.object(improve.patch, "propose_new", return_value={"proposed": "p-child"}) as draft:
            improve.run()
        draft.assert_called_once()
        arg = draft.call_args.args[0]
        self.assertEqual(arg["id"], row["id"])
        self.assertEqual([ev["q"] for ev in arg["evidence"]], self.quotes)
        self.assertEqual(len(self.saved(row)["evidence"]), 4)  # Retain historical evidence locally.

    def test_newly_available_skill_during_issue_lookup_prevents_create(self):
        row = self.proposal("new", ["Validate CSV headers against a schema."] * 2)
        source = paths.path("source")
        store.write_text(os.path.join(source, "skills", "database", "SKILL.md"), "description: schema")
        store.write_json(paths.path("config.json"), {"rsi": {"publish": self.settings}})
        def request(*args):
            if args[0] == "api":
                store.write_text(os.path.join(source, "skills", "tables", "SKILL.md"),
                                 "description: Validate CSV headers against a schema.")
                return "[[]]"
            return "https://github.com/example/honey/issues/1"
        with patch.object(paths, "source_repo", return_value=source), \
                patch.object(publish, "repository", return_value=self.settings["repository"]), \
                patch.object(publish, "gh", side_effect=request) as gh, store.job_lock():
            result = publish.suggestions(self.settings)
        self.assertFalse(result["published"])
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(self.saved(row)["status"], "covered")

    def test_autonomy_revoked_during_reconciliation_prevents_paid_work(self):
        self.proposal("new", self.quotes)
        with patch.object(publish, "reconcile", side_effect=lambda **kwargs: autonomy.configure(False)), \
                patch.object(improve.patch, "propose_new") as draft, store.job_lock():
            improve.run()
        draft.assert_not_called()
        self.assertIsNone(store.read_json(paths.path("state", "improvement-last.json")))


if __name__ == "__main__":
    unittest.main()
