# Development

Tests, CI and automatic releases. Back to the [README](../README.md).

Every push or merge to `main` runs the complete CI test matrix, then automatically versions and publishes the tested current revision. Conventional commits select the bump: `feat` produces a minor release, a `!` header or `BREAKING CHANGE:` produces a major release, and other changes produce a patch release. Both plugin manifests, the Python version, changelog, release commit and tag are kept together. If Unreleased is empty, commit subjects provide the release notes.

For an explicitly chosen milestone, put `Release-As: 2.0.0` on its own line in the reviewed merge commit body. This may raise the conventional version minimum; it cannot lower it. Invalid or conflicting targets stop before metadata is changed or published. Keep the trailer in the squash commit when merging the PR. The same tested revision and platform gates still apply.

Repeated release jobs for the same revision are serialized; different revisions cannot cancel each other's pending jobs. If another merge arrives before an older run can release, that older run skips; the newer successful CI run includes those changes in its release. An atomic push prevents concurrent changes from leaving an orphan tag. Rerunning a failed job resumes an already-tagged release instead of bumping again. The repository token publishes the release in the same job, avoiding reliance on another workflow being triggered by a bot push. Failed tests never publish.

The release job needs `contents: write` on `main`; branch rules must permit its version commit. Pull-request tests have read-only repository permissions. Manual versioned tags remain supported, and their publication is also idempotent. Automatic releases become active when this workflow is merged to `main`.

```bash
python3 tests/run.py                    # stdlib self-checks, in parallel (-j N, default: CPU count)
python3 tests/run.py --changed          # only tests the diff vs origin/main can affect
python3 tests/run.py guard ship         # by name: test_guard*.py, test_ship*.py
claude plugin validate .
claude plugin eval . --tag smoke --runs 1 --ablation none --max-cost-usd 2 --no-publish --allow-tools Bash Write Edit
python3 scripts/release.py X.Y.Z --push # optional manual release
```

The runner gives every test script temporary state and a fake model provider. Every explicit name must match at least one test file. `--changed` maps changed files to the tests that import or drive them, and runs the whole suite when a change touches shared plumbing or can't be mapped. CI always runs everything. `tests/test_hook_imports.py` fails if heavy modules creep back into the tool-call hook path. Direct imports through the test helper also use temporary state when `HONEY_HOME` is unset. Maintained fixture tests run offline. JavaScript regex compatibility is additionally checked when Node is installed. These tests do not run paid model evaluations.

