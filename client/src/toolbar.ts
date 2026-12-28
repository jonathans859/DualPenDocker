/**
 * ARIA toolbar keyboard pattern for an element with role="toolbar": the
 * whole toolbar is a single Tab stop (roving tabindex), Left/Right move
 * between buttons (wrapping), Home/End jump to the ends. Disabled and hidden
 * buttons are skipped. Buttons are enabled/disabled/shown/hidden at runtime
 * (e.g. updateTreeToolbar), so a MutationObserver keeps exactly one usable
 * button reachable by Tab.
 */
export function setUpToolbar(toolbar: HTMLElement): void {
  const allButtons = () => Array.from(toolbar.querySelectorAll<HTMLButtonElement>("button"));
  const usable = () => allButtons().filter((b) => !b.disabled && !b.hidden);
  let current: HTMLButtonElement | null = null;

  const sync = () => {
    const items = usable();
    if (!current || !items.includes(current)) current = items[0] ?? null;
    for (const b of allButtons()) {
      const tabIndex = b === current ? 0 : -1;
      if (b.tabIndex !== tabIndex) b.tabIndex = tabIndex;
    }
  };

  toolbar.addEventListener("focusin", (e) => {
    const target = e.target;
    if (target instanceof HTMLButtonElement && usable().includes(target)) {
      current = target;
      sync();
    }
  });

  toolbar.addEventListener("keydown", (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    const items = usable();
    if (items.length === 0 || !(e.target instanceof HTMLButtonElement)) return;
    const index = items.indexOf(e.target);
    let next: HTMLButtonElement | undefined;
    switch (e.key) {
      case "ArrowRight":
        next = items[(index + 1) % items.length];
        break;
      case "ArrowLeft":
        next = items[(index - 1 + items.length) % items.length];
        break;
      case "Home":
        next = items[0];
        break;
      case "End":
        next = items[items.length - 1];
        break;
      default:
        return;
    }
    e.preventDefault();
    current = next;
    sync();
    next.focus();
  });

  // Only tabindex changes are made in sync(), and those aren't observed, so this can't loop.
  new MutationObserver(sync).observe(toolbar, {
    subtree: true,
    attributes: true,
    attributeFilter: ["disabled", "hidden"],
  });
  sync();
}
