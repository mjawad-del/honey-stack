# Local orchestration and learning

## Intent

Give a developer one durable goal across interruptions and workers. Coordinate the next action, require current evidence and make later work benefit from an earlier verified solution. The approved scope covers the orchestration and RSI review of 12 December 2026.

## Decisions

- Keep Python 3.9 compatibility, the standard library, existing hook entry points, local workspace locks and host authorization. No daemon, remote service, paid call or permission inferred from a prompt, checkpoint, saved command or learned lesson.
- A plan is a bounded directed acyclic graph. A workspace run owns a goal, constraints, delivery target, explicit steps, limits and a revision. A step owns dependencies, write scope, checks, attempts, a time-limited claim and typed evidence. Simultaneous writers must be disjoint. The host decides which agents and tools to use.
- The host can submit a structured plan or use a built-in workflow. A read-only next action explains what's ready, blocked, stale or done. Run verification accepts an explicit command from the caller and binds its observed exit to unchanged inputs and the latest attempt. Recorded text cannot execute a command or certify a result.
- Keep local effects separate from externally observable effects. Reconcile a delivery by repository, branch, head and base before retrying. After uncertain outcomes, inspect remote state. Never act on a saved approval. A PR targeting a different branch cannot satisfy delivery.
- Use project-scoped, versioned learning. Record safe details from verified work and successful recoveries. Distinguish user requests, eligible suggestions, observation gaps, use, and outcomes. A lesson may recommend checks or how to split work. Users can inspect or retire it. Limit new recommendations until they have evidence. Separate trials by host and intervention.
- Preserve the existing session and checkpoint interfaces. A question can interrupt active work without replacing it. On restart, revive only one eligible owner and recheck the outputs. Keep status fast, bounded and read-only.
- Repair the 20 audit counterexamples including incomplete CI, cross-project reflection, unearned proof, false demand, stale evidence, budget fallback and duplicate recovery. Avoid rewriting existing history. Measure historical impact locally.

## Builder check

The approved audit supplies the product decisions and acceptance cases. Storage format, CLI details, tests and decomposition are implementation decisions. Ordinary questions and one-step tasks remain lightweight. Installation, release, paid comparisons and changes to a user's local settings are outside this source change.
