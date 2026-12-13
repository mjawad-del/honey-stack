# Task scope and evidence

How honey records what a task may touch and which checks prove it. Back to the [README](../README.md).

Hooks record the current request, inspection or execution mode, workspace, targets, constraints and required checks. “Continue” keeps a request for advice in inspection mode. A side question such as “Am I using persistent mode right” or “All the changes I asked done?” leaves the goal, limits and outstanding checks in place. A clear instruction such as “Implement all of them” can start execution. A bare “yes” can confirm a proposed action such as “Can you fix the parser?” but supplies no new permission. The user's instructions and host permissions still govern every action. Natural-language classification and command recognition are heuristics.

```bash
honey task status --json
honey task set --mode execute --operation code --cwd /actual/project --check tests --check lint
honey task verify --check tests --tool-call <actual-test-call-id>
honey task verify --check lint --tool-call <actual-lint-call-id>
```

Replace paths and call IDs with the actual values. Codex uses `CODEX_THREAD_ID`. Claude uses `--agent claude` with `CLAUDE_SESSION_ID`. Pass `--session ID` to select an explicit session. Bind the project before running its checks. `task set` records the selected mode and starts a new bounded contract; it does not decide whether the user authorized an action. A stale inspection record must not prevent carrying out an authorized edit.

Learned guard warnings are advisory, never permission denials. Claude receives the warning as hook context; Codex records it in Honey's event log without making a permission decision. Explicit learned block rules and the separate destructive-command guard retain their existing behavior. Neither task bookkeeping nor warnings override the user's scope or the host's permissions.

The default code check recognizes direct test and lint commands. Explicit checks link a fresh successful result. The agent still needs to assess whether the command proves the named requirement. Completion claims without evidence trigger one reminder per evidence cycle. Honest unresolved reports and inspection answers are allowed.

For repeated attempts of the same command, the latest observed start controls the result. A pending or failed rerun immediately withdraws earlier proof for that command. Independent named checks retain their own results. A late success cannot clear a newer failure. A check started before an edit or in a previous task cannot verify the new state.

If a host omits start events, Honey uses the first observed result for each call ID. A success with no call ID cannot clear a pending or failed attempt. Honey cannot reconstruct an order the host never reported.

An observed edit by a child sharing the session and checkout invalidates parent proof, including proof from the task runner. A child check cannot certify the parent. Changes confined to a separate Git worktree leave the parent’s evidence intact. When the host cannot expose edits, run the integration check in the final checkout with `honey task run --check NAME -- COMMAND`. The runner checks a Git snapshot before and after the command and again when reporting proof. A failed wrapper or an observed source edit invalidates that proof even if the original bytes are restored.

For `--operation uninstall`, required checks are `application`, `helpers`, `startup` and `preserved-data`. Declare concrete targets with `--target`; `task verify --check application --absent /Applications/Example.app` measures and rechecks absence. `--present` checks existence. Helpers and startup require checks of their actual registrations, and preserved data requires an explicit check of what should remain. `--operation startup` requires its resulting registration to be checked.

Automatic classification distinguishes removing an application from editing its interface. “Remove the app logo” or “remove this button completely” uses ordinary verification; “uninstall VLC” or “remove Example.app” uses uninstall checks. Ambiguous targets still need an explicit task operation; classification does not establish permission to delete them.

Known shell/read/edit payloads, including `exec_command` with `cmd`, are normalized. JavaScript wrappers remain opaque unless the host delivers supported inner events. Missing hooks and unobserved external edits limit the evidence. `doctor` reports delivery and coverage without claiming runtime enforcement.

## Correct one requirement

Automatic intake keeps up to 1,500 redacted characters. A simple action list of two to nine items can become separate requirements. An explicit addition such as “Also fix JSON export” preserves the original task, clears descriptive approvals and adds a new required check. A fresh request gets a new task. A status question preserves pending work. Confirming a specific proposed action carries its restrictions forward. Inspect `requirements`, `scope_revision` and `missing_checks` in the handoff. If Honey marks `scope-incomplete`, recover the full request before continuing.

```sh
honey task handoff --json
honey task amend --task-id "$TASK_ID" --requirement ask-2 --revision 2 --request "Preserve JSON field order"
```

