---
name: super-animation
description: "Add or refine MosAIQ-style elastic navigation, Liquid Glass overlays and animated data views in an existing web app."
disable-model-invocation: true
license: MIT
metadata:
  reviewed: "2026-12-13"
  sources: "Code & Chill sales-dashboard reel (selection timing); Glisse 1.0.2 Combobox (spring parameters); original workspace implementation"
---

# Super Animation

Use the MosAIQ portal for layout and color and the sales-dashboard reel for movement. Keep the product's branding, vocabulary and workflows. For a focused refinement, treat the control the user likes as the reference. Compare its movement before tuning duration.

## Choose the surface

- **Existing app.** Trace one real journey through the requested scope. Locate the persistent shell, route or selection owner, shared primitives and theme. Capture the starting desktop and narrow layouts. Map [MosAIQ visual roles](references/mosaiq.md) onto the host tokens, using the PM portal as the fallback.
- **One interaction.** Change its shared owner and the affected callers. Keep routing, focus, permissions, scroll, drafts and data updates independent of animation completion. Preserve the target's existing conventions for reselecting a route.
- **HTML preview.** Open or copy the [offline demo](assets/workspace-demo.html). **Replay demo** shows the dashboard sequence. **Components → Catalogue** links to 30 working patterns. The [component guide](references/components.md) maps each pattern to its URL fragment and interaction contract. Use real data and actions when integrating a pattern into a product.

## Match the motion

| Surface | What to carry over |
| --- | --- |
| Tabs and sidebar | Use one [elastic indicator](assets/elastic-indicator.mjs) per persistent group. For vertical navigation, swap the axes of the [tab motion](references/motion.md#signature-selection-indicator). Match the leading edge, trailing edge and bend on short moves, long jumps and reversals. |
| Collapsing sidebar | Keep the icons mounted, fade labels with the rail and keep the selected fill aligned while the width changes. Follow the [disclosure and tooltip pattern](references/motion.md#hide-and-show-the-sidebar). |
| Selects, menus, popovers and dialogs | Apply the [TransPeak opening](references/motion.md#anchored-surfaces) at the invoker. Support an early close and a second open. Keep drawers on their side-entry transition. |
| Theming | Use [Light, Dark and Liquid Glass](references/motion.md#appearance-switch) when switchable appearance is requested. Preserve chart and status meanings. |
| Lists, charts and totals | Follow the [content sequence](references/motion.md#content-sequence) for deliberate changes of view. Keep typing, polling and repeated keyboard input immediate. |

Prefer the host's motion primitives where they can reproduce the result. Mount each controller once and dispose of listeners, observers and pending frames on teardown.

## Verify the result

Exercise the normal entry point, keyboard focus, back/forward, a narrow viewport and reduced motion. Interrupt a transition with another action. Sample intermediate positions or record motion, then check the final selection and data. For stutter, inspect layout and paint on the affected dense view. Report the tested browsers and any gaps.

For changes to this skill, keep the standalone demo in sync with its assets and run the [motion checks](references/motion.md#check-the-offline-demo).
