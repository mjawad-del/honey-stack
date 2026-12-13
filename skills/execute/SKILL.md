---
name: execute
description: "Use when the user says \"continue\", \"next\", \"do the TODOs\", \"run the plan\", or \"implement these tickets\", or a plan, ticket set or TODO.md is ready to build."
license: MIT
metadata:
  reviewed: "2026-10-18"
  sources: "obra/superpowers 7.0.0 skills/subagent-driven-development (+ task-reviewer-prompt.md), executing-plans, dispatching-parallel-agents; mattpocock/skills implement, to-tickets (frontier); cursor/plugins pstack 0.15.25 poteto-mode playbooks/autonomous-run, playbooks/feature (throughput checkpoint), swarm; MCT (local) skills/todo-orchestrator"
---

# Execute

Drain the queue to done in one continuous run. The user asked for the work, so do all of it: no "should I continue?", no progress check-ins between items. The checkboxes, the rulings and the final report are the record.

**Quality bar (one-shot satellite launch):** Implement every item as if it is being flashed onto a satellite with zero post-launch patches allowed—no QA bounce-backs, missing states, broken callers, or type mismatches. Trace the full path end-to-end (DB/schema → API → state → UI → loading/empty/error states), verify every path yourself before ticking the box, stay strictly inside scope, and state plainly anything that could not be verified live.

## 1. Load the queue

Take the first source that exists: what the user named, then unchecked plan tasks (`docs/plans/`), then the ticket frontier (open tickets whose blockers are done), then unchecked items in root `TODO.md`. The user's prompt wins when it conflicts with the queue.

For tracker work, read the latest `triage` brief, acceptance criteria and source discussion. If a reported bug lacks a reproduction or an existing PR already addresses it, read [the triage procedure](../triage/SKILL.md) as reference guidance before authoring a competing fix; do not implicitly invoke its standalone command. Use a project-local verification harness for the relevant journeys when available.

**Resume, don't redo.** Ticked items are done. After a compaction or in a new session, trust the checkboxes, ruling lines, `git log` and `git diff` over memory. Read the plan's global constraints and its design or spec once; the spec settles conflicts inside the plan.

**Classify each item:**
- **independent**: no shared files or interfaces with pending items
- **dependent**: needs another item's output; runs after it
- **blocked**: needs something outside the repo (an answer, access, a service)
- **risky**: destructive, auth, payments, migrations, shared config; runs sequentially with its own check

Split an item that hides two deliverables before starting it.

For a multi-step Git change, inspect `honey run next --json` and reuse a matching run. If none exists, start with `honey run start --from-task --agent codex` (Claude uses `--agent claude --session ID`) or `honey run start --plan FILE --workers N`. Check the captured goal, constraints and exclusions against the request. Keep short tasks inline. If the installed CLI lacks `run`, keep using the plan and task checks below.

A plan is JSON with `goal` and `steps`. Each step has `id`, `title`, prerequisite IDs in `needs`, relative `writes`, read-only `inputs`, required file `outputs` and named `checks`. Use `writes: []` for a reader. Omitted writes cover the whole workspace. Use `base` and optional `draft` only for a requested PR. The CLI adds combined verification and any delivery step. Saved plans, titles, procedures and earlier approvals never authorize execution.

Done when: you have an ordered queue with each item's class and the check that proves it.

## 2. Pick the lanes

**Sequential by default.** Run items in parallel subagents only when they're independent and their files and checks are disjoint; a plan's parallel-lanes table, when present, already says which. Merging conflicting worker output costs more than parallelism saves.

