# Reel choreography

Visual reference: [Code & Chill’s original reel](https://www.facebook.com/reel/2145169269531591/). Its roughly 5.5 seconds are a recording of several interactions. Every transition in the product should respond to the real route, tab or data change.

## Signature selection indicator

The on-screen TypeScript shows three simultaneous edge tweens. These timings are transcribed from the reel. GSAP’s power3 curves are quartic. Keep these values as the starting point for fidelity.

| Part of the highlight | Duration | GSAP ease |
| --- | ---: | --- |
| Forward-facing edge | 360 ms | power3.out |
| Trailing edge | 550 ms | power3.inOut |
| Both perpendicular edges | 450 ms | power3.inOut |

Place one decorative layer behind real links or tabs in a persistent positioned group. Clip it to a rounded rectangle. On a downward move the bottom edge leads and the top catches up. Reverse the roles going up. In a horizontal group, use left and right in physical screen coordinates so RTL and variable-width tabs follow the measured destination. On interruption, start from the rectangle currently on screen. Snap the first selection, layout changes and reduced-motion updates into position. Keep focus, routing and tab activation synchronous.

### Native asset integration

Use one controller per independently selected group. The host is the positioned inner content wrapper, with measured rectangular bounds. Keep scrolling on an outer viewport. Set the empty overlay to absolute inset zero, pointer-events none, aria-hidden true and initially hidden. Give it the selected fill and put labels and focus rings above it. Maintain the normal active CSS until enhancement mounts, and restore it on teardown. When the pill crosses other labels, preserve legibility throughout the pass. For a high-contrast black/white rail, a clipped contrasting text layer or an isolated difference-blend treatment for monochrome labels can achieve this. Keep a single accessible name per real control.

```js
import { createElasticIndicator } from "./elastic-indicator.mjs";

const indicator = createElasticIndicator(navContent, overlay, { radius: 18, liquid: true, wrap: true });
indicator.select(currentElement);
const layout = new ResizeObserver(indicator.refresh);
layout.observe(navContent);

// After each committed selection, pass the real item or null for an unmatched route.
function onSelection(item) {
  indicator.select(item);
}

function dispose() {
  layout.disconnect();
  indicator.destroy();
}
```

Share the same curve, duration and bend calculation with the tab strip. Use `{liquid:true, radius:15}` for tabs. The `liquid` flag controls the bend of the moving shape. In Light the fill stays solid. On a vertical sidebar, exchange the travel and bend axes. A long move stretches between both rows. Preserve the visible shape on reversal. The `wrap` option lets the fill track a changing rail width while its vertical edges keep their own clock.

Observe each group separately. Refresh after font loading, reorder or revealing a hidden group. For virtual lists, select mounted items. If a route change resets scrolling, reset the old view before inserting a dense table. Keep an already selected panel mounted when activation has no other effect.

## Liquid Glass treatment (explicit request only)

Use [liquid-glass.css](../assets/liquid-glass.css) after the host component styles for the filled glass treatment. For the macOS-inspired glass palette, load [appearance.css](../assets/appearance.css) next and set `data-appearance="glass"` on the document root. For a Mac-style graphite appearance, use a smoked translucent sidebar, a silver selection capsule and a frosted white toolbar. Use neutral graphite for actions and progress. Give floating panels a white rim and a soft shadow. Give sidebar icons sage strokes in Light, mint in Dark and silver in Liquid Glass. Use a brighter stroke for the active, hovered or keyboard-focused row, with difference blending against the traveling capsule. Use the mode’s control ink for toolbar icons on solid backgrounds. Keep brand accents local to the mark. Keep dense content opaque and preserve semantic colors for warnings and status. The 360/550/450 ms edge timings above apply to sidebar rows, tabs and menus. The glass silhouette and overlay timings are extensions designed for this skill.

Place `.sa-glass-track.sa-sidebar-wrap` inside `.sa-glass-rail`. Use `.sa-light-track` for the tab strip. The filled outline pulls inward on the sides during vertical travel and on the top and bottom during horizontal travel. The flat inset painter is available with `liquid:false`.

## Anchored surfaces

- Keep overlays opaque in Light. The bundled spring uses `sa-glass-surface` as a motion hook in every theme. Load [component-motion.css](../assets/component-motion.css), [liquid-glass.css](../assets/liquid-glass.css) and [appearance.css](../assets/appearance.css) in that order. Set `data-appearance="light"` on the root before first paint and map `--surface`, `--ink`, `--rule` and `--rail` to the host palette. See [Appearance switch](#appearance-switch) for requested alternatives.
- Add `sa-glass-surface` to native popovers, calendar pickers, dialogs and drawers. Combine with `sa-modal` or `sa-drawer` on the respective dialog. Use `anchorPopover(trigger,panel)` for positioning and `showGlassDialog(dialog,invoker)` from [anchored-popover.mjs](../assets/anchored-popover.mjs) for trigger-relative modal expansion. Focus and activation follow native state immediately. CSS discrete transitions keep the closed surface visible during its exit where supported. Call `bindGlassExits(root)` once on mount and run its returned cleanup on teardown. Engines without discrete top-layer transitions release the controls immediately and animate a decorative, inert glass outline for 150 ms.
- Use the **TransPeak dropdown opening** for selects, action menus, popovers and modals. The opening models the Glisse 1.0.2 Combobox spring. Its critically damped spring has stiffness 1296, damping 72 and initial velocity 8. At time t in seconds its progress is `p = 1 − (1 + 28t) exp(−36t)`. Scale the surface and content together from 0.5 to 1. Surface opacity reaches full at p=0.5. Text fades in between p=0.2 and 0.8 and sharpens from 4 px blur. The standalone asset samples the curve every 8 ms and finishes at 400 ms.
- Keep the computed `--sa-origin-x` and `--sa-origin-y` after clamping or flipping. A narrow button and a wide panel have different centers. The surface should grow from the button-facing edge, 6 px away. Reserve backdrop dimming for modal interactions.
- If dismissal interrupts the opening, fold the visible size and opacity. On browsers that retain the panel in the top layer during exit, a quick second open resumes the visible frame. Under reduced motion, settle immediately.
- Mount [the spring and optional select adapter](../assets/transpeak-opening.mjs) once at the app shell. Register the fallback exit first so it can read the visible shape before the spring is cancelled. Bind each static anchor for its own mounted lifetime.

```js
import { anchorPopover, bindGlassExits } from "./anchored-popover.mjs";
import { bindTransPeakOpenings, bindTransPeakSelects } from "./transpeak-opening.mjs";

const removeExits = bindGlassExits(document);
const removeOpenings = bindTransPeakOpenings(document);
const removeSelects = bindTransPeakSelects(document, anchorPopover);

function disposeOverlays() {
  removeSelects();
  removeOpenings();
  removeExits();
}
```

- For action menus, place the indicator in a positioned `sa-menu-track`, drive it on `focusin` and pointer hover, and release its controller on unmount. Keep the existing menu keyboard contract. The select enhancement uses a positioned listbox and retains the native field for value, labels, validation and form submission. A native picker remains the fallback when the enhancement is unavailable.
- Exercise a mid-flight reversal, resize, month picker, menu → modal handoff, Escape and outside dismissal. Under reduced motion, settle selections and overlays immediately. Under reduced transparency use opaque material, and in forced colors expose an outline for the active control.

## Hide and show the sidebar

Place a native button in the persistent toolbar, outside the sidebar. Give it `sa-rail-toggle`, `aria-controls` pointing at the rail slot, and an initial `aria-expanded`. Wrap the entire sidebar, including its brand and footer, in `.sa-rail-slot > .sa-rail-clip`. Load [sidebar-disclosure.css](../assets/sidebar-disclosure.css) and call `bindSidebarDisclosure(button, slot)` from [sidebar-disclosure.mjs](../assets/sidebar-disclosure.mjs). Run the returned cleanup on unmount.

Set the desktop shell columns to `auto minmax(0, 1fr)` and set `--sa-rail-width` per breakpoint. Collapse to a 70 px icon rail on desktop and a compact icon strip on phones. Keep the same focusable navigation controls and their accessible names in both layouts. Use `data-compact` to shrink the label column and fade it before clipping. Keep the same alignment in both states. Centering icons in a still-wide row on the first frame produces a sideways jump. Keep the navigation's vertical padding and row heights stable throughout a desktop fold. Give each navigation control an `aria-label` and omit duplicate native titles. The shared tooltip appears outside the clipped sidebar on pointer hover or keyboard focus, stays within the viewport and dismisses with Escape. Keep the current route and form values mounted. Reduced motion switches layout immediately.

For an animated brand mark, keep the emblem decorative and expose one text wordmark. The Honey Stack demo uses an amber honey jar with a wooden dipper. The dipper lifts and the honey drip stretches on first paint, sidebar opening and hover. A light sweep follows the opening. Animate transforms and opacity, reverse from the current position on interruption, and show the settled mark immediately for reduced motion. Use the host product’s own identity when applying this pattern elsewhere.

## Appearance switch

**Light** is the default for revamps and the standalone demo, including on a dark system. Use solid light surfaces. Use **Dark** only on explicit request, mapping surfaces, ink, borders, controls, charts and overlays to dark tokens. Apply the translucent rail and frosted surfaces only for an explicit **Liquid Glass** request. Keep the same elastic selection, TransPeak openings and reduced-motion behavior in every appearance.

The demo's selector showcases all three appearances. In a product, keep existing preference controls and add a switcher only if requested. Offer only the requested choices. For a fixed appearance, set the root attribute directly. For all three modes, [appearance.mjs](../assets/appearance.mjs) restores an explicit saved choice before first paint and falls back to Light. Bind the labeled radio group (`light`, `dark`, `glass`) with the same app-specific storage key. Canvas charts can listen for `sa-appearance-change` to repaint their current frame. Keep the current route, filters and form state while switching.

## Content sequence

| What the footage shows | How to apply it in an existing app |
| --- | --- |
| Overview → Orders. The section heading appears and the order board fills progressively across columns. | Update route and heading immediately. Reveal existing groups in reading order with opacity and a small vertical offset. Reserve final geometry and preserve card identity during background refresh. |
| Orders → Sales. A total counts up while chart stems grow and their dots travel with them. | Synchronize the number and marks to one data update. Use actual values, formatter, sign, currency and locale. Draw marks from the real chart baseline. Give assistive technology the final formatted value once. |
| Takings → Channels. A segmented horizontal bar fills, channel values settle, and the trend line appears. | Keep the tab strip stable. Animate proportional widths from the same dataset, clip or reveal the existing line, and retain tooltips and keyboard hit targets. Interpolate matching series on subsequent changes. Show a genuine loading state until real data arrives. |

Only the indicator has source-confirmed timings. For the surrounding choreography, start with the MosAIQ tokens: 140 ms for micro feedback, 200 ms for content changes, 220 ms for quick transitions and 560 ms for a larger reveal. The existing stagger is 40 ms on desktop and 30 ms on mobile. Limit staggering to visible groups and cap the overall delay on a long list.

For additional polish, animate a selected row into its new position after a sort, or carry a panel between its compact and expanded states, where the existing workflow has that relationship. Keep editable text, dense tables, polling updates and keyboard repeat steady. With reduced motion, draw final numbers and charts immediately, show the selected item immediately, and preserve all semantic and focus feedback. Avoid per-frame layout measurement and React state updates. Discard work on unmount and retarget from the visible state during rapid input.

## Check the offline demo

[check-motion.mjs](../scripts/check-motion.mjs) exports a Playwright check for the bundled HTML. From the skill directory, use an existing Playwright test with a launched browser and clock support.

```js
import { checkWorkspaceMotion } from "./scripts/check-motion.mjs";
await checkWorkspaceMotion(browser);
```

The check opens a fresh page with a dark system preference and verifies Light, opaque menus and saved theme choices. It samples both edges at 160 ms in each orientation, reselects the active table, checks the filter's origin, interrupts an overlay on browsers with discrete top-layer exits, folds the rail during navigation and switches to reduced motion. Pass a second argument with a file URL to check another copy of the demo.

For real integrations, repeat the relevant interactions with the app's actual controls. Inspect the start, middle and landing under normal timing. Check a rapid reversal, the longest label at a breakpoint, keyboard dismissal and return focus. A synthetic clock checks geometry. Use a live browser trace to assess frame delivery.
