// The critically damped TransPeak/Glisse Combobox spring has unit mass,
// stiffness 1296, damping 72, initial position 0 and initial velocity 8.
const duration = 400;
const clamp01 = n => Math.max(0, Math.min(1, n));
const surfaceFrames = [];
const contentFrames = [];
for (let ms = 0; ms <= duration; ms += 8) {
  const t = ms / 1000;
  const progress = ms === duration ? 1 : 1 - (1 + 28 * t) * Math.exp(-36 * t);
  const glassAlpha = clamp01(progress / .5);
  const inkAlpha = clamp01((progress - .2) / .6);
  const offset = ms / duration;
  surfaceFrames.push({ offset, transform: `scale(${.5 + .5 * progress})`, opacity: glassAlpha });
  // The parent scales both layers. Compensate for its opacity so the list
  // has the same effective alpha as TransPeak's separately painted content.
  contentFrames.push({ offset, opacity: glassAlpha ? inkAlpha / glassAlpha : 0,
    filter: `blur(${4 * (1 - progress)}px)` });
}

// Attach once, before the first opening. Native focus and top-layer state
// continue to belong to showModal()/showPopover().
export function bindTransPeakOpenings(root = document) {
  const host = root.documentElement || root;
  host.classList.add("sa-transpeak-motion");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const running = new Map();
  const nativeExit = CSS.supports("overlay: auto");
  function stop(panel) {
    const animations = running.get(panel);
    running.delete(panel);
    animations?.forEach(animation => animation.cancel());
  }
  function track(panel, surface, children) {
    const animations = [surface, ...children];
    running.set(panel, animations);
    surface.onfinish = () => { if (running.get(panel) === animations) stop(panel); };
  }
  function onToggle(event) {
    const panel = event.target;
    if (!panel.matches?.(".sa-glass-surface:is([popover],dialog):not(.sa-drawer)")) return;
    if (reduced.matches) return stop(panel);
    const opening = running.get(panel);
    if (event.newState === "closed") {
      if (!opening || !nativeExit) return stop(panel);
      // A CSS exit cannot inherit a cancelled spring. Keep the ink at its
      // current opacity and fold the visible surface within the top-layer exit.
      const { transform, opacity } = getComputedStyle(panel);
      for (const animation of opening) animation.pause();
      const exit = panel.animate([
        { transform, opacity },
        { transform: transform === "none" ? "scale(.96)" : transform + " scale(.96)", opacity: 0 }
      ], { duration: 145, easing: "ease-out" });
      track(panel, exit, opening);
      return;
    }
    // Reopening during a discrete exit keeps the panel in the top layer.
    // Start at the displayed scale and ink instead of replaying from zero.
    const reversing = nativeExit && panel.getAnimations().some(a => a.transitionProperty === "overlay");
    if (reversing) {
      const { transform, opacity } = getComputedStyle(panel);
      const ink = opening ? Array.from(panel.children, child => {
        const { opacity, filter } = getComputedStyle(child);
        return { child, opacity, filter };
      }) : [];
      stop(panel);
      const resume = { duration: 180, easing: "cubic-bezier(.22,1,.36,1)" };
      const surface = panel.animate([{ transform, opacity }, { transform: "none", opacity: 1 }], resume);
      const children = ink.map(({ child, opacity, filter }) =>
        child.animate([{ opacity, filter }, { opacity: 1, filter: "none" }], resume));
      track(panel, surface, children);
      return;
    }
    stop(panel);
    const settings = { duration, easing: "linear" };
    const surface = panel.animate(surfaceFrames, settings);
    const children = Array.from(panel.children, child => child.animate(contentFrames, settings));
    track(panel, surface, children);
  }
  function stopAll() { for (const panel of running.keys()) stop(panel); }
  function onPreference() { if (reduced.matches) stopAll(); }
  root.addEventListener("beforetoggle", onToggle, true);
  reduced.addEventListener("change", onPreference);
  return () => {
    root.removeEventListener("beforetoggle", onToggle, true);
    reduced.removeEventListener("change", onPreference);
    stopAll();
    host.classList.remove("sa-transpeak-motion");
  };
}

