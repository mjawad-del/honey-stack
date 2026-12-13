# Honey workflow reliability

**Goal.** Keep every requested outcome visible from intake through handoff, verification, delivery and advice.
**Design.** The December 13 audit covered task intake, orchestration, evidence, feedback and learning in Honey 2.4.
**Approach.** Reuse the task, workspace journal and existing CLI. Increasing retry limits leaves wrong evidence intact. A separate coordinator adds a service without solving lost scope. Instead, give requirements bounded identities and make each boundary check its own inputs.

## Constraints and review focus

Keep local Python 3.9+ and stdlib, explicit host authority, bounded redacted records, independent worktrees and final combined checks. No automatic publication, installation, trust changes or paid trials. Old records must be readable or produce an actionable refusal. Treat missing, partial, superseded and conflicting evidence as unknown.
Track additions after success, a stale caller after replacement, a check running during a lease renewal, a withdrawn preference, and a comparison with incomplete pairs.

## File map and parallel lanes

Each lane starts with a failing case and ends with its own focused test. The coordinator checks the combined workspace.

| Lane | Files and public behavior | Depends on | Verification |
|---|---|---|---|
| Requirements | tasks, intent, recall, scope, automatic, checkpoints, run, runbook, run_scope, run_delivery, status. Preserve additions, confirmations and constraints. Revalidate origin and workspace before completion. | Existing CLI | python3 tests/run.py requirement_tracking task_evidence automatic_workflow v2_integration |
| Scheduler | scheduler, run_records. Bound refreshes separately, preserve conflict checks and explain next action. | Journal validation integrated in requirements | python3 tests/run.py adaptive_schedule orchestration |
| Evidence | verification, run_checks, check_quality. Count real tests, track modes and renewals, reject empty checks. | Evidence fields validated in run_records | python3 tests/run.py evidence_quality |
| Learning | paths, RSI curate, digest, text, procedures and reflection schema. Check project, polarity, exposure and recovery lineage. | Same journal validation | python3 tests/run.py learning_boundaries |
| Mode | modes, dispatch, receipt. Protect vetoes and require matched measurements. | Existing hook interfaces | python3 tests/run.py mode_boundaries |
| Grading | experiment, trials, evals/delusional. Compare eligible matched results and check independent outputs. | Offline fixtures | python3 tests/run.py grading_integrity |
| Feedback | RSI observe, coach and proposal review. Distinguish response attribution, capture coverage and actionable local proposals. | Existing events | python3 tests/run.py attribution_quality |

## Release checks

- [x] Intake and revision handling protect a pending task through a question, append and changed restriction.
- [x] Scheduling, ownership, proof and resumption hold under independent CLI processes.
- [x] Learning, reporting and experimental grading pass negative cases, with no new automatic publishing.
- [x] Rerun the frozen audit checks, existing acceptance suites, offline pilot and full repository tests on both local Python versions.
- [x] Review every changed contract and update user guidance.

## Verification record

The unchanged candidate probe ran from a temporary directory outside Git to keep its throwaway project separate from this checkout. It checks 19 specific cases. Six passed on the starting checkout and all 19 passed after the fixes. The 60 dialogue examples are part of this probe. They do not measure general conversation accuracy.

| Scenario | Regression coverage |
| --- | --- |
| CSV passed before JSON was added | `test_requirement_tracking.py` checks closure, retained CSV evidence and a fresh combined check. |
| A correction reaches a replacement task | Both task and run amendments check identity and revision. The previous caller is refused. |
| A worker returns late | `test_orchestration.py` holds a real check open until another owner pauses it. The result is discarded. |
| A publication becomes ambiguous before the request changes | A disposable Git remote and fake GitHub CLI exercise readback without republishing or granting credit. |
| A command exits successfully with no usable tests | `test_evidence_quality.py` covers unexecuted modules, all-skipped suites and masked failures. |
| Learning changes direction | Contradictions, independent expiry, retractions, host attribution and holdout boundaries have negative controls. |
| A model benchmark rewards a wrong result | The offline grader checks changed inputs, wrong implementations, runtime parity and incomplete pairs. |

For local reproduction use `python3 tests/run.py -j 5` and the offline pilot commands in [development](../development.md). An offline host profile is a scripted client. These checks establish no live hook delivery, model performance or remote publication.