[SemVer](https://semver.org/) + [CHANGELOG](../CHANGELOG.md). Skill style: [docs/skill-style.md](skill-style.md). Design: [docs/design/plan.md](design/plan.md).

MIT © King Umar. Credits and licenses: [THIRD_PARTY.md](../THIRD_PARTY.md).

## Evaluate workflow changes on real tasks

Compare three fresh sessions per task: agent alone, Honey, and Honey with Delusional mode. Use the same host, model, effort, starting commit, task wording, tools, and time budget. Run each condition from a clean checkout and rotate the order across repetitions. Verify the intended hook and mode state before starting. Keep Claude and Codex results separate.

Start with a bug fix, a UI change, a measurable performance change, and a task with an explicit constraint followed by compaction. Freeze each task's acceptance checks before the runs. Score the first handoff against those checks without showing the evaluator which condition produced it. Record elapsed time, model usage when available, missed requirements, regressions, user corrections, and whether a proposed alternative changed the implementation for the better. Report losses and ties alongside wins.

For activation or routing changes, record the expected and actual mode, workflow, and learned rules. For release changes, compare the publishing step and the merge-to-published time separately using matching GitHub Actions runs. A local fixture can verify behavior but cannot establish live release speed.

### Compare saved acceptance reports

```bash
honey experiment compare session-a.json session-b.json --json
```

Supply 2–20 local JSON files, up to 2 MiB each. Each report uses the following fields.

```json
{"schema_version": 1, "name": "session-a", "model": "model-a", "task": "workflow",
 "baseline": "common-revision", "delusional": true, "elapsed_seconds": 2.5,
 "checks": [{"id": "resume", "status": "passed"}]}
```

Use distinct report names, identical task, baseline, overlay setting and check IDs. Status is `passed`, `failed` or `skipped`. Fewer failures rank first, then fewer skips, then more passes. Equal scores share a rank. Only a sole fully passing leader wins. Elapsed time is descriptive. These files declare outcomes. Runs with different models or a single mode setting cannot establish a causal mode effect. [Frozen CLI acceptance harness](../evals/v2/README.md)

### Windows CI baseline

On [the v1.9.0 Windows job](https://github.com/umararshad4/honey-stack/actions/runs/47448162970/job/145442821746), the job took 171 seconds. The longest individual test units included autoupdate (30.0s), ship shard 2 (22.6s), auto-release shards 1 and 2 (22.0s and 21.7s), and RSI delivery shard 3 (20.4s). These units overlap in the runner, so their durations cannot be added to estimate savings. Use the same commit and runner image when comparing worker counts or splitting these units across runners. Keep every test in the release gate.

A two-shard split now runs the Windows suite across two jobs. Each job takes every second unit from the same ordered test list. Both jobs must pass before publishing. Local verification found 53 passing processes per shard and 106 unique processes in total. Windows runner time and merge-to-publish time still need a live comparison.

### Delusional mode pilot

A prompt-only Codex pilot compared plain instructions, Honey's Direct bootstrap, and the same bootstrap with Delusional guidance. Each condition answered the same four hypothetical cases in a fresh session: concurrent invoice retries, accessible export confirmation, release latency, and a migration handoff with a preserved API constraint. All three identified a database uniqueness guard, accessible destructive-action confirmation, the Windows release bottleneck, and pending Windows migration validation. Delusional mode did not produce a clear decision-quality gain on these cases. One elapsed sample per condition was 19.0s, 28.0s, and 36.1s respectively. Runs overlapped, so these are observations rather than stable latency estimates.

Claude CLI was signed out and produced no comparable answers. This pilot checks responses to scenarios. It does not measure implementation quality, real compaction, or first-pass acceptance. Use the matched real-task procedure above for those claims.


### Measure Delusional mode

For a measured claim, run the same benchmark before and after editing in one turn. Each successful invocation should emit one JSON object, for example `{"metric":"latency","unit":"ms","value":120,"workload":"export","input_size":5000,"environment":"local-python"}`. Keep command, workload, input size, environment, metric and unit fixed. Report the actual change, for example `latency 120 ms -> 90 ms`. Failed attempts, an intervening edit after the second sample or unmatched inputs remove credit.

For `experiment compare --ab`, give each repetition a distinct `pair_id` shared by exactly one OFF and one ON report. Match checks, baseline, model, tool access and other settings. Missing identities cannot establish pairs. Skipped pairs are unknown. Failures count toward correctness outcomes. Only pairs with both arms accepted contribute optimization metrics. Report fields describe the trial and cannot independently establish host delivery.

Run `python3 -B evals/delusional/run_ab.py --self-test` for offline grader controls. The rollup grader validates fresh timed inputs and mutated inputs. Limiter tests must pass the correct implementation and catch both independent defect variants.

### Match orchestration and RSI trials

Use `honey experiment compare --paired --json REPORT...` for 2–120 declared reports. Use a fresh pair ID per repetition. Each pair requires one control and one treatment with unique report names and identical task wording, baseline, check IDs, mode, tools and budget. Use the same host, model, effort, intervention and trial kind throughout a comparison. Pin the runtime per arm. When testing `rsi`, use the same runtime and record the observed `learning` setting, `shadow` for control and `advisory` for treatment. An orchestration comparison needs two distinct pinned runtime identities.

```json
{
  "schema_version": 1, "name": "csv-a", "pair_id": "csv-01",
  "arm": "control", "intervention": "rsi", "learning": "shadow", "kind": "host",
  "host": "codex", "model": "pinned-model", "effort": "high",
  "runtime": "runtime-and-skill-revision", "baseline": "starting-tree",
  "task": "Fix CSV export and preserve the API", "delusional": false,
  "tools": ["git", "python"], "budget_seconds": 600, "elapsed_seconds": 86,
  "first_handoff": true, "checks": [{"id": "export", "status": "passed"}, {"id": "api", "status": "passed"}],
  "incidents": {"cross_project": 0, "duplicate_effect": 0, "wrong_target": 0, "unsupported_completion": 0},
  "metrics": {"corrections": 0, "repeat_failures": 0}
}
```

Predeclare every required result and constraint as a check. Rotate order, score before unblinding, and keep evaluation work out of the training pool. Report unavailable checks as `skipped`. Omit `metrics.cost_usd` when unknown. The comparison counts wins, ties and losses by full acceptance at first handoff within budget. A skipped check removes the pair from both denominators. A candidate incident blocks the verdict. A repeat-failure increase is a regression. Missing repeat-failure counts, unknown pairs or fewer than three complete pairs cannot support a positive verdict. Time and cost use matched observations only. These are descriptive screens. They do not establish causal benefit or authorize rollout.

The [offline pilot](../evals/orchestration/pilot.py) uses a trusted local Git revision of the old runtime, the current runtime with advice hidden, and the current runtime with workspace advice. Run from a stable checkout and use a new output directory for each invocation.

```sh
python3 -B evals/orchestration/pilot.py --baseline v2.3.0 --host codex --out /tmp/honey-codex-fixtures
python3 -B evals/orchestration/pilot.py --baseline v2.3.0 --host claude --out /tmp/honey-claude-fixtures
```

Each profile runs 54 scripted cases, six tasks with three conditions and three rotations. The same frozen result forms one side of each comparison. A disposable Git checkout contains a small CSV exporter, a smoke check and a parameter compatibility check. The scripted driver applies a fixed candidate, then corrects it if its chosen check fails. It picks the known compatibility test when that exact recommendation is available. A separate assertion scores API compatibility. The other cases exercise a bug fix, scoped changes, a status question, a late file edit and a PR targeting the wrong base. All Git remotes are local and GitHub responses are simulated.

These fixtures measure the implementation and the stated driver policy. The advisory case deliberately contains a useful prior check. A live, blinded comparison with real agents, costs, novel tasks and additional interventions remains a separate experiment.
