#!/usr/bin/env python3
"""Compare Honey direct prompts with and without Delusional guidance. Installed hooks are disabled."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from honey import experiment, intent, modes
import suite


def _build_system_prompt(agent: str, delusional: bool, user_prompt: str) -> str:
    state = {"mode": "direct", "delusional": delusional}
    base = modes.render(agent, state)
    # render already supplies the full guidance. Only tight scope adds a turn-specific guardrail.
    if delusional and intent.tight_scope(user_prompt):
        base += "\n\n" + modes.delusional_turn_context(state, tight_scope=True)
    if base.count(modes.DELUSIONAL_GUIDANCE) != int(delusional):
        raise RuntimeError("rendered guidance does not match the assigned Delusional condition")
    return base


def _run_agent(agent: str, model: str, work: Path, system_prompt: str, user_prompt: str, timeout: int) -> tuple:
    env = dict(os.environ)
    env["HONEY_DISABLE"] = "1"  # isolate from user's installed global hooks; system prompt carries exact test condition
    t0 = time.perf_counter()
    if agent == "claude":
        cmd = [
            "claude", "-p", user_prompt,
            "--append-system-prompt", system_prompt,
            "--permission-mode", "bypassPermissions",
            "--no-session-persistence",
            "--output-format", "text",
        ]
        if model:
            cmd.extend(["--model", model])
        proc = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        return proc.stdout, proc.stderr, proc.returncode, round(time.perf_counter() - t0, 3)
    if agent == "codex":
        combined = f"[System Instructions]\n{system_prompt}\n\n[User Task]\n{user_prompt}"
        out_msg = work.parent / f"{work.name}.last.txt"
        cmd = [
            "codex", "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "workspace-write", "-o", str(out_msg),
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.append(combined)
        proc = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        reply = out_msg.read_text(encoding="utf-8") if out_msg.is_file() else proc.stdout
        if out_msg.is_file():
            out_msg.unlink()
        return reply, proc.stderr, proc.returncode, round(time.perf_counter() - t0, 3)
    raise ValueError(f"unsupported agent: {agent}")


def _git_baseline() -> str:
    res = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO), capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else "working-tree"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="verify fixtures and graders offline (no LLM calls)")
    parser.add_argument("--agent", choices=("claude", "codex"), default="claude")
    parser.add_argument("--model", default="", help="explicit model passed to the agent CLI")
    parser.add_argument("--tasks", nargs="+", choices=sorted(suite.TASKS), default=list(suite.TASKS))
    parser.add_argument("--trials", type=int, default=1, help="paired trials per task (1 control + 1 treatment per trial)")
    parser.add_argument("--workers", type=int, default=1, help="concurrent agent runs")
    parser.add_argument("--timeout", type=int, default=180, help="seconds per trial")
    parser.add_argument("--out", default="", help="directory for Honey schema_version=1 JSON reports")
    args = parser.parse_args(argv)

    if args.self_test:
        result = suite.self_test()
        print(json.dumps(result, indent=2))
        return 0

    if not 1 <= args.trials <= 20 or args.timeout < 1 or args.workers < 1:
        parser.error("use 1–20 trials, positive timeout and positive workers")
    if len(set(args.tasks)) != len(args.tasks):
        parser.error("specify each task once")
    if not shutil.which(args.agent):
        print(f"error: agent CLI {args.agent!r} not found on PATH", file=sys.stderr)
        return 2

    out_dir = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="honey-delu-ab-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    batch = uuid.uuid4().hex
    baseline_rev = _git_baseline()
    model_label = args.model or f"{args.agent}-default"

    jobs = [
        (task_id, trial, delusional)
        for task_id in args.tasks
        for trial in range(1, args.trials + 1)
        for delusional in ((False, True) if trial % 2 else (True, False))
    ]

    def run_one(job):
        task_id, trial, delusional = job
        spec = suite.TASKS[task_id]
        arm = "on" if delusional else "off"
        run_name = f"{task_id}-{arm}-t{trial}"
        pair_id = f"{batch}-{task_id}-t{trial}"
        with tempfile.TemporaryDirectory(prefix=f"delu-{run_name}-") as tmp:
            work = Path(tmp) / "work"
            meta = suite.scaffold(task_id, work, seed=pair_id)
            sys_prompt = _build_system_prompt(args.agent, delusional, spec["prompt"])
            try:
                reply, _, rc, elapsed = _run_agent(
                    args.agent, args.model, work, sys_prompt, spec["prompt"], args.timeout
                )
            except subprocess.TimeoutExpired:
                reply, rc, elapsed = "", 124, float(args.timeout)
            graded = suite.grade(task_id, work, meta, reply=reply)
        report = {
            "schema_version": 1,
            "name": run_name,
            "pair_id": pair_id,
            "arm": "treatment" if delusional else "control",
            "intervention": "delusional",
            "kind": "prompt",
            "host": args.agent,
            "runtime": baseline_rev,
            "budget_seconds": args.timeout,
            "workers": args.workers,
            "task": task_id,
            "baseline": baseline_rev,
            "model": model_label,
            "delusional": delusional,
            "elapsed_seconds": elapsed,
            "checks": graded["checks"],
            "metrics": graded["metrics"],
            "primary_metric": graded["primary_metric"],
            "agent_exit_code": rc,
        }
        report_path = out_dir / f"{run_name}.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        passed = sum(1 for c in graded["checks"] if c["status"] == "passed")
        total = len(graded["checks"])
        print(f"[{run_name}] exit={rc} · {passed}/{total} checks · {elapsed:.1f}s · metrics={graded['metrics']}", flush=True)
        return task_id, str(report_path)

    by_task = {task_id: [] for task_id in args.tasks}
    try:
        if args.workers > 1:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for task_id, report_path in pool.map(run_one, jobs):
                    by_task[task_id].append(report_path)
        else:
            for job in jobs:
                task_id, report_path = run_one(job)
                by_task[task_id].append(report_path)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    all_summaries = {}
    for task_id in args.tasks:
        ab = experiment.compare_ab(by_task[task_id])
        all_summaries[task_id] = ab
        print(f"  => {task_id}: verdict={ab['verdict']} · deltas={ab['metric_deltas']}", flush=True)

    summary_path = out_dir / "ab-summary.json"
    summary_path.write_text(json.dumps(all_summaries, indent=2), encoding="utf-8")
    print(f"\nReports written to: {out_dir}")
    print(f"Summary written to: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
