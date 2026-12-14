---
name: super-animation
description: "Revamp an existing app’s UI/UX with a light theme and smooth, precise motion, or refine a specific interaction."
disable-model-invocation: true
license: MIT
metadata:
  reviewed: "2026-12-15"
  sources: "Code & Chill sales-dashboard reel (selection timing); Glisse 1.0.2 Combobox (spring parameters); original workspace implementation"
---

# Super Animation

**“Revamp this” means implement a full UI/UX pass on the requested page, flow or app.** Use the [workspace demo](assets/workspace-demo.html) in **Light** as the reference for layout, controls and motion. Keep the product's branding, language, real data and workflows.

**Revamps default to Light.** Use a pale canvas, opaque white surfaces and overlays, crisp type, quiet borders and clear selection states from first paint. Use Dark or Liquid Glass only when the user explicitly requests that appearance. Add a theme switcher only on request. Honor existing saved choices.

## Choose the surface

- **Revamp.** Walk a real task on desktop and mobile. Capture the starting layouts and identify what slows the user down. Map [MosAIQ visual roles](references/mosaiq.md) to shared tokens. Refine the shell, hierarchy, spacing, alignment and navigation, then carry the same treatment through controls, tables, overlays and loading, empty and error states. Keep the primary action easy to find and usable at narrow widths.
- **One interaction.** Keep the surrounding design and theme intact. Compare the reference control's movement before tuning its shared owner and affected callers.
- **HTML preview.** Open or copy the [offline demo](assets/workspace-demo.html). **Replay demo** shows the dashboard sequence. **Components → Catalogue** links to 30 working patterns. The [component guide](references/components.md) maps each pattern to its URL fragment and interaction contract. Use real data and actions when integrating a pattern into a product.

## Match the motion

| Surface | What to carry over |
| --- | --- |
| Tabs and sidebar | Use one [elastic indicator](assets/elastic-indicator.mjs) per persistent group. For vertical navigation, swap the axes of the [tab motion](references/motion.md#signature-selection-indicator). Match the leading edge, trailing edge and bend on short moves, long jumps and reversals. |
| Collapsing sidebar | Keep the icons mounted, fade labels with the rail and keep the selected fill aligned while the width changes. Follow the [disclosure and tooltip pattern](references/motion.md#hide-and-show-the-sidebar). |
| Selects, menus, popovers and dialogs | Apply the [TransPeak opening](references/motion.md#anchored-surfaces) at the invoker. Support an early close and a second open. Keep drawers on their side-entry transition. |
| Requested theme changes | Follow the [appearance guide](references/motion.md#appearance-switch) for the requested modes. Preserve chart and status meanings. |
| Lists, charts and totals | Follow the [content sequence](references/motion.md#content-sequence) for deliberate changes of view. Keep typing, polling and repeated keyboard input immediate. |

Keep routing, focus, permissions, scroll, drafts and data updates independent of animation completion. Respect route reselection. Use the host's motion primitives where they match the reference. Retarget interrupted motion from the visible frame and settle immediately under reduced motion. Mount each controller once and dispose of listeners, observers and pending frames on teardown.

## Verify the result

Compare the same task before and after at desktop and phone widths. Check first paint, menu surfaces, long labels, keyboard focus, back/forward and reduced motion. Match the demo at the start, middle and end of each changed transition, then reverse it rapidly. Check for jumps, input lag or layout shifts and confirm the final selection and data. Inspect a live trace on a dense view before claiming smooth frame delivery. Report the tested browsers and any gaps.

For changes to this skill, keep the standalone demo in sync with its assets and run the [motion checks](references/motion.md#check-the-offline-demo).
