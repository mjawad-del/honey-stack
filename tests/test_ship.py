"""`honey ship`: check, commit, push and open or reuse a PR in one call, against a real git remote and a fake gh."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

FAKE_GH = """#!/usr/bin/env python3
import json, os, subprocess, sys
log = os.environ["FAKE_GH_LOG"]
previous = open(log).read() if os.path.exists(log) else ""
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["repo", "view"]:
    print(json.dumps({"url": "https://github.com/o/r"}))
elif sys.argv[1:3] in (["pr", "view"], ["pr", "list"]):
    if os.environ.get("FAKE_GH_ERROR"):
        sys.exit("rate limit")
    if os.environ.get("ADVANCE_AFTER") == str(sum(json.loads(s)[:2] == ["pr","list"] for s in previous.splitlines())):
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "concurrent change"], check=True)
    created = next((json.loads(line) for line in previous.splitlines() if json.loads(line)[:2] == ["pr", "create"]), None)
    pr = os.environ.get("FAKE_GH_PR")
    if created and not os.environ.get("FAKE_INVISIBLE"):
        pr = "https://github.com/o/r/pull/9"
    if not pr:
        if sys.argv[2] == "list":
            print("[]"); sys.exit(0)
        print("no pull requests found", file=sys.stderr); sys.exit(1)
    base = created[created.index("--base")+1] if created else "main"
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    branch = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
    row = {"url":pr, "state":"OPEN", "headRefName":branch, "headRefOid":head, "baseRefName":base,
           "isDraft":bool(created and "--draft" in created), "isCrossRepository":False}
    row.update(json.loads(os.environ.get("FAKE_OVERRIDES", "{}")))
    print(json.dumps([row] if sys.argv[2]=="list" else row))
elif sys.argv[1:3] == ["pr", "create"]:
    if os.environ.get("FAKE_LOST_REPLY"):
        sys.exit("connection closed")
    print("https://github.com/o/r/pull/9")
