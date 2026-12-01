/**
 * Selection scopes the Managed Shells panel and the terminal use to agree
 * without either one holding the other's socket. Both are ordinary selection
 * keys, so the intent travels through the same service every other cross-widget
 * selection does.
 */

/** Bumped to a fresh token to ask the terminal to open a session. */
export const SELECTION_TERMINAL_OPEN = "terminalOpenRequest";
/** Bumped to a fresh token to move keyboard focus into the attached terminal. */
export const SELECTION_TERMINAL_FOCUS = "terminalFocusRequest";

let counter = 0;

/** Monotonic within a session; only inequality with the previous value matters. */
export function nextSelectionToken(prefix: string): string {
  counter += 1;
  return `${prefix}-${counter}`;
}
