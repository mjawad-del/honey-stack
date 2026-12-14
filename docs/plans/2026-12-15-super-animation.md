# Super Animation revamp defaults

**Goal** — Make “revamp this” with Super Animation cover the requested UI and UX with smooth motion and a solid Light theme.

**Approach** — HOLD. Reuse the MosAIQ visual roles, existing motion controllers and the demo's three palettes. Keep invocation explicit and preserve focused requests. No new animation library, implicit routing or site-wide theme switch.

**Design** — The existing workspace demo in Light.

## File map and checks

- [x] Update `skills/super-animation/SKILL.md`, its Codex prompt, the Honey router, `docs/skills.md` and the motion and component guides. Compare fresh responses to `evals/workflow-super-animation/prompt.md` before and after. Check that a broad revamp covers layout, interaction and motion, while a single-control request keeps its scope.
- [x] Update `assets/appearance.mjs`, the matching inline code in `assets/workspace-demo.html` and the shared styles under `skills/super-animation`. Exercise `scripts/check-motion.mjs` in Chrome and WebKit. Confirm Light at first paint with absent, invalid or unavailable storage, opaque controls and explicit Dark and Glass selections that survive reload when storage works.
- [x] Run `python3 tests/run.py` and `git diff --check`. Review the skill and demo together for unintended theme changes or lost motion.