// Enhance ordinary single selects while keeping their native label, submitted
// value, validation and change handlers. Multi-select/listbox controls stay native.
export function bindTransPeakSelects(root, positionPopover) {
  if (typeof HTMLElement.prototype.showPopover !== "function") return () => {};
  const events = new AbortController();
  const options = { signal: events.signal };
  let live = null;
  let nextId = 0;
  function field(target) {
    return target instanceof HTMLSelectElement && !target.multiple && target.size <= 1 && !target.disabled;
  }
  function open(select) {
    close();
    const panel = document.createElement("div");
    const id = "sa-select-popup-" + (++nextId);
    panel.id = id;
    panel.popover = "auto";
    panel.className = "sa-glass-surface sa-popover sa-option-popup";
    panel.setAttribute("role", "listbox");
    panel.setAttribute("aria-label", select.getAttribute("aria-label") || select.labels?.[0]?.textContent.trim().split('\n')[0] || "Options");
    const list = document.createElement("div");
    panel.append(list);
    select.insertAdjacentElement("afterend", panel);
    const enabled = [];
    for (const option of select.options) {
      if (option.hidden || option.parentElement?.hidden) continue;
      const item = document.createElement("div");
      item.id = id + "-" + option.index;
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", String(option.selected));
      item.dataset.index = String(option.index);
      item.textContent = option.label;
      if (option.disabled || option.closest("optgroup[disabled]")) item.setAttribute("aria-disabled", "true");
      else enabled.push(item);
      list.append(item);
    }
    panel.style.width = select.getBoundingClientRect().width + "px";
    const previous = Object.fromEntries(["aria-controls","aria-expanded","aria-activedescendant"].map(k=>[k,select.getAttribute(k)]));
    const state = { select, panel, enabled, previous, active:null, prefix:"", typedAt:0, unposition:positionPopover(select,panel) };
    live = state;
    select.setAttribute("aria-controls", id);
    select.setAttribute("aria-expanded", "true");
    panel.addEventListener("toggle", () => { if (live === state && !panel.matches(":popover-open")) close(); });
    panel.addEventListener("pointerdown", e => e.preventDefault());
    panel.addEventListener("pointermove", e => {
      const item = e.target.closest('[role="option"]:not([aria-disabled])');
      if (item && item !== state.active) highlight(item);
    });
    panel.addEventListener("click", e => {
      e.preventDefault();
      const item = e.target.closest('[role="option"]:not([aria-disabled])');
      if (item) choose(item);
    });
    select.focus({preventScroll:true});
    panel.showPopover();
    highlight(enabled.find(el => Number(el.dataset.index) === select.selectedIndex) || enabled[0]);
  }
  function highlight(item) {
    if (!live || !item) return;
    live.active?.removeAttribute("data-active");
    live.active = item;
    item.setAttribute("data-active", "");
    live.select.setAttribute("aria-activedescendant",item.id);
    // Scroll only the option list, never the page hosting its field.
    const top = item.offsetTop, bottom = top + item.offsetHeight;
    if (top < live.panel.scrollTop) live.panel.scrollTop = top;
    else if (bottom > live.panel.scrollTop + live.panel.clientHeight) live.panel.scrollTop = bottom-live.panel.clientHeight;
  }
  function close() {
    if (!live) return;
    const { select, panel, previous, unposition } = live;
    live = null;
    for (const [key,value] of Object.entries(previous)) {
      if (value === null) select.removeAttribute(key); else select.setAttribute(key,value);
    }
    unposition();
    if (panel.matches(":popover-open")) panel.hidePopover();
    // Let any native top-layer exit finish without leaving a focusable list behind.
    panel.inert = true;
    const retiring = panel.getAnimations();
    if (retiring.length) Promise.allSettled(retiring.map(a => a.finished)).then(() => panel.remove());
    else panel.remove();
  }
  function choose(item) {
    const select = live.select;
    const index = Number(item.dataset.index), changed = index !== select.selectedIndex;
    select.selectedIndex = index;
    close();
    if (changed) {
      select.dispatchEvent(new Event("input",{bubbles:true}));
      select.dispatchEvent(new Event("change",{bubbles:true}));
    }
  }
  // Suppress the platform picker on press. Click also handles label and AT activation.
  root.addEventListener("pointerdown", e => { if (e.button === 0 && field(e.target)) e.preventDefault(); },options);
  root.addEventListener("mousedown", e => { if (e.button === 0 && field(e.target)) e.preventDefault(); },options);
  root.addEventListener("click", e => {
    if (!field(e.target)) return;
    e.preventDefault();
    if (live?.select === e.target) close(); else open(e.target);
  },options);
  root.addEventListener("keydown", e => {
    if (!field(e.target) || e.isComposing || e.metaKey || e.ctrlKey) return;
    if (!live || live.select !== e.target) {
      if (["Enter"," ","ArrowDown","ArrowUp"].includes(e.key)) { e.preventDefault(); open(e.target); }
      return;
    }
    if (e.key === "Tab") { close(); return; }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); return; }
    const { active, enabled } = live;
    if (!enabled.length) return;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(active); return; }
    const index = enabled.indexOf(active);
    const destinations = {Home:0,End:enabled.length-1,ArrowDown:(index+1)%enabled.length,ArrowUp:(index-1+enabled.length)%enabled.length};
    if (Object.hasOwn(destinations,e.key)) { e.preventDefault(); highlight(enabled[destinations[e.key]]); return; }
    if (e.key.length === 1 && !e.altKey) {
      e.preventDefault();
      const now = performance.now();
      live.prefix = (now-live.typedAt > 650 ? "" : live.prefix) + e.key.toLocaleLowerCase();
      live.typedAt = now;
      const next = enabled.find(el=>el.textContent.toLocaleLowerCase().startsWith(live.prefix));
      if (next) highlight(next);
    }
  },options);
  root.addEventListener("focusin", e => { if (live && e.target!==live.select && !live.panel.contains(e.target)) close(); },options);
  // A route change or table repagination can replace the select while open.
  const observer = new MutationObserver(()=>{ if (live && (!live.select.isConnected || !live.panel.isConnected)) close(); });
  observer.observe(root,{childList:true,subtree:true});
  return () => { close(); observer.disconnect(); events.abort(); };
}