"""


class Ship(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        remote, self.repo = self.tmp / "remote.git", self.tmp / "repo"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        subprocess.run(["git", "-C", str(remote), "remote", "add", "origin", "https://github.com/o/r.git"], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.git("remote", "add", "origin", str(remote))
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "init")
        self.git("push", "-q", "-u", "origin", "main")
        self.git("switch", "-q", "-c", "feat/x")
        gh = self.tmp / "fake_gh.py"
        gh.write_text(FAKE_GH, encoding="utf-8")
        self.log = self.tmp / "gh.log"
        self.env = dict(os.environ, HONEY_GH=json.dumps([sys.executable, str(gh)]), FAKE_GH_LOG=str(self.log),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

    def git(self, *args):
        return subprocess.run([*GIT, *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def ship(self, *args, **env):
        return subprocess.run([sys.executable, str(Path(REPO, "bin/honey")), "ship", *args], cwd=self.repo,
                              env=dict(self.env, **env), capture_output=True, text=True, encoding="utf-8")

    def gh_calls(self):
        return [json.loads(l) for l in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def test_commit_push_and_open_pr_in_one_call(self):
        (self.repo / "b.txt").write_text("b\n")
        (self.repo / "stray.txt").write_text("not mine\n")
        r = self.ship("-m", "feat(x): add b", "--body", "Why: b.", "--trailer", "Co-Authored-By: T <t@t>",
                      "--fixes", "55,58", "--pr", "b.txt")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("https://github.com/o/r/pull/9", r.stdout)
        msg = self.git("log", "-1", "--format=%B")
        self.assertTrue(msg.startswith("feat(x): add b"), msg)
        self.assertIn("Fixes #55", msg)
        self.assertIn("Co-Authored-By: T <t@t>", msg)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "b.txt")  # only the named path
        self.assertIn("stray.txt", self.git("status", "--porcelain"))
        self.assertEqual(self.git("rev-parse", "@{u}"), self.git("rev-parse", "HEAD"))  # pushed with upstream
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertEqual(create[create.index("--base") + 1], "main")
        self.assertEqual(create[create.index("--title") + 1], "feat(x): add b")
        body = Path(create[create.index("--body-file") + 1])
        self.assertFalse(body.exists())  # temp body file is cleaned up

    def test_named_paths_preserve_unrelated_staged_and_unstaged_work(self):
        (self.repo / "unrelated.txt").write_text("staged work\n", encoding="utf-8")
        self.git("add", "unrelated.txt")
        (self.repo / "unrelated.txt").write_text("later unstaged work\n", encoding="utf-8")
        index = self.git("show", ":unrelated.txt")
        (self.repo / "b.txt").write_text("requested\n", encoding="utf-8")
        r = self.ship("-m", "fix: b only", "b.txt")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "b.txt")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "unrelated.txt")
        self.assertEqual(self.git("show", ":unrelated.txt"), index)
        self.assertEqual((self.repo / "unrelated.txt").read_text(encoding="utf-8"), "later unstaged work\n")

    def test_unchanged_named_path_does_not_commit_unrelated_index(self):
        (self.repo / "unrelated.txt").write_text("staged work\n", encoding="utf-8")
        self.git("add", "unrelated.txt")
        head = self.git("rev-parse", "HEAD")
        r = self.ship("-m", "fix: unchanged a", "a.txt")
        self.assertEqual(r.returncode, 2, r.stderr + r.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "unrelated.txt")

    def test_named_directory_and_deletion_leave_other_staged_work_alone(self):
        (self.repo / "a.txt").unlink()
        (self.repo / "src").mkdir()
        (self.repo / "src" / "b.txt").write_text("requested\n", encoding="utf-8")
        (self.repo / "unrelated.txt").write_text("staged\n", encoding="utf-8")
        self.git("add", "unrelated.txt")
        r = self.ship("-m", "fix: replace a", "a.txt", "src")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").splitlines(), ["a.txt", "src/b.txt"])
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "unrelated.txt")

    def test_no_paths_commits_existing_index_without_staging_worktree(self):
        (self.repo / "a.txt").write_text("staged\n", encoding="utf-8")
        self.git("add", "a.txt")
        (self.repo / "a.txt").write_text("unstaged\n", encoding="utf-8")
        r = self.ship("-m", "fix: staged a")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("show", "HEAD:a.txt"), "staged")
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "unstaged\n")

    def test_branch_tracking_main_pushes_to_its_own_name(self):
        self.git("switch", "-q", "-c", "feat/y", "--track", "origin/main")
        (self.repo / "b.txt").write_text("b\n")
        r = self.ship("-m", "fix: b", "b.txt")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{u}"), "origin/feat/y")
        self.assertNotEqual(self.git("rev-parse", "origin/main"), self.git("rev-parse", "HEAD"))  # main untouched

    def test_existing_pr_is_reused_not_duplicated(self):
        (self.repo / "b.txt").write_text("b\n")
        r = self.ship("-m", "fix: b", "--pr", "b.txt", FAKE_GH_PR="https://github.com/o/r/pull/3")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("pull/3", r.stdout)
        self.assertFalse([c for c in self.gh_calls() if c[:2] == ["pr", "create"]])

    def test_mirror_must_match_the_github_destination(self):
        self.git('-C', str(self.tmp / 'remote.git'), 'remote', 'set-url', 'origin', 'https://github.com/o/another.git')
        self.git("commit", "--allow-empty", "-qm", "local")
        self.assertNotEqual(self.ship("--pr").returncode, 0)
        self.assertFalse(self.git('ls-remote','--heads','origin','feat/x'))

    def test_concurrent_commit_during_lookup_is_not_published(self):
        self.git("commit", "--allow-empty", "-qm", "intended")
        result = self.ship('--pr', ADVANCE_AFTER='0')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.git('ls-remote','--heads','origin','feat/x'))

    def test_bad_base_and_ambiguous_or_incomplete_head_cannot_start_a_push(self):
        self.git("commit", "--allow-empty", "-qm", "intended")
        for base in ('../main', 'feat/x', '-oops'):
            self.assertNotEqual(self.ship('--pr', '--base=' + base).returncode, 0)
        result = self.ship('--pr', FAKE_GH_PR='https://github.com/o/r/pull/2',
                           FAKE_OVERRIDES='{"headRefOid": null}')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.git('ls-remote','--heads','origin','feat/x'))

    def test_conflicting_pr_or_unknown_state_never_updates_a_remote(self):
        (self.repo / "b.txt").write_text("b\n")
        original = self.git("rev-parse", "HEAD")
        for wrong in ({"baseRefName":"staging"}, {"headRefName":"other"}, {"isDraft":True},
                      {"url":"https://github.com/o/other/pull/4"}, {"isCrossRepository":True}, None):
            with self.subTest(wrong=wrong):
                env = {"FAKE_GH_PR":"https://github.com/o/r/pull/3", "FAKE_OVERRIDES":json.dumps(wrong)}
                if wrong is None:
                    env = {"FAKE_GH_ERROR":"1"}
                result = self.ship("--pr", "--base", "main", "-m", "test", "b.txt", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.git("rev-parse", "HEAD"), original)
                self.assertEqual(self.git("ls-remote", "--heads", "origin", "feat/x"), "")
        self.assertFalse([c for c in self.gh_calls() if c[:2] == ["pr", "create"]])

    def test_missing_explicit_base_is_detected_before_committing_or_pushing(self):
        (self.repo / "b.txt").write_text("b\n")
        initial = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/deleted", initial)
        result = self.ship("--pr", "--base", "deleted", "-m", "test", "b.txt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("base", result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), initial)
        self.assertEqual(self.git("ls-remote", "--heads", "origin", "feat/x"), "")
        self.assertFalse([c for c in self.gh_calls() if c[:2] == ["pr", "create"]])

    def test_cannot_claim_success_on_stale_sha_or_missing_readback(self):
        (self.repo / "b.txt").write_text("b\n")
        r = self.ship("--pr", "-m", "feat: b", "b.txt", FAKE_OVERRIDES=json.dumps({"headRefOid":"e"*40}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("head", r.stderr)
        self.log.unlink()
        r = self.ship("--pr", FAKE_INVISIBLE="yes")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.gh_calls()), 1)

    def test_lost_creation_response_is_reconciled_once(self):
        (self.repo / "b.txt").write_text("b\n")
        r = self.ship("--pr", "--draft", "-m", "feat: b", "b.txt", FAKE_LOST_REPLY="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.gh_calls()), 1)

    def test_failed_check_commits_nothing(self):
        (self.repo / "b.txt").write_text("b\n")
        head = self.git("rev-parse", "HEAD")
        r = self.ship("-m", "fix: b", "--check", f"{sys.executable} -c 'raise SystemExit(3)'", "b.txt")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_refuses_default_branch_and_empty_commit(self):
        self.git("switch", "-q", "main")
        (self.repo / "b.txt").write_text("b\n")
        r = self.ship("-m", "fix: b", "b.txt")
        self.assertEqual(r.returncode, 2)
        self.assertIn("default branch", r.stderr)
        self.git("switch", "-q", "feat/x")
        r = self.ship("-m", "fix: nothing")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nothing staged", r.stderr)

    def test_rejected_push_never_forces(self):
        (self.repo / "b.txt").write_text("b\n")
        self.assertEqual(self.ship("-m", "fix: b", "b.txt").returncode, 0)
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", "-b", "feat/x", str(self.tmp / "remote.git"), str(other)], check=True)
        (other / "c.txt").write_text("c\n")
        subprocess.run([*GIT, "add", "c.txt"], cwd=other, check=True)
        subprocess.run([*GIT, "commit", "-qm", "c"], cwd=other, check=True)
        subprocess.run([*GIT, "push", "-q"], cwd=other, check=True)
        remote_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=other, capture_output=True, text=True).stdout
        (self.repo / "d.txt").write_text("d\n")
        r = self.ship("-m", "fix: d", "d.txt")
        self.assertEqual(r.returncode, 1)
        self.assertIn("push rejected", r.stderr)
        self.assertEqual(self.git("ls-remote", "origin", "feat/x").split()[0], remote_head.strip())


    def remote_branch(self, name):
        self.git("push", "-q", "origin", f"main:{name}")
        self.git("fetch", "-q", "origin")

    def test_bare_remote_branch_is_the_pr_target(self):
        self.remote_branch("staging")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        r = self.ship("-m", "fix: b", "staging", "b.txt")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "b.txt")
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertEqual(create[create.index("--base") + 1], "staging")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{u}"), "origin/feat/x")  # never pushed onto staging

    def test_any_remote_branch_name_works(self):
        for i, name in enumerate(("main", "test", "release/2.0")):
            if name != "main":
                self.remote_branch(name)
            (self.repo / f"f{i}.txt").write_text("x\n", encoding="utf-8")
            self.log.unlink(missing_ok=True)
            r = self.ship("-m", f"fix: {i}", name, f"f{i}.txt")
            self.assertEqual(r.returncode, 0, (name, r.stderr + r.stdout))
            create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
            self.assertEqual(create[create.index("--base") + 1], name)

    def test_target_first_then_options_then_paths(self):
        self.remote_branch("staging")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        r = self.ship("staging", "-m", "fix: b", "--fixes", "7", "b.txt")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD"), "b.txt")
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertEqual(create[create.index("--base") + 1], "staging")

    def test_ship_staging_without_message_pushes_existing_commits(self):
        self.remote_branch("staging")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        self.git("add", "b.txt")
        self.git("commit", "-qm", "feat: committed earlier")
        r = self.ship("staging")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertEqual(create[create.index("--base") + 1], "staging")
        self.assertIn("--fill", create)  # title and body from the commits
        self.assertEqual(self.git("rev-parse", "@{u}"), self.git("rev-parse", "HEAD"))

    def test_without_message_uncommitted_work_is_not_guessed(self):
        self.remote_branch("staging")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        r = self.ship("staging", "b.txt")
        self.assertEqual(r.returncode, 2)
        self.assertIn("-m", r.stderr)
        self.assertEqual(self.git("rev-list", "--count", "main..HEAD"), "0")

    def test_nothing_to_ship(self):
        self.remote_branch("staging")
        r = self.ship("staging")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nothing to ship", r.stderr)

    def test_word_that_is_both_file_and_branch_is_refused(self):
        self.remote_branch("staging")
        (self.repo / "staging").write_text("s\n", encoding="utf-8")
        r = self.ship("-m", "fix: s", "staging")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--base", r.stderr)
        self.assertEqual(self.git("rev-list", "--count", "main..HEAD"), "0")

    def test_unknown_word_is_still_a_path(self):
        r = self.ship("-m", "fix: x", "nosuchbranch")
        self.assertEqual(r.returncode, 2)
        self.assertIn("did not match", r.stderr)


if __name__ == "__main__":
    unittest.main()
