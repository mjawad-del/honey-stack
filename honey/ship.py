"""`honey ship`: check, commit, push and open (or reuse) a PR in one call, so shipping is one tool call
instead of six to eight. Safe by construction: stages only named paths, never forces a push, refuses the
default branch unless told otherwise, and commits nothing when the check fails."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

USAGE = "honey ship [TARGET-BRANCH] [-m SUBJECT] [--body TEXT] [--trailer LINE]... [--fixes 1,2] [--check CMD] [--pr] [paths...]"


def _run(args, **kw):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


def _gh() -> list:
    """The gh command: HONEY_GH may name an executable or hold a JSON argv list (tests, Windows wrappers)."""
    raw = os.environ.get("HONEY_GH", "gh")
    return json.loads(raw) if raw.lstrip().startswith("[") else [raw]


def _git(*args) -> str:
    r = _run(["git", *args])
    return r.stdout.strip() if r.returncode == 0 else ""


def _default_branch() -> str:
    ref = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref:
        return ref.split("/", 1)[-1]
    for name in ("main", "master"):
        if _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}"):
            return name
    return "main"


def _fail(msg: str, code: int = 1) -> int:
    print(f"honey ship: {msg}", file=sys.stderr)
    return code


def _message(a) -> str:
    parts = [a.message.strip()]
    if a.body:
        parts.append(a.body.strip())
    fixes = [f"Fixes #{n.strip().lstrip('#')}" for n in (a.fixes or "").split(",") if n.strip()]
    if fixes:
        parts.append("\n".join(fixes))
    if a.trailer:
        parts.append("\n".join(a.trailer))
    return "\n\n".join(parts) + "\n"


def _remote_branch(name: str) -> bool:
    """True when `name` is a branch on origin: the local remote-tracking ref, else one ls-remote call."""
    if _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}"):
        return True
    return _run(["git", "ls-remote", "--exit-code", "--heads", "origin", name]).returncode == 0


def remote_head(name):
    """Inspect the exact remote ref. A local tracking ref may have outlived the branch."""
    ref = "refs/heads/" + name
    result = _run(["git", "ls-remote", "--heads", "origin", ref], timeout=45)
    if result.returncode:
        raise ValueError("remote branch lookup failed")
    if not result.stdout:
        return None
    fields = result.stdout.strip().split()
    if len(fields) != 2 or fields[1] != ref or not re.fullmatch(r"[a-f0-9]{40}", fields[0]):
        raise ValueError("ambiguous remote branch")
    return fields[0]


def _is_path(word: str) -> bool:
    return os.path.lexists(word) or bool(_git("ls-files", "--", word))  # tracked-but-deleted files count


def _read_gh(*args):
    result = _run([*_gh(), *args], timeout=45)
    if result.returncode:
        raise ValueError("GitHub lookup failed. Verify the destination before retrying.")
    return json.loads(result.stdout)


def repository():
    """Pin gh and the push to one destination, including when an upstream is configured."""
    info = _read_gh("repo", "view", "--json", "url")
    url = info.get("url") if isinstance(info, dict) else None
    if not isinstance(url, str) or not re.fullmatch(r"https://[\w.-]+/[\w.-]+/[\w.-]+", url):
        raise ValueError("cannot identify the pull request repository")
    _check_origin(url)
    return url


def _check_origin(url):
    remote = _git("remote", "get-url", "--all", "origin")
    pushes = _git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if not remote or "\n" in remote or len(pushes) != 1:
        raise ValueError("expected one push destination on origin")
    for source in {remote, pushes[0]}:
        if os.path.isdir(source) and remote == pushes[0]:
            source = _git("-C", source, "remote", "get-url", "origin")
        dest = re.sub(r"^(?:https://|ssh://git@|git@)", "", source).replace(":", "/", 1)
        if dest.rstrip("/").removesuffix(".git").lower() != url[8:].lower():
            raise ValueError("GitHub repository does not match origin")


def open_pr(repo, branch, base, draft, head=None):
    """Only a successful empty list establishes absence. Never infer it from an error."""
    rows = _read_gh("pr", "list", "--repo", repo, "--head", branch, "--state", "open",
                    "--json", "url,state,baseRefName,headRefName,headRefOid,isDraft,isCrossRepository")
    if not isinstance(rows, list) or len(rows) > 1 or (rows and not isinstance(rows[0], dict)):
        raise ValueError("invalid or ambiguous pull request lookup")
    if not rows:
        return None
    pr = rows[0]
    if (pr.get("state") != "OPEN" or pr.get("isCrossRepository") is not False or
            not re.fullmatch(re.escape(repo) + r"/pull/[1-9]\d*", str(pr.get("url")), re.I)):
        raise ValueError("expected an open pull request in the origin repository")
    if pr.get("baseRefName") != base:
        raise ValueError(f"PR base mismatch: requested {base}, found {pr.get('baseRefName')}")
    if (pr.get("headRefName") != branch or not re.fullmatch(r"[0-9a-f]{40}", str(pr.get("headRefOid")))
            or (head is not None and pr.get("headRefOid") != head)):
        raise ValueError("PR head does not match the requested branch and revision")
    if pr.get("isDraft") is not draft:
        raise ValueError("PR draft status does not match the request")
    return pr


def _split_target(words: list):
    """Pull the PR target branch out of the positional words: any word naming a branch on origin that isn't
    a path. Returns (target, paths, error)."""
    target, paths = None, []
    for word in words:
        if _is_path(word):
            if not word.startswith(("-", ".", "/")) and _remote_branch(word):
                return None, [], (f"{word!r} is both a file and a branch on origin; "
                                  f"use --base {word} for the PR target or ./{word} for the file")
            paths.append(word)
        elif _remote_branch(word):
            if target:
                return None, [], f"two target branches given ({target!r}, {word!r}); pick one"
            target = word
        else:
            paths.append(word)  # git add reports the unknown pathspec
    return target, paths, None


def main(argv: list, *, before_write=None) -> int:
    p = argparse.ArgumentParser(prog="honey ship", usage=USAGE, description=__doc__)
    p.add_argument("-m", "--message", help="commit subject, also the PR title by default; omit to ship existing commits")
    p.add_argument("--body", help="commit body")
    p.add_argument("--trailer", action="append", help="trailer line, e.g. 'Co-Authored-By: …' (repeatable)")
    p.add_argument("--fixes", help="issue numbers closed by this change, comma-separated")
    p.add_argument("--check", help="shell command that must pass before anything is committed")
    p.add_argument("--pr", action="store_true", help="open a PR, or report the open one for this branch")
    p.add_argument("--title", help="PR title (default: the subject)")
    p.add_argument("--pr-body-file", help="PR body (default: commit body and Fixes lines)")
    p.add_argument("--base", help="PR base branch (default: the remote's default branch)")
    p.add_argument("--draft", action="store_true")
    p.add_argument("--allow-default", action="store_true", help="permit committing on the default branch")
    p.add_argument("paths", nargs="*", help="a branch on origin (PR target, implies --pr) and/or paths to stage")
    a = p.parse_intermixed_args(argv)  # `honey ship staging -m "..." a.py`: target first, paths after options
    target, a.paths, err = _split_target(a.paths)
    if err:
        return _fail(err, 2)
    if target:
        if a.base and a.base != target:
            return _fail(f"target {target!r} conflicts with --base {a.base!r}", 2)
        a.base, a.pr = target, True

    branch = _git("branch", "--show-current")
    if not branch:
        return _fail("not on a branch (detached HEAD or not a git repo)", 2)
    default = _default_branch()
    if branch == default and not a.allow_default:
        return _fail(f"on the default branch {default!r}; create a branch first or pass --allow-default", 2)
    base = a.base or default
    if a.pr and (base == branch or base.startswith('-') or
                 _run(["git", "check-ref-format", "refs/heads/" + base]).returncode):
        return _fail("expected a valid PR base different from the source branch", 2)
    initial = _git("rev-parse", "HEAD")

    if a.check:
        r = subprocess.run(a.check, shell=True)
        if r.returncode != 0:
            return _fail(f"check failed (exit {r.returncode}); nothing committed")
    if a.pr:
        try:
            repo = repository()
            before = open_pr(repo, branch, base, a.draft)
            if not remote_head(base):
                return _fail("PR base is missing on origin. Check the destination before retrying.")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            return _fail(str(exc))
    if _git("branch", "--show-current") != branch or _git("rev-parse", "HEAD") != initial:
        return _fail("branch or revision changed during preflight")
    if not a.message:
        # No subject: ship commits that already exist, never guess a message for uncommitted work.
        if a.paths or _run(["git", "diff", "--cached", "--quiet"]).returncode != 0:
            return _fail("uncommitted changes need a subject: honey ship -m \"<subject>\" ... (or commit them first)", 2)
        base_ref = f"origin/{a.base or default}"
        ahead = _git("rev-list", "--count", f"{base_ref}..HEAD") if _git("rev-parse", "--verify", "--quiet", base_ref) else "1"
        if ahead in ("", "0"):
            return _fail(f"nothing to ship: no commits ahead of {base_ref} and nothing staged", 2)
    else:
        if a.paths:
            r = _run(["git", "add", "--", *a.paths])
            if r.returncode != 0:
                return _fail(r.stderr.strip() or "git add failed", 2)
        if _run(["git", "diff", "--cached", "--quiet", "--", *a.paths]).returncode == 0:
            return _fail("nothing staged; name the paths to ship", 2)
        cmd = ["git", "commit", "-q", "-F", "-"]
        if a.paths:
            cmd += ["--only", "--", *a.paths]
        r = _run(cmd, input=_message(a))
        if r.returncode != 0:
            return _fail("commit failed (a hook may have rejected it); nothing pushed\n" + (r.stdout + r.stderr).strip())
        print(f"committed {_git('rev-parse', '--short', 'HEAD')} {a.message.strip()}", flush=True)

    head = _git("rev-parse", "HEAD")
    if not head or (not a.message and head != initial) or _git("branch", "--show-current") != branch:
        return _fail("branch changed before push")
    try:
        if a.pr:
            _check_origin(repo)
        if before_write:
            before_write(repo, branch, head)
        # A concurrent branch update must never substitute a different revision for this commit.
        push = _run(["git", "push", "-q", "origin", f"{head}:refs/heads/{branch}"], timeout=120)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _fail(str(exc))
    if push.returncode != 0:
        err = push.stderr.strip()
        if "rejected" in err or "non-fast-forward" in err or "fetch first" in err:
            return _fail("push rejected: the remote moved. Fetch, integrate and rerun checks; never force.\n" + err)
        return _fail("push failed\n" + err)
    print(f"pushed {branch} -> origin/{branch}")
    if _git("branch", "--show-current") != branch or _git("rev-parse", "HEAD") != head:
        return _fail("local branch changed during push. Inspect the published commit before retrying.")
    if _run(["git", "branch", "--set-upstream-to=origin/" + branch, "--", branch]).returncode:
        return _fail("commit pushed but tracking branch could not be configured")
    if not a.pr:
        return 0
    try:
        existing = open_pr(repo, branch, base, a.draft, head)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _fail(str(exc))
    if before and (not existing or existing["url"] != before["url"]):
        return _fail("PR changed during the push. Inspect the branch before retrying.")
    if existing:
        print(f"pr {existing['url']} (already open; body unchanged)")
        return 0

    title = a.title or (a.message or "").strip()
    body_file, tmp = a.pr_body_file, None
    if title and not body_file:
        fd, tmp = tempfile.mkstemp(prefix="honey-ship-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_message(argparse.Namespace(message="", body=a.body, fixes=a.fixes, trailer=None)).strip() + "\n")
        body_file = tmp
    try:
        cmd = [*_gh(), "pr", "create", "--repo", repo, "--head", branch, "--base", base]
        # No subject or title: gh fills both from the branch's commits.
        cmd += ["--title", title, "--body-file", body_file] if title else ["--fill"]
        if before_write:
            before_write(repo, branch, head)
        try:
            _run(cmd + (["--draft"] if a.draft else []), timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            pass  # The server may have accepted the request. Reconcile exactly once below.
        try:
            verified = open_pr(repo, branch, base, a.draft, head)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return _fail(str(exc))
    finally:
        if tmp:
            os.unlink(tmp)
    if not verified:
        return _fail("PR creation unconfirmed after push. Check GitHub before retrying.")
    print(f"pr {verified['url']} (opened)")
    return 0
