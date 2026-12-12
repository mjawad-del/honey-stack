# Local orchestration plan

**Goal** Finish a multi-step task once, verify the exact output and use that evidence on the next similar task.
**Design** [Local orchestration](../design/orchestration.md)
**Approach** HOLD the approved scope. Fixing only the old checks would leave coordination up to the agent. A hosted scheduler adds a service and permission boundary. Use the existing local Python runtime with a versioned run, short critical sections, explicit host calls and no new dependencies.

## Global constraints

Support Python 3.9+, POSIX and Windows. No untrusted execution from stored data. Keep hooks advisory, lazy and fast. Use temporary test homes, fake providers and simulated delivery. Preserve local settings, ledger history and ordinary small requests. Host permissions always win.

## What already exists

Task scope, automatic recovery, source snapshots, proposal storage, the coach, shipping helper and experiment comparisons supply the existing seams. Reuse their checks and locks. Avoid a second daemon or queue.

## File map and parallel lanes

| Step | Modules and responsibility | Depends on |
| --- | --- | --- |
| A | tasks, intent, recall, automatic, verification and dispatch own session intent, claim and proof | Independent |
| B | RSI digest, reflect, curate, instructions and guards own isolation, lifecycle and attribution | Independent |
| C | RSI coach, improve, patch, review, autonomy and publish own demand, versioning, reporting and bounded queue work | Independent |
| D | ship, RSI delivery and CI own correct targets and complete checks | Independent |
| E | run CLI, local journal, scheduler, status and routing own orchestration | A and D for integration |
| F | run learning and experiment own outcome feedback, trials and reversible advice | B, C and E for integration |
| G | README, workflow guidance, end-to-end checks and combined review | A through F |

## Work and verification

- [x] A. Drive status, continuation, quoted example, two racing resumes, old successes and late child edits through session tests. Keep the latest attempt and one owner. Verify with `python3 tests/run.py task_evidence automatic_workflow compaction_recall verification_runner intent` and new cases.
- [x] B. Exercise incremental identity, cross-scope writes, wrong host, forgotten advice, real evidence, fallback and incremental scans. Verify with `python3 tests/run.py rsi_enforcer rsi_tiers rsi_budgets learning rule_injection` and new cases.
- [x] C. Exercise near-miss shipping requests, duplicate proposals, scorecard rollover, holdout and bounds. Verify with `python3 tests/run.py rsi_coach rsi_drafting rsi_autonomy rsi_evaluation patch_evidence` and new cases.
- [x] D. Simulate wrong base, unobserved publication, partial or unrelated checks and a valid matrix. Verify with `python3 tests/run.py ship rsi_delivery auto_release`.
- [x] E. Implement `honey run` with a scoped plan, claims, evidence, dependency invalidation, crash recovery and read-only next action. Verify with `python3 tests/run.py orchestration`.
- [x] F. Exercise scoped transfer, failed vs successful procedures, reversible guidance, adaptive parallelism and frozen pairs. Verify with `python3 tests/run.py orchestration experiment`.
- [x] G. Use the real CLI and isolated state from request through recovery and verified delivery. Rerun audit, `python3 tests/run.py`, Python 3.9, v2 acceptance, hardening and release consistency. Check every item before reporting.

## Review focus and failure modes

| Path | Failure | Expected observable result and test |
| --- | --- | --- |
| Plan or journal | Missing, corrupt, cyclic or cross-workspace | CLI fails without clobbering a run |
| Workers | Retry, crash, competing claims, old result | Single valid owner, stale result refused, recovery test |
| Verification | Shared edit or failed rerun | Block downstream steps until current checks pass |
| Delivery | Unknown PR or incomplete workflow | Reconcile before retry, withhold success |
| Learning | Missing project, obsolete evidence or ambiguous labels | Quarantine or report uncertainty, no automatic promotion |

## Not in scope

Installation, release, changes to live settings, paid experiments and external writes require separate authorization. No change to existing hook command strings or user-owned instructions.
