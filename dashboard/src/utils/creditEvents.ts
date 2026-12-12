/** Fired when a chat turn finishes so the wallet badge can reload. */
export const CREDITS_CHANGED_EVENT = "mosswork:credits-changed";

export function notifyCreditsChanged(): void {
  window.dispatchEvent(new Event(CREDITS_CHANGED_EVENT));
}
