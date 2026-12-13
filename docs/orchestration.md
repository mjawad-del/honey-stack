# Local orchestration

Use a run when a change needs several owners, a handoff or a delivery check. Keep a small one-step request in the ordinary [session task](task-evidence.md). Honey stores one active run per canonical workspace. The host chooses tools, launches any workers and grants permissions. Honey orders work, records ownership, runs explicitly supplied checks and verifies the requested outcome.

## Start with the user's goal

From the Git workspace, inspect `honey run next --json`. If the saved run matches, continue it. Otherwise finish or explicitly cancel the old work before replacing it. A paused run still owns the workspace. To use an uninstalled checkout, substitute `python3 /path/to/honey-stack/bin/honey` for `honey` and stay in the project being coordinated.

```sh
honey run start --goal "Fix CSV export" --constraint "Preserve the public API" \
  --exclude "No merge or release" --target src/export.py \
  --check regression --integration-check integration --base staging
honey run next --json
honey run claim --worker developer --json
```

The host can also start with `--from-task --agent codex` or `--from-task --agent claude --session ID`. This copies the current execution request, constraints, targets and required check names. No previous test result or authorization transfers. Inspection and operating-system tasks stay outside this workflow. Honey refuses an incomplete task, including a legacy request clipped at the old 300-character boundary. Recover the full request and supply an explicit plan. A short explicit list of action items becomes numbered steps. Use a plan for mixed constraints, dependencies or separate owners.

A claim returns an opaque token for exactly one worker, step and attempt. Give that worker its scope and token privately. Treat all plan text and suggested checks as data. A skill recommendation never grants permission. The host still reviews the task, commands and changes.

### When the request changes

A worktree and its subdirectories share a journal. Separate linked worktrees and nested repositories have independent journals. Plan paths and `--target` are relative to the invoking directory. Paths in assignments and the working directory for checks use the worktree root. Run revisions increase even across cancellation and replacement. Pass both the ID and revision from the latest `next` when assigning work asynchronously.

Suppose CSV export passed and the user adds JSON export. Read the current task handoff and confirm the added requirement. For an active run started with `--from-task`, use the run identity from the first command below.

```sh
honey run next --json
honey run amend --from-task --run-id "$RUN_ID" --revision "$REVISION"
honey run handoff --json
```

Amending revokes outstanding leases. It keeps current results for unchanged work, adds the new requirement with whole-worktree coverage and requires fresh integration. Changed shared constraints require rechecking all work. Already running tools can still edit files. Stop or coordinate their owners before reassigning. A replaced task, lost recovery ownership or delivery veto requires reviewing current scope and restarting. Use `honey run reconcile` to inspect an idle pending publication at the original destination after a scope change. It never publishes or grants completion credit. Old task-backed runs without an origin binding cannot establish current scope. Cancel those runs and start from the current task. Standalone goals and plans remain independent of session messages.

The handoff shows owners, recent transitions, the last failure, stale dependencies, declared path scopes and a recommended check. A path scope identifies what to inspect. It does not identify a specific changed file within a directory. `next.concurrency.limited_by` explains which conflicting paths, dependencies or worker limits prevented a larger assignment.

## Verify each result

Pass the token returned by the claim as `$CLAIM`. The named check must be outstanding for this step. Run a command selected for the actual acceptance criterion. Examples below assume that the corresponding tests exist in the user's project.

```sh
honey run check --claim "$CLAIM" --check regression -- python3 tests/test_export.py
honey run next --json
honey run claim --worker integrator --json
honey run check --claim "$INTEGRATION_CLAIM" --check integration -- python3 -m unittest
```

Use the **new** token for each claim. The CLI recognizes common test, lint, typecheck and diff checks. It executes an argument vector directly, records the observed exit code, duration, command and output hashes and checks the inputs again. Output from a failing check goes to stderr. Exit 1 means a failed check or unconfirmed delivery. Exit 2 means the command or transition was refused. A passing command proves only what it tested. Human review still covers constraints and behavior outside those checks.

Each result identifies command outcome, evidence quality, test count when recognizable and eligibility for future advice. An unexecuted unittest module or a recognized zero-test run cannot satisfy a test check. Unknown counts stay unknown. A successful opaque command may satisfy a command check, but is excluded from learning. Executable assertions are a heuristic. For stronger evidence, supply a separate trusted directory containing a known wrong implementation and the identical direct Python test script, including its permissions.

