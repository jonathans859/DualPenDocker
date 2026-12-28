import * as api from "./api";
import type { NodeOut } from "./api";

export interface RecentModificationsCallbacks {
  /** Resolves a doc_id to a full NodeOut via the already-loaded file tree, so activating an entry can open it. */
  getNodeById: (id: string) => NodeOut | null;
  onOpenDocument: (node: NodeOut) => void;
  announce: (message: string) => void;
}

const listFormat = new Intl.ListFormat(undefined, { style: "long", type: "conjunction" });
const relativeFormat = new Intl.RelativeTimeFormat(undefined, { numeric: "always" });

/** "1 minute ago", "3 hours ago", "2 days ago"; "just now" under a minute. */
export function formatAgo(when: Date, now: Date = new Date()): string {
  const seconds = Math.max(0, Math.round((now.getTime() - when.getTime()) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return relativeFormat.format(-minutes, "minute");
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return relativeFormat.format(-hours, "hour");
  return relativeFormat.format(-Math.floor(hours / 24), "day");
}

function describeEntry(entry: api.RecentModificationEntry): string {
  const location = entry.doc_path.length > 0 ? ` in ${entry.doc_path.join("/")}` : "";
  const who = listFormat.format(entry.modified_by);
  return `${entry.doc_name}${location} — modified by ${who}, ${formatAgo(new Date(entry.modified_at))}`;
}

/**
 * Alt+M list of recently modified documents, most recent first, one row per
 * document naming everyone who edited it recently. Same <dialog> + listbox +
 * roving-tabindex pattern as presence-roster.ts, but fetched once on open
 * rather than polled. Enter or a click opens that document.
 */
export class RecentModificationsPanel {
  private callbacks: RecentModificationsCallbacks;
  private dialog: HTMLDialogElement;
  private listEl: HTMLElement;
  private entries: api.RecentModificationEntry[] = [];
  private activeDocId: string | null = null;

  constructor(callbacks: RecentModificationsCallbacks) {
    this.callbacks = callbacks;

    this.dialog = document.createElement("dialog");
    this.dialog.className = "presence-roster-dialog recent-modifications-dialog";
    this.dialog.setAttribute("aria-labelledby", "recent-modifications-heading");
    this.dialog.innerHTML = `
      <h2 id="recent-modifications-heading">Recently modified</h2>
      <ul id="recent-modifications-list" class="presence-roster-list" role="listbox" aria-label="Recently modified files"></ul>
      <div class="settings-buttons">
        <button type="button" id="recent-modifications-close-btn">Close</button>
      </div>
    `;
    document.body.appendChild(this.dialog);

    this.listEl = this.dialog.querySelector<HTMLElement>("#recent-modifications-list")!;
    this.listEl.addEventListener("keydown", (e) => this.handleKeydown(e));
    this.dialog
      .querySelector<HTMLButtonElement>("#recent-modifications-close-btn")!
      .addEventListener("click", () => this.dialog.close());
  }

  /** Fetches the list; announces instead of opening an empty dialog. */
  async open(): Promise<void> {
    let entries: api.RecentModificationEntry[];
    try {
      entries = await api.recentModifications();
    } catch {
      this.callbacks.announce("Could not load recently modified files.");
      return;
    }
    if (entries.length === 0) {
      this.callbacks.announce("No recently modified files.");
      return;
    }

    this.entries = entries;
    this.listEl.innerHTML = "";
    for (const entry of entries) {
      const li = document.createElement("li");
      li.setAttribute("role", "option");
      li.tabIndex = -1;
      li.setAttribute("aria-selected", "false");
      li.dataset.docId = entry.doc_id;
      li.textContent = describeEntry(entry);
      li.addEventListener("click", () => {
        this.setActiveDocId(entry.doc_id, false);
        this.activate(entry);
      });
      this.listEl.appendChild(li);
    }

    if (!this.dialog.open) this.dialog.showModal();
    this.setActiveDocId(entries[0].doc_id, true);
  }

  private getOptionEls(): HTMLLIElement[] {
    return Array.from(this.listEl.querySelectorAll<HTMLLIElement>('li[role="option"]'));
  }

  private setActiveDocId(docId: string, focus: boolean): void {
    this.activeDocId = docId;
    for (const el of this.getOptionEls()) {
      const isActive = el.dataset.docId === docId;
      el.tabIndex = isActive ? 0 : -1;
      el.setAttribute("aria-selected", String(isActive));
      if (isActive && focus) el.focus();
    }
  }

  private activate(entry: api.RecentModificationEntry): void {
    const node = this.callbacks.getNodeById(entry.doc_id);
    if (!node) {
      this.callbacks.announce("Could not locate that document — it may have moved or been deleted.");
      return;
    }
    this.dialog.close();
    this.callbacks.onOpenDocument(node);
  }

  private handleKeydown(e: KeyboardEvent): void {
    const options = this.getOptionEls();
    if (options.length === 0) return;
    const index = options.findIndex((el) => el.dataset.docId === this.activeDocId);
    const moveTo = (el: HTMLLIElement | undefined) => {
      if (el?.dataset.docId) this.setActiveDocId(el.dataset.docId, true);
    };

    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        moveTo(options[Math.min(index + 1, options.length - 1)]);
        break;
      case "ArrowUp":
        e.preventDefault();
        moveTo(options[Math.max(index - 1, 0)]);
        break;
      case "Home":
        e.preventDefault();
        moveTo(options[0]);
        break;
      case "End":
        e.preventDefault();
        moveTo(options[options.length - 1]);
        break;
      case "Enter": {
        e.preventDefault();
        const entry = this.entries.find((x) => x.doc_id === this.activeDocId);
        if (entry) this.activate(entry);
        break;
      }
    }
  }
}