Use the actual task ID and revision from the handoff. Each correction increments both the task revision and that requirement's version. Other checks keep their original freshness rules. Explicit corrections are one line, up to 300 characters. When a [run](orchestration.md) is active, amend it separately with its own current run ID and revision. This separation prevents an old worker from accepting a new contract without review.

## Resume unfinished work

Native lifecycle hooks use this workflow automatically by default. Explicit imperative constraints are inferred from user prompts, bounded to 12 and redacted; quoted examples and fenced code are excluded. This is a heuristic, not complete natural-language understanding. The agent can use `--constraint` or `--clear-constraints` to correct the recorded scope. Overflow is reported instead of silently dropping another requirement.

Stop, compaction, interrupt and session end save validated task scope in `HONEY_HOME/state/workflows/<canonical-workspace-hash>/recovery.json`. Each workspace keeps up to eight recent session scopes, protecting active transfers during rollover. The session record also contains a redacted handoff. These rolling recovery saves do not change or replace immutable named checkpoints.

The startup hint and a new session’s “Continue” or “Resume” use the same eligibility check. The destination must have no current task and exactly one unfinished saved execution task must match the host and canonical workspace. A newer, active, paused or read-only source contract prevents loading an older save. Fresh requests, completed checks and ambiguous queues do not trigger recovery.

Honey transfers the task under a workspace lock. Only one destination gets the claim. It receives a new task ID and an increasing ownership generation. It must rerun every check and receives no old permissions, tool history or proof. A superseded session reports `recovery-ownership-lost` and cannot verify or overwrite that scope. A normal destination boundary saves the new owner’s scope for future recovery.

The recovery list keeps up to eight scopes per workspace. When an older scope rotates out, Honey keeps a hash of its ownership identity so that the original live session can still verify its work. It keeps up to 256 such hashes. A transferred owner gets no such exception. These hashes contain no task text or check results.

If saving the destination fails, Honey restores the original claim when it still owns the transfer. A crash before that rollback leaves a provisional claim. Once both the claim and the last observed destination activity are at least 15 minutes old, another eligible session can reclaim unfinished work. Honey retains validated targets and constraints added by that owner before the crash. Saving and recovery errors appear in automatic diagnostics without blocking the host.

Startup/new-task context surfaces status and missing checks. Report comparison runs at Stop over bounded conventional report directories (listed in the README). It never executes report contents or starts evaluations, and incomplete discovery produces no winner. Missing native events cannot perform these actions; read-only global bootstrap remains read-only and does not simulate them. Disable with `"automation": {"enabled": false}` in Honey configuration.

The commands below are optional explicit controls; an agent can run them for a named milestone, a corrected contract or an explicit handoff.

Run these commands from the project directory. Pass `--cwd PATH` to select it explicitly.

```bash
honey task set --session first --mode execute --operation code --target src --check tests \
  --constraint "Keep the public API" --constraint "Validate Windows separately"
honey task handoff --session first
honey task checkpoint --session first --name public-api
honey task checkpoints --session first
honey task resume --session second --name public-api --json
```

A task holds up to 12 redacted constraints of 1–300 characters. Honey includes them in compaction recall and in the handoff. Rebinding checks with `task set` preserves recorded constraints in the same workspace; passing `--constraint` replaces them and `--clear-constraints` removes them. Moving to another workspace carries none. Handoff JSON includes the workspace, targets, required checks, their current evidence status and verification limits.

Use `honey task set --mode execute --request "Release the parser" --check tests` to record an explicit task summary of 1–300 characters. Honey redacts it before saving. A new summary starts a fresh task and does not carry descriptive approvals from the prior scope.

An explicit task accepts at most 12 required checks and 20 targets. Exceeding either limit fails without changing the task; Honey never silently drops an explicitly declared obligation.

A checkpoint name starts with a lowercase letter and allows up to 39 more lowercase letters, digits or hyphens. Names are immutable within a canonical workspace. Checkpoints live under `HONEY_HOME/state/checkpoints` and contain bounded task scope. Honey refuses linked checkpoint files and directories and targets it cannot reproduce safely. Resume creates a fresh task in the destination session. Its required checks start missing. Rerun them before claiming completion.