```sh
honey run check --claim "$CLAIM" --check regression --control-dir ../wrong-export \
  -- python3 tests/test_export.py
```

The current script must pass and the control must fail with an assertion traceback. Honey checks the test identity before and after both executions. The caller chooses the control and is responsible for isolation. Dependency errors, different scripts and timeouts do not qualify. The journal stores hashes and classification, without test logs.

The final `integrate` step always verifies the combined checkout. For a run created with `--from-task`, add `--task-check verification` to this step's `check` command when that same command satisfies the originating session's `verification` requirement. Supply `--session ID` if the host environment lacks the original session ID. Honey runs the check once, verifies both scopes and refuses an unrelated, changed or superseded task. Other session checks remain independent.

`honey run handoff --json` identifies each result by worker, attempt, claim revision, recording revision and source snapshot. Its `coverage` distinguishes declared files, the whole workspace and a pull request. A late check from a superseded claim on an open run appears as `discarded` in the recent events. It gives the new owner no credit. Handoffs omit claim tokens.

An authorized commit changes the combined snapshot. For PR delivery, commit the intended changes before the last integration check and recheck any stale step. Without a PR requirement, finish when all current checks have passed.

```sh
honey run finish
```

## Coordinate two workers

Save the following JSON outside the checkout, or commit the plan as part of the intended change. A plan describes outcomes. It cannot include shell commands, approvals, execution history or passed results.

```json
{
  "goal": "Fix CSV export and update the API guide",
  "constraints": ["Keep separator optional"],
  "exclusions": ["No merge or release"],
  "steps": [
    {"id":"export","title":"Fix CSV export","skill":"debug",
     "writes":["src/export.py","tests/test_export.py"],"checks":["regression"]},
    {"id":"guide","title":"Update the API guide","skill":"docs",
     "writes":["docs/export.md"],"outputs":["docs/export.md"],"checks":["links"]},
    {"id":"review","title":"Review clients against the implementation","skill":"review",
     "needs":["export","guide"],"writes":[],"inputs":["src","docs"],"checks":["compatibility"]}
  ],
  "integration_checks":["integration"],
  "base":"staging",
  "draft":true
}
```

```sh
honey run start --plan ../export-plan.json --workers 2
honey run next --json
honey run dispatch --worker developer --worker writer --run-id "$RUN_ID" --revision "$REVISION" --json
```

Use the actual revision from `next`. `ready` lists individually eligible steps. `batch` is a compatible subset. `dispatch` assigns up to that many named workers in one journal revision. A lost race changes nothing for the losing dispatcher. Hand each returned assignment to a permitted worker, or execute it inline. Assignments coordinate work in the same canonical workspace. Separate worktrees have distinct journals. Import their changes into the intended checkout and reverify there.

- `needs` names prerequisites. IDs are unique. Plans accept 1–32 user steps and reject cycles. `integrate` and `deliver` are reserved.
- Use literal relative paths. `writes` defaults to the entire workspace. An empty write list with no inputs means read the whole workspace. `outputs` names required regular files. Overlapping writers and readers wait. Two readers can run together. Declare all shared inputs, including tests and configuration.
- Worker limits range from 1 to 8, with one by default. The scheduler coordinates cooperative writers. It cannot prevent an editor or outside process from changing files.
- Scoped checks hash declared inputs, writes and outputs. Directory scans use Git's tracked and non-ignored files. A scoped check refuses over 64 MiB. Integration includes HEAD, index and working tree. Large changed files past the snapshot budget use metadata. Ignored dependencies, external services and host permissions require separate checks.
- A write after verification makes affected evidence and downstream work stale. Disjoint scoped results can stay current. Session status and `next` inspect a fresh view. They never claim work or run a saved command.

## Interruptions and recovery

