"""Read isolated RSI fixtures and exercise publication only through a stub."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import REPO, TempHome
from honey import __version__, metrics, paths
from honey.rsi import coach, observe, publish, review, store, text


def prompt(turn, on, task="csv", **fields):
    return dict(dict(e="prompt", origin="user", t=turn, task=task, request_task=task,
                     q="Optimize the CSV exporter.", delusional=on), **fields)


def correction(turn, **fields):
    return prompt(turn, False, q="Your last change broke CSV export. It is still broken.",
                  sig=["correction"], feedback_kind="behavior", **fields)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        home = TempHome()
        self.addCleanup(home.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, HONEY_HOME=home.name).start()
        patch.object(paths, "source_repo", return_value=REPO).start()

    def rows(self, key, *rows):
        ts = text.now()
        store.write_jsonl(paths.path("events", "01", key + ".jsonl"), [dict(ts=ts, **row) for row in rows])

    def test_mode_switch_credits_the_answer_but_cannot_prove_legacy_delivery(self):
        for n in range(15):
            self.rows(f"codex-{n}", prompt(1, True), correction(2), prompt(3, True), correction(4))
        data = coach.analyze()["delusional"]
        self.assertEqual([data[k]["corrections"] for k in ("delusional_on", "delusional_off")], [30, 0])
        self.assertIn("inconclusive", data["verdict"])
        self.assertEqual(data["by_host"]["codex"]["delivery"]["unknown"], 60)

    def test_failures_once_on_both_hosts(self):
        for host in ("claude", "codex"):
            attempt = dict(e="tool", t=1, task="csv", coverage=True, call="a", metrics={"tool_calls": 1})
            result = dict(attempt, metrics={"completed_calls": 1, "failed_calls": 1, "check_calls": 1})
            self.rows(host + "-sample", prompt(1, True), attempt, result, result,
                      dict(e="tool_fail", t=1, task="csv", call="a"),
                      dict(attempt, call="b", metrics={"tool_calls": 1, "completed_calls": 1, "failed_calls": 1}),
                      dict(attempt, call="c"), dict(e="receipt_gap", kind="evidence", t=1, task="csv"))
        data = coach.analyze()["delusional"]
        arm = data["delusional_on"]
        self.assertEqual((arm["tool_calls"], arm["tool_fails"]), (6, 4))
        self.assertEqual(arm["tool_fail_pct"], 100)
        for host in ("claude", "codex"):
            summary = data["by_host"][host]
            self.assertEqual(summary["results"]["unknown"], 1)
            self.assertEqual(summary["evidence_gaps"]["failed_check"], 1)

    def test_terminal_only_result_preserves_start_revision(self):
        ctx = SimpleNamespace(state={"turn": 2, "task": {"id": "csv", "scope_revision": 2}},
                              sid="fixture", agent="codex", key="codex-fixture")
        event = dict(kind="shell", tool="Bash", command="pytest", call_id="older", turn=1,
                     task_id="csv", task_revision=1, exit_code=1, completed=True, failed=True, supported=True)
        observe.tool_used(ctx, {}, event)
        tool = store.read_jsonl(observe.events_file(ctx.key))[0]
        self.assertEqual((tool["t"], tool["task_revision"]), (1, 1))
        self.assertEqual(metrics.report(ctx.state)["session"]["failed_calls"], 1)
        self.assertEqual(metrics.report(ctx.state)["task"]["failed_calls"], 0)

    def test_legacy_counts_never_supply_delivery_or_a_rate_without_a_result(self):
        self.rows("codex-sample", prompt(1, True), dict(e="tool", t=1, task="csv", coverage=True),
                  dict(e="tool_fail", t=1, task="csv"), dict(e="tool_fail", t=1, task="csv"))
        data = coach.analyze()["delusional"]
        self.assertIsNone(data["delusional_on"]["tool_fail_pct"])
        self.assertEqual(data["delusional_on"]["tool_fails"], 1)
        self.assertEqual(data["by_host"]["codex"]["results"]["unknown"], 1)
        self.assertEqual(data["by_host"]["codex"]["delusional_on"]["turns"], 0)

    def test_observer_keeps_the_answer_revision_separate_from_the_incoming_request(self):
        ctx = SimpleNamespace(state={"turn": 1, "task": {"id": "before", "scope_revision": 2},
                                     "delusional": True}, sid="fixture", agent="codex", key="codex-fixture")
        observe.user_prompt(ctx, "Optimize the exporter.", [], previous_task=None)
        observe.mode_delivery(ctx, "full")
        observe.record(ctx, "stop", len=40)
        ctx.state.update(turn=2, task={"id": "after", "scope_revision": 1}, delusional=False)
        observe.user_prompt(ctx, "It is still broken.", ["still"], previous_task="before")
        observe.mode_delivery(ctx, "off")
        observe.tool_used(ctx, {"tool_name": "Read", "tool_input": {"file_path": "example.csv"},
                                "call_id": "fixture-call", "result": {"exit_code": 0}})
        rows = store.read_jsonl(observe.events_file(ctx.key))
        second = [r for r in rows if r["e"] == "prompt"][1]
        self.assertEqual((second["task"], second["request_task"], second["runtime"]), ("before", "after", __version__))
        self.assertEqual((second["reply_to"], second["reply_revision"], second["request_revision"]), (1, 2, 1))
        self.assertIn("call", rows[-1])
        self.assertNotIn("fixture-call", json.dumps(rows))
        host = coach.analyze()["delusional"]["by_host"]["codex"]
        self.assertEqual(host["delusional_on"]["corrections"], 1)
        self.assertEqual(host["delusional_off"]["tool_calls"], 1)

    def test_unsupported_missing_and_ambiguous_are_not_proof_gaps(self):
        def tool(t, **kw):
            return dict(dict(e="tool", task="csv", t=t, coverage=True, metrics={"tool_calls": 1}), **kw)
        self.rows("claude-sample", prompt(1, True), prompt(1, False), tool(1),
                  prompt(2, True), tool(2, coverage=False), tool(2, task="elsewhere"), tool(2),
                  dict(e="receipt_gap", task="csv", t=2, kind="evidence"),
                  prompt(3, False, task=None), tool(3, task=None))
        data = coach.analyze()
        host = data["delusional"]["by_host"]["claude"]
        self.assertEqual(host["tools"], dict(ambiguous=1, missing=2, unsupported=1, linked=1))
        self.assertEqual(host["evidence_gaps"]["incomplete_capture"], 1)
        report = coach.format_analysis(data)
        self.assertLess(report.index("unsupported=1"), report.index("Delusional Mode Impact"))

    def test_suppression_and_missing_delivery_do_not_become_off(self):
        self.rows("codex-sample", prompt(1, True, runtime="1"),
                  dict(e="mode_delivery", t=1, task="csv", delivered="veto"),
                  correction(2, runtime="1"), prompt(3, True, runtime="1"),
                  dict(e="mode_delivery", t=3, task="csv", delivered="tight"))
        data = coach.analyze()["delusional"]
        host = data["by_host"]["codex"]
        self.assertEqual((host["delivery"]["veto"], host["delivery"]["tight"], host["delivery"]["unknown"]),
                         (1, 1, 1))
        self.assertEqual(host["feedback"]["missing"], 1)
        self.assertFalse(data["delusional_on"]["turns"] or data["delusional_off"]["turns"])

    def test_restarts_ambiguous_replies_and_noise_cannot_assign_a_correction(self):
        self.rows("codex-1", prompt(1, True), dict(e="start"), correction(2))
        self.rows("codex-2", prompt(1, True), correction(2, task="other"))
        self.rows("codex-3", prompt(1, True), prompt(2, False, origin="system"), correction(3))
        self.rows("codex-4", prompt(1, True, request_revision=2), correction(2, reply_to=1, reply_revision=1))
        data = coach.analyze()["delusional"]
        self.assertEqual(data["by_host"]["codex"]["feedback"], dict(linked=0, ambiguous=2, missing=2, unsupported=0))
        self.assertEqual(data["delusional_off"]["corrections"] + data["delusional_on"]["corrections"], 0)

    def test_check_classification_uses_only_earlier_normalized_results(self):
        state = {}
        for n, (cmd, code) in enumerate([("pytest", 1), ("pytest", 0), ("echo ok\npytest", 0),
                                         ("cat data.csv", 1), ("pytest", None)]):
            event = dict(command=cmd, exit_code=code, call_id=str(n), kind="shell", tool="Bash")
            row = dict(e="tool", t=1, task="csv", coverage=True, call=str(n), metrics=metrics.record(state, event))
            gap = dict(e="receipt_gap", task="csv", t=1, kind="evidence")
            self.rows(f"claude-{n}", prompt(1, True), row, gap, gap, dict(row, call="later",
                      metrics={"tool_calls": 1, "completed_calls": 1, "check_calls": 1, "failed_calls": 0}))
        host = coach.analyze()["delusional"]["by_host"]["claude"]
        self.assertEqual(host["evidence_gaps"], dict(failed_check=1, check_without_evidence=1,
                         unrecognized_command=1, no_observed_check=1, incomplete_capture=1))
        self.assertEqual(host["results"]["failed"], 2)
        self.assertEqual(host["results"]["failed_checks"], 1)

    def test_late_completion_and_duplicate_notification_keep_the_original_turn(self):
        ctx = SimpleNamespace(state={"turn": 1, "task": {"id": "csv", "scope_revision": 1}},
                              sid="fixture", agent="claude", key="claude-fixture")
        observe.user_prompt(ctx, "Validate the CSV.", [])
        observe.mode_delivery(ctx, "full")
        request = dict(tool_name="Bash", tool_input={"command": "pytest"}, tool_use_id="sample")
        observe.tool_used(ctx, request)
        ctx.state.update(turn=2, task={"id": "next", "scope_revision": 1})
        observe.user_prompt(ctx, "Check the JSON.", [], previous_task="csv")
        observe.mode_delivery(ctx, "off")
        result = dict(request, tool_response={"exit_code": 1})
        observe.tool_used(ctx, result)
        observe.tool_used(ctx, result)
        host = coach.analyze()["delusional"]["by_host"]["claude"]
        self.assertEqual(host["delusional_on"]["tool_fails"], 1)
        self.assertEqual(host["delusional_off"]["tool_calls"], 0)
        self.assertEqual(host["results"]["unknown"], 0)

    def test_delivery_comparison_requires_observed_answers_on_each_host(self):
        rows = []
        for t in range(1, 5):
            on = t % 2 == 1
            rows.extend([prompt(t, on, runtime=__version__, request_revision=1),
                         dict(e="mode_delivery", t=t, task="csv", task_revision=1,
                              delivered="reminder" if on else "off"),
                         dict(e="stop", len=50, t=t, task="csv", task_revision=1)])
        for n in range(15):
            self.rows(f"claude-{n}", *rows)
            self.rows(f"codex-{n}", *rows[:-1])
        data = coach.analyze()["delusional"]
        self.assertEqual(data["by_host"]["claude"]["verdict"], "comparable")
        self.assertEqual(data["by_host"]["codex"]["verdict"], "inconclusive")
        self.assertEqual(data["by_host"]["codex"]["answers"]["missing"], 15)
        self.assertIn("inconclusive", data["verdict"])

    def test_conflicting_identified_results_are_ambiguous(self):
        row = dict(e="tool", call="a", task="csv", t=1, coverage=True)
        self.rows("codex-a", prompt(1, True), *[dict(row, metrics=dict(tool_calls=1, completed_calls=1,
                  failed_calls=n)) for n in (0, 1)])
        data = coach.analyze()["delusional"]
        self.assertEqual(data["by_host"]["codex"]["tools"]["ambiguous"], 1)
        self.assertEqual(data["delusional_on"]["tool_calls"], 0)

    def proposal(self, quote):
        evidence = [dict(q=quote, sid=f"sample-{n}", origin="user", quarantined=False) for n in range(2)]
        return review.add(2, "skill_new", "fixture-private-title", "fixture-private-summary",
                          "fixture-private-fix", evidence, quote)

    def publish_stub(self, during_lookup=None, local=False):
        settings = dict(enabled=True, suggestions=True, repository="example/honey", base="main")
        store.write_json(paths.path("config.json"), {"rsi": {"publish": settings}})
        issues = []

        def request(*args):
            if args[0] == "api":
                if during_lookup:
                    during_lookup()
                return json.dumps([[dict(title=title, html_url="https://github.com/example/honey/issues/1",
                                         state="open") for title, _ in issues]])
            self.assertEqual(args[:2], ("issue", "create"))
            issues.append((args[args.index("--title") + 1], Path(args[-1]).read_text(encoding="utf-8")))
            return "https://github.com/example/honey/issues/1"

        with patch.object(publish, "repository", return_value=settings["repository"]), \
                patch.object(publish, "gh", side_effect=request) as gh:
            result = publish.suggestions(settings)
            if local:
                gh.assert_not_called()
        self.assertFalse(result["blocked"])
        self.assertFalse(result.get("reconciled", {}).get("blocked"))
        return issues

    def test_issue_uses_only_synthetic_text_and_compares_an_existing_route(self):
        self.proposal("Validate CSV headers against a schema for fixture-private-project.")
        issues = self.publish_stub()
        self.assertEqual(len(issues), 1)
        title, body = issues[0]
        self.assertNotIn("fixture-private", title + body)
        self.assertNotIn("sample-0", body)
        for part in ("Validate CSV headers against a schema", "Expected", "Current", "database", "route_skill"):
            self.assertIn(part, body)

    def test_unknown_provenance_cannot_enable_publication(self):
        row = self.proposal("Validate CSV headers against a schema.")
        row["evidence"][0].pop("quarantined")
        publish.save(row)
        self.assertEqual(self.publish_stub(local=True), [])

    def test_current_router_can_invalidate_example_during_lookup(self):
        source = paths.path("checkout")
        patch.object(paths, "source_repo", return_value=source).start()
        store.write_text(os.path.join(source, "skills", "database", "SKILL.md"), "description: schema")
        self.proposal("Validate CSV headers against a schema.")

        def upgrade():
            store.write_text(os.path.join(source, "skills", "tables", "SKILL.md"),
                             "description: Validate CSV headers against a schema.")
        self.assertEqual(self.publish_stub(upgrade), [])
        self.assertEqual(review.all_proposals()[0]["status"], "covered")
        self.assertIn("routing", coach.format_analysis(coach.analyze()).lower())

    def test_session_derived_diagnosis_cannot_fall_back_to_free_text_publication(self):
        review.add(1, "toolkit_fix", "fixture-private-title", "fixture-private-summary", "Investigate",
                   [dict(sid="fixture", event="prompt", origin="user", q="fixture-private-quote")], "misfire")
        self.assertEqual(self.publish_stub(local=True), [])

    def test_generic_demand_stays_local(self):
        row = self.proposal("Compare contract terms before drafting a bid.")
        row["public_example"] = dict(example="fixture-private-example", expected="fixture-private-expected",
                                     current="fixture-private-current", nearest="review", why="fixture-private")
        publish.save(row)
        self.assertEqual(self.publish_stub(local=True), [])
        self.assertEqual(review.pending()[0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
