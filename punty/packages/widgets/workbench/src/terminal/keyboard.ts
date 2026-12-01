/**
 * Keyboard to terminal bytes.
 *
 * Returning `undefined` means "this key is not terminal input": the browser
 * keeps it, which is how clipboard shortcuts, window commands and focus
 * movement continue to work while the terminal has focus.
 */

export interface TerminalKeyEvent {
  readonly key: string;
  readonly ctrlKey: boolean;
  readonly altKey: boolean;
  readonly metaKey: boolean;
  readonly shiftKey: boolean;
}

const ESC = "\u001b";

const NAMED_KEYS: Readonly<Record<string, string>> = Object.freeze({
  Enter: "\r",
  Tab: "\t",
  Backspace: "\u007f",
  Escape: ESC,
  Delete: `${ESC}[3~`,
  Insert: `${ESC}[2~`,
  PageUp: `${ESC}[5~`,
  PageDown: `${ESC}[6~`,
  F1: `${ESC}OP`,
  F2: `${ESC}OQ`,
  F3: `${ESC}OR`,
  F4: `${ESC}OS`,
  F5: `${ESC}[15~`,
  F6: `${ESC}[17~`,
  F7: `${ESC}[18~`,
  F8: `${ESC}[19~`,
  F9: `${ESC}[20~`,
  F10: `${ESC}[21~`,
  F11: `${ESC}[23~`,
  F12: `${ESC}[24~`,
});

const CURSOR_KEYS: Readonly<Record<string, string>> = Object.freeze({
  ArrowUp: "A",
  ArrowDown: "B",
  ArrowRight: "C",
  ArrowLeft: "D",
  Home: "H",
  End: "F",
});

export function encodeTerminalKey(event: TerminalKeyEvent, applicationCursorKeys: boolean): string | undefined {
  // Super/Command chords belong to the desktop, and Ctrl+Shift+C/V are the
  // clipboard: a terminal that swallowed them would make copy and paste
  // impossible in the one place an operator most needs them.
  if (event.metaKey) return undefined;
  if (event.ctrlKey && event.shiftKey && ["C", "V", "c", "v"].includes(event.key)) return undefined;

  const cursor = CURSOR_KEYS[event.key];
  if (cursor !== undefined) {
    const prefix = applicationCursorKeys ? `${ESC}O` : `${ESC}[`;
    return event.ctrlKey || event.altKey ? `${ESC}[1;${event.ctrlKey ? 5 : 3}${cursor}` : `${prefix}${cursor}`;
  }
  const named = NAMED_KEYS[event.key];
  if (named !== undefined) return event.altKey ? `${ESC}${named}` : named;

  if (event.key.length !== 1) return undefined;
  if (event.ctrlKey) {
    const control = controlCode(event.key);
    if (control === undefined) return undefined;
    return event.altKey ? `${ESC}${control}` : control;
  }
  return event.altKey ? `${ESC}${event.key}` : event.key;
}

function controlCode(key: string): string | undefined {
  const upper = key.toUpperCase();
  const code = upper.codePointAt(0) ?? 0;
  if (code >= 0x41 && code <= 0x5a) return String.fromCodePoint(code - 0x40);
  if (key === " ") return "\u0000";
  const punctuation: Readonly<Record<string, string>> = { "@": "\u0000", "[": "\u001b", "\\": "\u001c", "]": "\u001d", "^": "\u001e", "_": "\u001f", "?": "\u007f" };
  return punctuation[key];
}

/**
 * Pasted text. Bracketed paste is wrapped only when the running program asked
 * for it, and carriage returns are normalized so a multi-line paste does not
 * become a run of blank commands in a shell that reads `\r` as submit.
 */
export function encodeTerminalPaste(text: string, bracketed: boolean): string {
  const normalized = text.replaceAll("\r\n", "\r").replaceAll("\n", "\r");
  return bracketed ? `${ESC}[200~${normalized}${ESC}[201~` : normalized;
}
