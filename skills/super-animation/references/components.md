# Component patterns

Use the [offline workspace demo](../assets/workspace-demo.html) to exercise each pattern. Open the file, then open **Components → Catalogue** for direct links. The page and tab column below gives the URL fragment, which also works when opening the file directly. The data is fictional and lives in the browser session.

## Choose a component

| Component | Demo page and tab | Interaction and motion contract |
| --- | --- | --- |
| Elastic navigation | `#overview/summary` | Retarget all four edges from the visible bounds. Snap initial and reduced-motion selections. |
| Tab strip | `#sales/takings` | Keep the list mounted. Move selection immediately on arrow keys and leave focus on the active tab. |
| Sortable table | `#components/records` | Keep native column headers and aria-sort. Hold header and row geometry steady. |
| Pagination | `#components/records` | Filter, then sort the full result, then paginate. Clamp the current page and focus its numbered button after navigation. |
| Filter panel | `#components/records` | Keep draft channel separate until Apply. Changing a committed filter resets to page one. |
| Filter chips | `#components/records` | Remove only the named condition and update the result count. Give each remove button an accessible name. |
| Search and empty state | `#components/records` | Keep the search input mounted during typing. Show a clear-filters recovery when no rows match. |
| Row selection and bulk action | `#components/records` | Store stable IDs across pages. Reflect partial selection with indeterminate. Disclose the total selection before applying. |
| Confirmation modal | `#components/records` | Use showModal, an explicit heading and a safe initial focus. Commit once on confirmation. Restore focus to an available control. |
| Settings drawer | `#components/surfaces` | Slide from the edge over 200 ms. Trap focus while modal and return it to the invoking button. |
| Anchored popover | `#components/surfaces` | Place in the top layer. Flip and clamp to the viewport. Support light-dismiss and Escape. |
| Dropdown menu and select | `#components/surfaces` | Use a native select for values. For actions, move focus among menu items with arrows and restore the trigger on dismissal. |
| Tooltip | `#components/surfaces` | Keep its trigger operable, connect aria-describedby, dismiss on Escape. Provide the same action without hover. |
| Calendar date picker | `#components/records` | Use one tabbable day. Arrow keys move across month boundaries. Selecting sets the local date and returns focus. |
| Dispatch calendar and agenda | `#calendar/month` | Keep the grid stable as the side panel changes. Provide an explicit empty day and an expandable agenda. |
| Status notification | `#components/surfaces` | Announce successful completion once in a polite status region. Keep keyboard focus on the workflow. |
| Metric counter | `#overview/summary` | Expose one final formatted value to assistive technology. Use tabular figures and cancel on navigation. |
| Charts and channel breakdown | `#sales/channels` | Animate marks from their real baseline. Synchronize counts and denominators, preserve labels and series identity. |
| Goal ring and progress meter | `#overview/targets` | Compute percentage from the displayed actual and goal. Keep numeric text alongside color. The summary view includes the ring. |
| Kanban board | `#orders/board` | Stagger visible columns once, cap the delay and keep all cards actionable during entry. |
| Stock heatmap | `#inventory/matrix` | Keep row and column positions stable. Highlight the selected bin immediately and show quantity in text. |
| Quantity stepper | `#inventory/replenish` | Update draft quantities synchronously. Disable decrement at zero and apply the receipt only once. |
| Master-detail directory | `#customers/directory` | Preserve list scroll and focus as the detail pane changes. Stack the panes at narrow widths. |
| Segmented control | `#customers/segments` | Expose the selected state with aria-pressed. Update the associated totals in the same render. |
| Range slider | `#sales/baskets` | Use a labeled native range with keyboard increments and immediate numeric feedback. |
| Per-item checklist | `#orders/checklist` | Key completion state by order ID. Checkboxes and progress update without moving focus. |
| Accordion | `#calendar/agenda` | Use native details and summary. Preserve focus when opening or closing a long agenda. |
| Report builder and export | `#reports/builder` | Use the same filtered rows for preview and CSV. Reconcile date bounds and keep input focus. |
| Comparison bars | `#reports/comparison` | Use the same scale across periods. Show both values and a text legend. |
| Switch | `#components/surfaces` | Use a labeled checkbox with switch semantics. Animate the thumb briefly and apply the saved choice to the table. |

## Integrate with a real app

- **Tables and pagination.** Reuse the app’s data source. For an in-memory list, [table-model.mjs](../assets/table-model.mjs) exports `queryPage(rows, {matches, compare, page, size})` and `pageLinks(current, pages)`. Pages are one-based. The return value includes items, range, count and clamped page. With server pagination, send filter, sort and page together, cancel stale requests, and use the server's total. Restrict “select this page” to visible IDs. Surface any selection that survives filtering before a bulk action.
- **Overlays.** Prefer the app's existing dialog, menu, popover and tooltip primitives. For an HTML implementation, pair a native popover and its invoker, then call `anchorPopover(trigger, panel)` from [anchored-popover.mjs](../assets/anchored-popover.mjs). Use the returned cleanup on unmount. [component-motion.css](../assets/component-motion.css) supplies optional scoped entrance styles and viewport bounds. For TransPeak-style openings on opaque Light surfaces, follow the [stylesheet order and spring setup](motion.md#anchored-surfaces). Menus execute commands, selects choose values, and modal dialogs own focus. Apply the keyboard behavior for the specific control.
- **Date picker.** [calendar-picker.mjs](../assets/calendar-picker.mjs) exports the demo’s single-field markup and binder. Use `dateControl(id)` and call `bindDatePicker(container, getSelectedISODate, onPick, {id, initialDate})` once on the mounted field. The initial month defaults to today. Pair its trigger and popover with the positioning helper. Adapt the initial display month, language, and first weekday to the host product. Keep dates as local calendar dates. For several fields, use distinct element IDs for each instance.
- **Motion and verification.** Reserve the elastic treatment for navigation and selected surfaces. Use short entrances on overlays and deliberate page turns. Preserve input focus and row positions during filtering and typing. Verify empty results, last-page shrinkage, repeated overlay opens, Escape, outside dismissal, focus restoration, keyboard day selection across a month boundary, reduced motion and narrow screens. Map demo data, actions and formatting to the real product.
