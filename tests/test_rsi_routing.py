"""Action intent, topic overlap and missing skill observations are distinct."""
import os
import unittest
from unittest.mock import patch

from helpers import TempHome
from honey import paths
from honey.rsi import coach, store, text


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = TempHome()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, HONEY_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def repeat(self, prompt, *other):
        for i in range(3):
            rows = [dict(e="prompt", origin="user", q=prompt, ts=text.now(), t=1)]
            rows.extend(dict(row, ts=text.now(), t=1) for row in other)
            store.write_jsonl(paths.path("events", "test", f"codex-{i}.jsonl"), rows)

    def test_questions_prohibitions_and_examples_never_train_delivery(self):
        for quote in ("Please do not open a PR against staging", "Is there an open PR against staging?",
                      "is there an open PR against staging", "Tell me how to open a PR against staging",
                      "Can you tell me if there is an open PR against staging?",
                      "Don't open a PR against staging.", "Why did you open a PR against staging?",
                      "I asked you not to open a pull request", "Can I open a PR against staging?",
                      "Read this example: 'open a PR against staging'", "Never create a PR against staging"):
            with self.subTest(quote=quote):
                self.repeat(quote)
                self.assertEqual(coach.missed_skill_clusters(), [])
                self.assertEqual(coach.request_clusters(), [])
                self.assertIsNone(coach.route_skill(quote))

    def test_action_routes_to_available_skill_only(self):
        for quote in ("Please open a PR against staging", "Could you create a pull request against staging?",
                      "open a PR", "Fix CSV export and open a PR against staging"):
            with self.subTest(quote=quote):
                self.repeat(quote)
                self.assertEqual(coach.route_skill(quote), "ship")
                self.assertEqual(coach.route_skill(quote, {}), None)
                self.assertEqual([(m["skill"], m["n"]) for m in coach.missed_skill_clusters()], [("ship", 3)])
        self.assertEqual(coach.route_skill("Review the pull request"), "review")
        self.assertEqual(coach.route_skill("Debug the CSV parser"), "debug")
        self.assertNotEqual(coach.route_skill("Write a commit message explaining this PR"), "ship")

    def test_an_unrelated_skill_does_not_hide_a_missed_delivery_request(self):
        self.repeat("open a PR against staging", {"e": "skill", "name": "debug"})
        self.assertEqual([(m["skill"], m["n"]) for m in coach.missed_skill_clusters()], [("ship", 3)])
        self.repeat("open a PR against staging", {"e": "skill", "name": "debug"},
                    {"e": "skill", "name": "honey:ship"})
        self.assertEqual(coach.missed_skill_clusters(), [])
        self.repeat("open a PR against staging", {"e": "skill", "name": "debug"},
                    {"e": "tool", "coverage": False})
        self.assertEqual(coach.missed_skill_clusters(), [])
        self.assertEqual(coach.analyze()["unobserved_skills"], [{"skill": "ship", "asks": 3, "sessions": 3}])

    def test_unobservable_and_used_turns_are_not_misses(self):
        self.repeat("open a PR against staging", {"e": "tool", "coverage": False})
        self.assertEqual(coach.missed_skill_clusters(), [])
        self.assertEqual(coach.analyze()["unobserved_skills"], [{"skill": "ship", "asks": 3, "sessions": 3}])
        self.repeat("open a PR against staging", {"e": "skill", "name": "ship"})
        self.assertEqual(coach.missed_skill_clusters(), [])
        self.assertEqual(coach.analyze()["unobserved_skills"], [])


if __name__ == "__main__":
    unittest.main()