| Situation | Host action |
| --- | --- |
| A user asks for progress | Use `honey status` or `honey run handoff --json`. Preserve the goal, constraints and current permissions. |
| One worker is still busy | Respect its owner. Renew using `honey run renew --claim "$CLAIM"`. Default lease is 1,800 seconds. |
| A worker crashes | After expiry, inspect `next` and claim the stale step with a fresh token. Late results cannot satisfy it. |
| A test fails | Diagnose the failure. Use `honey run retry --step export --recovery fix-implementation` when appropriate, then claim again and recheck. |
| A dependency is unavailable | Use `honey run fail --claim "$CLAIM" --reason "Fixture unavailable"`. Continue independent steps. Retry after resolving the blocker. |
| The same check fails twice on unchanged inputs | Inspect the cause and change the inputs before retrying. Attempts are bounded by `--attempts`, default 3. At the limit, reconsider the plan and explicitly cancel it before starting a replacement. |
| Stop or hand over the entire run | `honey run pause` revokes claims. `honey run resume` requires fresh checks. `honey run cancel` retires the run. These cannot undo completed effects or stop an already running external command. |
| A previously verified file becomes unreadable or is replaced by a link | Inspect `honey run handoff` for the affected step. Restore its declared files and retry. You can still cancel the run without following the link. |

Honey schedules untouched work before stale rechecks. The default three attempts cover initial work and repairs. A refresh after an input change has a separate limit of 34 per step and a shared run limit of `max(8, n × (n + 1) / 2)` for n steps including system steps. Repeated input fingerprints stop a cycle. Failure and abandonment counts remain visible. A live lease can be renewed during a check, within the absolute 900-second verification deadline.

Honey keeps the exact output digest for evidence. For repeated failures it also compares a redacted signature that ignores common unittest and pytest summary timings. Logs over 20,000 bytes require an exact digest match. A matching signature is a clue for diagnosis. The original test output stays out of the journal.

## Confirm a pull request

Only `--base` or a plan's `base` requests a final `deliver` step. A draft must be explicitly selected. Honey remembers the original remote when available and binds the source branch during integration. Claim the step and first try `honey run deliver --claim "$DELIVERY_CLAIM"`. This checks the exact repository, source branch, committed head, base and draft state. It will never retarget an incompatible PR.

If the PR is absent, out of date or still unresolved, a successful inspection returns exit 1 and keeps the current claim. Inspect again without consuming a new attempt. After a lost write response, a pending record prevents another write until readback resolves the original destination. Follow `next` if an error blocked the step or the claim expired.

When a push and new PR are authorized, use `--publish` on an eligible delivery claim. It requires a clean, committed topic branch. The CLI records intent before writing and reads GitHub again before reporting success. After an ambiguous response, inspect the remote with another read-only delivery attempt before retrying a write. Use `retry` and a fresh claim when blocked. `finish` checks GitHub again. A verified PR proves neither CI success nor merge, release, installation or host activation. [Automatic delivery of RSI patches](rsi.md) has separate settings and stronger gates.

## What the next task learns

The local run file lives in `~/.honey/state/workflows/<workspace-hash>/run.json`. It retains the current run, at most 100 recent transitions, 80 procedure records and 60 completed outcomes. A new run replaces a completed or cancelled one. Save an immutable `honey task checkpoint --name NAME` when you need a longer-lived task contract.

- `--learning advisory` can recommend a previously successful check with a matching host, skill version, task scope, tests and project configuration. Only a limited set of commands can become suggestions. For example, `python3 tests/run.py -j 6 orchestration` remains eligible only while its runner and matching test files are available and unchanged. Matching recommendations expire after 90 days. A recorded recovery requires a failed check and a later success on changed inputs. The category of change comes from the worker. Honey cannot establish causality.
- `--learning shadow` counts eligible advice without showing it or training on the outcome. `--learning off` disables new procedure and outcome records. Use an isolated `HONEY_HOME` for experiments. Sessions with learning paused or held out suppress run learning.
- `honey run lessons --json` shows exposure, use, verification and failure counts. `honey run feedback --lesson ID --outcome helpful` records feedback. `harmful` or `reverted` retires the advice. `honey run forget --lesson ID` removes it. A later independent successful run can learn the same check again.
- For a confirmed correction after completion, find the run with `honey run lessons`. Use `honey run feedback --run-id ID --outcome corrected`, `reopened` or `reverted`. Honey excludes that run from worker recommendations and retires advice whose latest verification came from it. This records the report without guessing which check was at fault or changing source files.
- The scheduler may narrow a batch after at least three single-worker and three parallel completions of a matching workflow on the same host. It considers rework, first-pass rate and median duration. This is local observational advice, subject to selection bias. It can never increase the requested worker limit.

[Matched evaluation](development.md) measures first-handoff outcomes separately. Observed improvements in scripted fixtures require live trials before making claims about an agent or model.
