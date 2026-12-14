// May run synchronously in the document head. Storage is optional in previews.
export function restoreAppearance(key, root = document.documentElement) {
  let mode = "light";
  try {
    const saved = localStorage.getItem(key);
    if (["light", "dark", "glass"].includes(saved)) mode = saved;
  } catch { /* A sandboxed frame can still switch modes for this session. */ }
  root.dataset.appearance = mode;
}

export function bindAppearance(group, key, root = document.documentElement) {
  const choices = Array.from(group.querySelectorAll('input[type="radio"]'));
  function sync() {
    for (const radio of choices) radio.checked = radio.value === root.dataset.appearance;
  }
  function apply(mode) {
    root.dataset.appearance = mode;
    sync();
    root.dispatchEvent(new CustomEvent("sa-appearance-change", {detail:mode, bubbles:true}));
  }
  function change(event) {
    if (!choices.includes(event.target) || !event.target.checked) return;
    const mode = event.target.value;
    apply(mode);
    try { localStorage.setItem(key, mode); } catch { /* Keep the in-memory choice. */ }
  }
  function storage(event) {
    if (event.key !== key && event.key !== null) return;
    restoreAppearance(key, root);
    apply(root.dataset.appearance);
  }
  sync();
  group.addEventListener("change", change);
  window.addEventListener("storage", storage);
  return () => {
    group.removeEventListener("change", change);
    window.removeEventListener("storage", storage);
  };
}
