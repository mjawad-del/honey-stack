// The host owns selection and layout. This controller paints its decorative layer.
export function createElasticIndicator(host, layer, { radius = 10, liquid = false, wrap = false } = {}) {
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const fill = liquid ? makeLiquidFill(layer, radius) : null;
  let visibleBend = { x: 0, y: 0 };
  let selected = null;
  let visibleRect = null;
  let frame = null;
  let wrapFlight = null;
  let destroyed = false;

  function cancel() {
    wrapFlight = null;
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
  }

  function paint(rect, bend = { x: 0, y: 0 }) {
    visibleRect = rect;
    visibleBend = bend;
    if (fill) {
      fill.paint(rect, bend);
      return;
    }
    const right = `calc(100% - ${rect.right}px)`;
    const bottom = `calc(100% - ${rect.bottom}px)`;
    layer.style.clipPath = `inset(${rect.top}px ${right} ${bottom} ${rect.left}px round ${radius}px)`;
  }

  function measure(item) {
    const origin = layer.getBoundingClientRect();
    const box = item.getBoundingClientRect();
    const sx = origin.width / layer.offsetWidth || 1;
    const sy = origin.height / layer.offsetHeight || 1;
    return {
      top: (box.top - origin.top) / sy,
      bottom: (box.bottom - origin.top) / sy,
      left: (box.left - origin.left) / sx,
      right: (box.right - origin.left) / sx,
    };
  }

  function update(item, snap) {
    if (destroyed) return;
    cancel();
    selected = item;
    if (!item || !host.contains(item) || !item.getClientRects().length) {
      layer.hidden = true;
      visibleRect = null;
      return;
    }

    layer.hidden = false;
    const target = measure(item);
    const from = visibleRect;
    if (snap || !from || motion.matches) {
      paint(target);
      return;
    }

    const dx = target.left - from.left;
    const dy = target.top - from.top;
    const vertical = Math.abs(dy) > Math.abs(dx);
    const forward = (vertical ? dy : dx) > 0;
    const [start, end] = vertical ? ["top", "bottom"] : ["left", "right"];
    const lead = forward ? end : start;
    const trail = forward ? start : end;
    const started = performance.now();
    const initialBend = visibleBend;
    const pull = Math.min(1, Math.hypot(dx, dy) / 90);

    if (wrap && fill) wrapFlight = {from, target, start, end};

    function tick(now) {
      const elapsed = Math.max(0, now - started);
      if (motion.matches || elapsed >= 550) {
        frame = null;
        wrapFlight = null;
        paint(target);
        return;
      }
      const rect = {};
      for (const edge of Object.keys(target)) {
        const duration = edge === lead ? 360 : edge === trail ? 550 : 450;
        const t = Math.min(1, elapsed / duration);
        const progress = edge === lead ? 1 - (1 - t) ** 4 : quarticInOut(t);
        rect[edge] = from[edge] + (target[edge] - from[edge]) * progress;
      }
      const phase = elapsed / 550;
      const tension = 5 * pull * Math.sin(Math.PI * phase) ** 2;
      const residual = (1 - phase) ** 3;
      paint(rect, {
        x: initialBend.x * residual + (vertical ? tension : 0),
        y: initialBend.y * residual + (vertical ? 0 : tension)
      });
      frame = requestAnimationFrame(tick);
    }

    frame = requestAnimationFrame(tick);
  }

  function refresh() {
    if (wrapFlight && !motion.matches && selected?.getClientRects().length && host.contains(selected)) {
      const next = measure(selected);
      const {from, target, start, end} = wrapFlight;
      // The rail already eases its width. Match it before paint without
      // restarting the selection clock or easing the width a second time.
      if (next[start] === target[start] && next[end] === target[end]) {
        const cross = start === "top"
          ? { left: next.left, right: next.right }
          : { top: next.top, bottom: next.bottom };
        Object.assign(from, cross);
        Object.assign(target, next);
        paint({ ...visibleRect, ...cross }, visibleBend);
        return;
      }
    }
    update(selected, true);
  }

  layer.hidden = true;
  motion.addEventListener("change", refresh);
  return {
    select(item) {
      if (item !== selected) update(item, false);
    },
    refresh,
    destroy() {
      destroyed = true;
      cancel();
      motion.removeEventListener("change", refresh);
      fill?.destroy();
      layer.style.removeProperty("clip-path");
      layer.hidden = true;
    },
  };
}

function quarticInOut(t) {
  return t < 0.5 ? 8 * t ** 4 : 1 - (-2 * t + 2) ** 4 / 2;
}

// A single filled path keeps the corners, waist and rim together during a reversal.
let liquidPaintId = 0;
function makeLiquidFill(layer, radius) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const id = "sa-meniscus-" + (++liquidPaintId);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", "100%");
  svg.style.cssText = "display:block;overflow:visible;pointer-events:none";
  svg.innerHTML = `<defs><linearGradient id="${id}" x1="0" y1="0" x2=".8" y2="1">
    <stop offset="0" class="sa-glint" stop-color="#fcfffe"/>
    <stop offset=".28" class="sa-milk" stop-color="#d1eee6"/>
    <stop offset=".72" class="sa-body" stop-color="#addcd0"/>
    <stop offset="1" class="sa-lip" stop-color="#eafbf5"/>
  </linearGradient></defs><path fill="url(#${id})" stroke="rgba(255,255,255,.86)" stroke-width="1"/>`;
  layer.classList.add("sa-liquid-indicator");
  layer.append(svg);
  const path = svg.querySelector("path");
  return {
    paint(rect, bend) {
      const l = rect.left + .6, r = Math.max(l, rect.right - .6);
      const t = rect.top + .6, b = Math.max(t, rect.bottom - .6);
      const w = r-l, h = b-t, cx = (l+r)/2, cy = (t+b)/2;
      const k = Math.min(radius, w/2, h/2);
      const x = Math.min(bend.x, w*.12), y = Math.min(bend.y, h*.12);
      const dx = (w-2*k)*.23, dy = (h-2*k)*.23;
      // Horizontal travel pulls the top and bottom inward. Vertical travel pulls the sides.
      path.setAttribute("d", [
        `M ${l+k} ${t} C ${l+k+dx} ${t} ${cx-dx} ${t+y} ${cx} ${t+y} S ${r-k-dx} ${t} ${r-k} ${t}`,
        `Q ${r} ${t} ${r} ${t+k} C ${r} ${t+k+dy} ${r-x} ${cy-dy} ${r-x} ${cy} S ${r} ${b-k-dy} ${r} ${b-k}`,
        `Q ${r} ${b} ${r-k} ${b} C ${r-k-dx} ${b} ${cx+dx} ${b-y} ${cx} ${b-y} S ${l+k+dx} ${b} ${l+k} ${b}`,
        `Q ${l} ${b} ${l} ${b-k} C ${l} ${b-k-dy} ${l+x} ${cy+dy} ${l+x} ${cy} S ${l} ${t+k+dy} ${l} ${t+k}`,
        `Q ${l} ${t} ${l+k} ${t} Z`
      ].join(" "));
    },
    destroy() { svg.remove(); layer.classList.remove("sa-liquid-indicator"); }
  };
}