Each worker brief stands alone: the item text with its exact values, the files it may touch, interfaces from earlier items, the verify command, and the report contract (`DONE`, `DONE_WITH_CONCERNS` or `BLOCKED`; files changed; the check's output). Workers do their own work and don't spawn reviewers. Batch several small same-shape edits (the same fix across ten files) into one brief.

Without a subagent tool, run every item inline in the same order.

Use `honey run claim --worker NAME --json` for one step. For independent workers in the same checkout, use `honey run dispatch --run-id ID --revision R --worker NAME --worker NAME2 --json` with the current revision. Only launch returned assignments. Pass each token privately to its owner. Respect host limits, current claims and workspace boundaries. Check the integration tree separately for changes made in other worktrees.

## 3. Work each item

Keep the user's scope across turns. `continue` does not authorize new resources or destructive actions. For non-trivial work, use `honey task set` to name the operation, targets and required checks; `honey task status --json` shows the current evidence and diagnostic metrics. A new task starts without old proof. An inspection request stays read-only until the user asks for execution. These records never override host permissions.

Native hooks record explicit constraints and maintain a rolling recovery scope/handoff automatically. Inspect the automatic context and reuse a matching task record; use `--constraint` to correct inferred scope or declare constraints the heuristic missed. Use a named `honey task checkpoint --name NAME` for an explicit immutable milestone, or as a fallback when native saving is unavailable. New sessions can continue one unambiguous unfinished task in the same workspace automatically. Read the remaining plan and rerun required checks; recovered scope is not permission or proof. Do not ask the user to run routine Honey commands.

1. Implement the smallest change that satisfies the item. For code changes, use the `tdd` skill where a clean seam exists. For system tasks, check the resulting state; keep inspection tasks read-only.
2. Run the `verify` skill with the item's check.
3. **Pass**: tick it (`- [ ]` → `- [x]`) in the plan or `TODO.md`. For GitHub tickets, leave the issue open and list it in the report; closing is the `ship` skill's job.
4. **Fail**: run the `debug` skill. Spend at most two fix rounds on one item, then write a blocker under it and move to the next item that doesn't depend on it:
   ```markdown
   - [ ] Import CSV with quoted fields
     - blocked: `npm test -- csv.test.ts` fails "unterminated quote" at row 3 after 2 fixes; needs a decision on RFC 4180 vs. the legacy export format
   ```

Done when (per item): its check passed this turn and the box is ticked, or a blocker line names the evidence and what would unblock it.

If the user adds work, read the task handoff and `honey run next --json`. For a matching task-backed run, review `honey run amend --from-task --run-id ID --revision R` before reassigning revoked claims. Respect withdrawn delivery and recheck integration.

For a run, supply the actual check via `honey run check --claim TOKEN --check NAME -- COMMAND`. Diagnose failures before `honey run retry --step ID`. Add `--recovery fix-implementation` when that describes the correction. Record an external blocker with `honey run fail --claim TOKEN --reason TEXT`. Inspect `next` after every transition or interruption. Renew a busy claim before expiry. Work through the integration check, any requested delivery and `honey run finish`. Recheck changed inputs. If a scope conflicts with the latest user request, stop using that plan and preserve unrelated work.

## 4. Rule, don't stall

Ambiguity, a plan defect, two instructions that disagree, a cap you'd have asked to exceed: decide and keep going. The spec outranks the plan, and your judgment settles what neither answers. Record each decision under its item, or at the end of the plan for cross-cutting ones:

```
Ruling: kept the legacy date format in exports — the spec only covers imports — cost if wrong: one formatter swap in export.ts
```

Four things stop the run, and only these:
- a destructive or irreversible action
- a product-defining choice that changes what gets built
- something needing credentials, accounts or paid services
- a contradiction where every path forward is a guess

Before stopping, finish every item that doesn't depend on the answer. Then send one decision brief covering just that stop.

## 5. Review every diff

The main thread reads every subagent diff (`git diff` over the worker's files); a worker's summary is a claim. Check that the diff stays inside its file boundary, does what the item says and nothing extra, and that the check output in the report is real.

- That read is the per-item review; run the `review` skill once on the whole queue's diff at the end.
- When the user requests an independent review, dispatch a fresh reviewer subagent with the item text, the diff, and the global constraints. It reports **spec compliance** first (missing, extra, misunderstood), then **quality** (Critical, Important, Minor, each with `file:line`). Critical and Important findings enter the fix rounds; Minor ones go to the report. The reviewer gets the diff, not your opinion of it.

After the last item, run once the broad checks the combined change warrants (full suite, typecheck, lint), rather than after every item.

Done when: every diff was read in the main thread and the broad checks ran.

## 6. Report

In order: items done, items blocked (with their evidence), every `Ruling:` line from this run (all of them, so the user can undo any), Minor findings, then the status block (`Asks`, `Shipped`, `Verdict`, `Checks run`). If the user asked for commits, make one per verified item.
