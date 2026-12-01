/**
 * A bounded VT100/xterm screen emulator for the managed-shell terminal.
 *
 * Why hand-written rather than a bundled emulator: the workspace has no network
 * at runtime and the desktop CSP forbids external hosts, so a terminal
 * dependency would have to be vendored wholesale. What a real interactive shell
 * emits — colour, cursor movement, line editing, alternate screen — is a small,
 * well-specified subset, and rendering it correctly is testable. Anything this
 * module does not implement is *consumed*, never printed: an unsupported escape
 * disappears instead of spraying `[?25l` across the operator's screen.
 *
 * Deliberately unsupported, and why:
 * - 24-bit SGR colour is quantized to the 256-colour palette. The renderer's
 *   `style-src 'self'` CSP forbids inline style attributes, so colours are CSS
 *   classes and the palette is the class set that exists.
 * - Mouse reporting, bracketed-paste-independent focus reporting, sixel and
 *   other graphics, double-width/double-height lines (DECDWL/DECDHL), and the
 *   DEC special graphics character set: consumed and ignored.
 * - No reflow on resize: the screen is clipped or padded, like most terminals.
 * - Blink renders as a static attribute; nothing in this UI animates text.
 */

export const TERMINAL_DEFAULT_COLUMNS = 80;
export const TERMINAL_DEFAULT_ROWS = 24;
const DEFAULT_SCROLLBACK_LIMIT = 600;
const MAX_PARAMETERS = 32;
const TAB_WIDTH = 8;

export const ATTR_BOLD = 1;
export const ATTR_DIM = 2;
export const ATTR_ITALIC = 4;
export const ATTR_UNDERLINE = 8;
export const ATTR_INVERSE = 16;
export const ATTR_INVISIBLE = 32;
export const ATTR_STRIKE = 64;

/** -1 means "the theme's default foreground/background", 0..255 index the palette. */
export const DEFAULT_COLOR = -1;

export interface TerminalCell {
  char: string;
  fg: number;
  bg: number;
  attr: number;
}

export interface TerminalRun {
  readonly text: string;
  /** Space-separated class names; empty for default-styled text. */
  readonly className: string;
}

export interface TerminalLine {
  readonly key: string;
  readonly runs: readonly TerminalRun[];
}

export interface TerminalSnapshot {
  readonly lines: readonly TerminalLine[];
  readonly cursorLine: number;
  readonly cursorColumn: number;
  readonly cursorVisible: boolean;
  readonly columns: number;
  readonly rows: number;
  readonly title: string | undefined;
  readonly alternateScreen: boolean;
  readonly applicationCursorKeys: boolean;
  readonly bracketedPaste: boolean;
  readonly revision: number;
}

export interface TerminalEmulatorOptions {
  readonly columns?: number;
  readonly rows?: number;
  readonly scrollbackLimit?: number;
  /**
   * Device-status and device-attribute replies. A shell that asks where the
   * cursor is and never hears back can stall, so the emulator answers and the
   * caller writes the answer to the session.
   */
  readonly onReply?: (text: string) => void;
  readonly onBell?: () => void;
}

interface ScreenBuffer {
  lines: TerminalCell[][];
  savedCursor: { row: number; column: number; fg: number; bg: number; attr: number } | undefined;
}

export class TerminalEmulator {
  #columns: number;
  #rows: number;
  readonly #scrollbackLimit: number;
  readonly #onReply: ((text: string) => void) | undefined;
  readonly #onBell: (() => void) | undefined;
  readonly #decoder = new TextDecoder("utf-8", { fatal: false });
  #scrollback: TerminalCell[][] = [];
  #screen: ScreenBuffer;
  #alternate: ScreenBuffer | undefined;
  #row = 0;
  #column = 0;
  #fg = DEFAULT_COLOR;
  #bg = DEFAULT_COLOR;
  #attr = 0;
  #scrollTop = 0;
  #scrollBottom: number;
  #cursorVisible = true;
  #autoWrap = true;
  #pendingWrap = false;
  #originMode = false;
  #insertMode = false;
  #applicationCursorKeys = false;
  #bracketedPaste = false;
  #title: string | undefined;
  #revision = 0;
  #state: "ground" | "escape" | "csi" | "osc" | "string" | "charset" = "ground";
  #parameters = "";
  #intermediate = "";
  #stringBuffer = "";
  #lineKey = 0;
  #lineKeys: number[] = [];
  #scrollbackKeys: number[] = [];

  constructor(options: TerminalEmulatorOptions = {}) {
    this.#columns = boundedSize(options.columns ?? TERMINAL_DEFAULT_COLUMNS, 1, 500);
    this.#rows = boundedSize(options.rows ?? TERMINAL_DEFAULT_ROWS, 1, 200);
    this.#scrollbackLimit = boundedSize(options.scrollbackLimit ?? DEFAULT_SCROLLBACK_LIMIT, 0, 10_000);
    this.#onReply = options.onReply;
    this.#onBell = options.onBell;
    this.#scrollBottom = this.#rows - 1;
    this.#screen = { lines: this.#blankLines(this.#rows), savedCursor: undefined };
    this.#lineKeys = this.#screen.lines.map(() => this.#lineKey++);
  }

  get columns(): number { return this.#columns; }
  get rows(): number { return this.#rows; }
  get revision(): number { return this.#revision; }
  get applicationCursorKeys(): boolean { return this.#applicationCursorKeys; }
  get bracketedPaste(): boolean { return this.#bracketedPaste; }

  write(data: Uint8Array): void {
    this.#writeText(this.#decoder.decode(data, { stream: true }));
  }

  /** Test seam and the path for locally echoed notices; never mixed with input. */
  writeText(text: string): void {
    this.#writeText(text);
  }

  resize(columns: number, rows: number): void {
    const nextColumns = boundedSize(columns, 1, 500);
    const nextRows = boundedSize(rows, 1, 200);
    if (nextColumns === this.#columns && nextRows === this.#rows) return;
    for (const buffer of [this.#screen, this.#alternate]) {
      if (buffer === undefined) continue;
      for (const line of buffer.lines) resizeLine(line, nextColumns);
      while (buffer.lines.length > nextRows) {
        // Rows are dropped from the top when the panel shrinks, which is what a
        // terminal does; the discarded primary rows keep their place in
        // scrollback so nothing the operator already saw is lost.
        const removed = buffer.lines.shift();
        const removedKey = buffer === this.#screen ? this.#lineKeys.shift() : undefined;
        if (buffer === this.#screen && removed !== undefined) this.#pushScrollback(removed, removedKey);
        this.#row = Math.max(0, this.#row - 1);
      }
      while (buffer.lines.length < nextRows) {
        buffer.lines.push(blankLine(nextColumns));
        if (buffer === this.#screen) this.#lineKeys.push(this.#lineKey++);
      }
    }
    this.#columns = nextColumns;
    this.#rows = nextRows;
    this.#scrollTop = 0;
    this.#scrollBottom = nextRows - 1;
    this.#row = Math.min(this.#row, nextRows - 1);
    this.#column = Math.min(this.#column, nextColumns - 1);
    this.#pendingWrap = false;
    this.#revision++;
  }

  reset(): void {
    this.#scrollback = [];
    this.#scrollbackKeys = [];
    this.#alternate = undefined;
    this.#screen = { lines: this.#blankLines(this.#rows), savedCursor: undefined };
    this.#lineKeys = this.#screen.lines.map(() => this.#lineKey++);
    this.#row = 0;
    this.#column = 0;
    this.#fg = DEFAULT_COLOR;
    this.#bg = DEFAULT_COLOR;
    this.#attr = 0;
    this.#scrollTop = 0;
    this.#scrollBottom = this.#rows - 1;
    this.#cursorVisible = true;
    this.#autoWrap = true;
    this.#pendingWrap = false;
    this.#originMode = false;
    this.#insertMode = false;
    this.#applicationCursorKeys = false;
    this.#bracketedPaste = false;
    this.#title = undefined;
    this.#state = "ground";
    this.#parameters = "";
    this.#intermediate = "";
    this.#stringBuffer = "";
    this.#revision++;
  }

  snapshot(): TerminalSnapshot {
    const lines: TerminalLine[] = [];
    for (let index = 0; index < this.#scrollback.length; index++) {
      lines.push(renderLine(this.#scrollback[index]!, `s${this.#scrollbackKeys[index] ?? index}`, -1));
    }
    const cursorLine = lines.length + this.#row;
    for (let index = 0; index < this.#screen.lines.length; index++) {
      const showCursor = this.#cursorVisible && index === this.#row;
      lines.push(renderLine(this.#screen.lines[index]!, `l${this.#lineKeys[index] ?? index}`, showCursor ? Math.min(this.#column, this.#columns - 1) : -1));
    }
    return Object.freeze({
      lines: Object.freeze(lines),
      cursorLine,
      cursorColumn: Math.min(this.#column, this.#columns - 1),
      cursorVisible: this.#cursorVisible,
      columns: this.#columns,
      rows: this.#rows,
      title: this.#title,
      alternateScreen: this.#alternate !== undefined,
      applicationCursorKeys: this.#applicationCursorKeys,
      bracketedPaste: this.#bracketedPaste,
      revision: this.#revision,
    });
  }

  /** Plain text of the visible screen. Used by tests, never persisted. */
  screenText(): readonly string[] {
    return this.#screen.lines.map((line) => line.map((cell) => cell.char).join("").replace(/\s+$/, ""));
  }

  // ------------------------------------------------------------------ parsing

  #writeText(text: string): void {
    for (const character of text) {
      switch (this.#state) {
        case "ground": this.#ground(character); break;
        case "escape": this.#escape(character); break;
        case "csi": this.#csi(character); break;
        case "osc": this.#osc(character); break;
        case "string": this.#stringSequence(character); break;
        case "charset": this.#state = "ground"; break;
      }
    }
    this.#revision++;
  }

  #ground(character: string): void {
    const code = character.codePointAt(0) ?? 0;
    if (code === 0x1b) { this.#state = "escape"; this.#parameters = ""; this.#intermediate = ""; return; }
    if (code === 0x07) { this.#onBell?.(); return; }
    if (code === 0x08) { this.#pendingWrap = false; this.#column = Math.max(0, this.#column - 1); return; }
    if (code === 0x09) { this.#tab(); return; }
    if (code === 0x0a || code === 0x0b || code === 0x0c) { this.#lineFeed(); return; }
    if (code === 0x0d) { this.#pendingWrap = false; this.#column = 0; return; }
    if (code === 0x0e || code === 0x0f) return;
    if (code < 0x20 || code === 0x7f) return;
    this.#print(character);
  }

  #escape(character: string): void {
    switch (character) {
      case "[": this.#state = "csi"; this.#parameters = ""; this.#intermediate = ""; return;
      case "]": this.#state = "osc"; this.#stringBuffer = ""; return;
      case "P": case "X": case "^": case "_": this.#state = "string"; this.#stringBuffer = ""; return;
      case "(": case ")": case "*": case "+": case "%": this.#state = "charset"; return;
      case "7": this.#saveCursor(); this.#state = "ground"; return;
      case "8": this.#restoreCursor(); this.#state = "ground"; return;
      case "D": this.#lineFeed(); this.#state = "ground"; return;
      case "E": this.#lineFeed(); this.#column = 0; this.#state = "ground"; return;
      case "M": this.#reverseIndex(); this.#state = "ground"; return;
      case "c": this.reset(); this.#state = "ground"; return;
      default: this.#state = "ground"; return;
    }
  }

  #csi(character: string): void {
    const code = character.codePointAt(0) ?? 0;
    if ((code >= 0x30 && code <= 0x3f) && this.#parameters.length < 128) { this.#parameters += character; return; }
    if (code >= 0x20 && code <= 0x2f) { this.#intermediate += character; return; }
    this.#state = "ground";
    if (code < 0x40 || code > 0x7e) return;
    this.#dispatchCsi(character);
  }

  #osc(character: string): void {
    const code = character.codePointAt(0) ?? 0;
    if (code === 0x07) { this.#applyOsc(); this.#state = "ground"; return; }
    if (code === 0x1b) { this.#applyOsc(); this.#state = "charset"; return; }
    if (this.#stringBuffer.length < 4096) this.#stringBuffer += character;
  }

  #stringSequence(character: string): void {
    // DCS/SOS/PM/APC payloads are consumed whole; nothing here renders them.
    if ((character.codePointAt(0) ?? 0) === 0x1b) { this.#state = "charset"; this.#stringBuffer = ""; }
  }

  #applyOsc(): void {
    const separator = this.#stringBuffer.indexOf(";");
    const code = separator < 0 ? this.#stringBuffer : this.#stringBuffer.slice(0, separator);
    const value = separator < 0 ? "" : this.#stringBuffer.slice(separator + 1);
    if (code === "0" || code === "2") {
      const title = value.replaceAll(/[\u0000-\u001f\u007f-\u009f]/g, "").trim();
      this.#title = title.length === 0 ? undefined : title.slice(0, 160);
    }
    this.#stringBuffer = "";
  }

  #dispatchCsi(final: string): void {
    const isPrivate = this.#parameters.startsWith("?");
    const parameters = parseParameters(isPrivate ? this.#parameters.slice(1) : this.#parameters);
    const first = parameters[0] ?? 0;
    switch (final) {
      case "@": this.#insertCharacters(Math.max(1, first)); return;
      case "A": this.#moveCursor(-Math.max(1, first), 0); return;
      case "B": this.#moveCursor(Math.max(1, first), 0); return;
      case "C": this.#moveCursor(0, Math.max(1, first)); return;
      case "D": this.#moveCursor(0, -Math.max(1, first)); return;
      case "E": this.#column = 0; this.#moveCursor(Math.max(1, first), 0); return;
      case "F": this.#column = 0; this.#moveCursor(-Math.max(1, first), 0); return;
      case "G": case "`": this.#setColumn(Math.max(1, first) - 1); return;
      case "H": case "f": this.#setPosition(Math.max(1, parameters[0] ?? 1) - 1, Math.max(1, parameters[1] ?? 1) - 1); return;
      case "I": this.#tab(Math.max(1, first)); return;
      case "J": this.#eraseInDisplay(first); return;
      case "K": this.#eraseInLine(first); return;
      case "L": this.#insertLines(Math.max(1, first)); return;
      case "M": this.#deleteLines(Math.max(1, first)); return;
      case "P": this.#deleteCharacters(Math.max(1, first)); return;
      case "S": this.#scrollUp(Math.max(1, first)); return;
      case "T": this.#scrollDown(Math.max(1, first)); return;
      case "X": this.#eraseCharacters(Math.max(1, first)); return;
      case "Z": this.#backTab(Math.max(1, first)); return;
      case "d": this.#setRow(Math.max(1, first) - 1); return;
      case "h": this.#setMode(parameters, isPrivate, true); return;
      case "l": this.#setMode(parameters, isPrivate, false); return;
      case "m": this.#applySgr(parameters); return;
      case "n": this.#deviceStatus(first); return;
      case "c": this.#onReply?.("\u001b[?6c"); return;
      case "r": this.#setScrollRegion(parameters); return;
      case "s": this.#saveCursor(); return;
      case "u": this.#restoreCursor(); return;
      default: return;
    }
  }

  // ------------------------------------------------------------------ drawing

  #print(character: string): void {
    if (this.#pendingWrap && this.#autoWrap) {
      this.#column = 0;
      this.#lineFeed();
      this.#pendingWrap = false;
    }
    const line = this.#screen.lines[this.#row];
    if (line === undefined) return;
    if (this.#insertMode) {
      line.pop();
      line.splice(this.#column, 0, blankCell());
    }
    const cell = line[Math.min(this.#column, this.#columns - 1)];
    if (cell === undefined) return;
    cell.char = character;
    cell.fg = this.#fg;
    cell.bg = this.#bg;
    cell.attr = this.#attr;
    if (this.#column + 1 >= this.#columns) this.#pendingWrap = true;
    else this.#column++;
  }

  #tab(count = 1): void {
    for (let index = 0; index < count; index++) {
      const next = Math.min(this.#columns - 1, (Math.floor(this.#column / TAB_WIDTH) + 1) * TAB_WIDTH);
      this.#column = next;
    }
    this.#pendingWrap = false;
  }

  #backTab(count: number): void {
    for (let index = 0; index < count; index++) {
      this.#column = Math.max(0, (Math.ceil(this.#column / TAB_WIDTH) - 1) * TAB_WIDTH);
    }
  }

  #lineFeed(): void {
    this.#pendingWrap = false;
    if (this.#row === this.#scrollBottom) {
      this.#scrollUp(1);
      return;
    }
    this.#row = Math.min(this.#rows - 1, this.#row + 1);
  }

  #reverseIndex(): void {
    if (this.#row === this.#scrollTop) {
      this.#scrollDown(1);
      return;
    }
    this.#row = Math.max(0, this.#row - 1);
  }

  #scrollUp(count: number): void {
    for (let index = 0; index < count; index++) {
      const removed = this.#screen.lines.splice(this.#scrollTop, 1)[0];
      const removedKey = this.#lineKeys.splice(this.#scrollTop, 1)[0];
      // Only a full-screen scroll of the primary buffer becomes history; a
      // region scroll or the alternate screen is transient by definition.
      if (removed !== undefined && this.#alternate === undefined && this.#scrollTop === 0 && this.#scrollBottom === this.#rows - 1) {
        this.#pushScrollback(removed, removedKey);
      }
      this.#screen.lines.splice(this.#scrollBottom, 0, blankLine(this.#columns));
      this.#lineKeys.splice(this.#scrollBottom, 0, this.#lineKey++);
    }
  }

  #scrollDown(count: number): void {
    for (let index = 0; index < count; index++) {
      this.#screen.lines.splice(this.#scrollBottom, 1);
      this.#lineKeys.splice(this.#scrollBottom, 1);
      this.#screen.lines.splice(this.#scrollTop, 0, blankLine(this.#columns));
      this.#lineKeys.splice(this.#scrollTop, 0, this.#lineKey++);
    }
  }

  #pushScrollback(line: TerminalCell[], key: number | undefined): void {
    if (this.#scrollbackLimit === 0) return;
    this.#scrollback.push(line);
    this.#scrollbackKeys.push(key ?? this.#lineKey++);
    while (this.#scrollback.length > this.#scrollbackLimit) {
      this.#scrollback.shift();
      this.#scrollbackKeys.shift();
    }
  }

  #insertLines(count: number): void {
    if (this.#row < this.#scrollTop || this.#row > this.#scrollBottom) return;
    for (let index = 0; index < count; index++) {
      this.#screen.lines.splice(this.#scrollBottom, 1);
      this.#lineKeys.splice(this.#scrollBottom, 1);
      this.#screen.lines.splice(this.#row, 0, blankLine(this.#columns));
      this.#lineKeys.splice(this.#row, 0, this.#lineKey++);
    }
  }

  #deleteLines(count: number): void {
    if (this.#row < this.#scrollTop || this.#row > this.#scrollBottom) return;
    for (let index = 0; index < count; index++) {
      this.#screen.lines.splice(this.#row, 1);
      this.#lineKeys.splice(this.#row, 1);
      this.#screen.lines.splice(this.#scrollBottom, 0, blankLine(this.#columns));
      this.#lineKeys.splice(this.#scrollBottom, 0, this.#lineKey++);
    }
  }

  #insertCharacters(count: number): void {
    const line = this.#screen.lines[this.#row];
    if (line === undefined) return;
    for (let index = 0; index < count; index++) {
      line.pop();
      line.splice(this.#column, 0, blankCell());
    }
  }

  #deleteCharacters(count: number): void {
    const line = this.#screen.lines[this.#row];
    if (line === undefined) return;
    for (let index = 0; index < count; index++) {
      line.splice(this.#column, 1);
      line.push(blankCell());
    }
  }

  #eraseCharacters(count: number): void {
    const line = this.#screen.lines[this.#row];
    if (line === undefined) return;
    for (let index = this.#column; index < Math.min(this.#columns, this.#column + count); index++) {
      resetCell(line[index]!, this.#bg);
    }
  }

  #eraseInLine(mode: number): void {
    const line = this.#screen.lines[this.#row];
    if (line === undefined) return;
    const from = mode === 1 ? 0 : mode === 2 ? 0 : this.#column;
    const to = mode === 0 ? this.#columns - 1 : mode === 1 ? this.#column : this.#columns - 1;
    for (let index = from; index <= to && index < this.#columns; index++) resetCell(line[index]!, this.#bg);
    this.#pendingWrap = false;
  }

  #eraseInDisplay(mode: number): void {
    if (mode === 2 || mode === 3) {
      for (const line of this.#screen.lines) for (const cell of line) resetCell(cell, this.#bg);
      if (mode === 3) { this.#scrollback = []; this.#scrollbackKeys = []; }
      this.#pendingWrap = false;
      return;
    }
    if (mode === 1) {
      for (let row = 0; row < this.#row; row++) for (const cell of this.#screen.lines[row] ?? []) resetCell(cell, this.#bg);
      this.#eraseInLine(1);
      return;
    }
    this.#eraseInLine(0);
    for (let row = this.#row + 1; row < this.#rows; row++) for (const cell of this.#screen.lines[row] ?? []) resetCell(cell, this.#bg);
  }

  // ------------------------------------------------------------------- cursor

  #moveCursor(rowDelta: number, columnDelta: number): void {
    this.#pendingWrap = false;
    this.#row = clamp(this.#row + rowDelta, 0, this.#rows - 1);
    this.#column = clamp(this.#column + columnDelta, 0, this.#columns - 1);
  }

  #setColumn(column: number): void {
    this.#pendingWrap = false;
    this.#column = clamp(column, 0, this.#columns - 1);
  }

  #setRow(row: number): void {
    this.#pendingWrap = false;
    this.#row = clamp(this.#originMode ? this.#scrollTop + row : row, 0, this.#rows - 1);
  }

  #setPosition(row: number, column: number): void {
    this.#pendingWrap = false;
    this.#row = clamp(this.#originMode ? this.#scrollTop + row : row, 0, this.#rows - 1);
    this.#column = clamp(column, 0, this.#columns - 1);
  }

  #saveCursor(): void {
    this.#screen.savedCursor = { row: this.#row, column: this.#column, fg: this.#fg, bg: this.#bg, attr: this.#attr };
  }

  #restoreCursor(): void {
    const saved = this.#screen.savedCursor;
    if (saved === undefined) return;
    this.#row = clamp(saved.row, 0, this.#rows - 1);
    this.#column = clamp(saved.column, 0, this.#columns - 1);
    this.#fg = saved.fg;
    this.#bg = saved.bg;
    this.#attr = saved.attr;
  }

  #setScrollRegion(parameters: readonly number[]): void {
    const top = Math.max(1, parameters[0] ?? 1) - 1;
    const bottom = Math.max(1, parameters[1] ?? this.#rows) - 1;
    if (top >= bottom) return;
    this.#scrollTop = clamp(top, 0, this.#rows - 1);
    this.#scrollBottom = clamp(bottom, 0, this.#rows - 1);
    this.#setPosition(0, 0);
  }

  #deviceStatus(request: number): void {
    if (request === 5) { this.#onReply?.("\u001b[0n"); return; }
    if (request === 6) this.#onReply?.(`\u001b[${this.#row + 1};${this.#column + 1}R`);
  }

  #setMode(parameters: readonly number[], isPrivate: boolean, enabled: boolean): void {
    for (const parameter of parameters) {
      if (!isPrivate) {
        if (parameter === 4) this.#insertMode = enabled;
        continue;
      }
      switch (parameter) {
        case 1: this.#applicationCursorKeys = enabled; break;
        case 6: this.#originMode = enabled; this.#setPosition(0, 0); break;
        case 7: this.#autoWrap = enabled; break;
        case 25: this.#cursorVisible = enabled; break;
        case 2004: this.#bracketedPaste = enabled; break;
        case 47: case 1047: case 1049: this.#useAlternateScreen(enabled, parameter === 1049); break;
        default: break;
      }
    }
  }

  #useAlternateScreen(enabled: boolean, withCursor: boolean): void {
    if (enabled) {
      if (this.#alternate !== undefined) return;
      if (withCursor) this.#saveCursor();
      this.#alternate = this.#screen;
      this.#screen = { lines: this.#blankLines(this.#rows), savedCursor: this.#screen.savedCursor };
      this.#lineKeys = this.#screen.lines.map(() => this.#lineKey++);
      this.#row = 0;
      this.#column = 0;
      return;
    }
    if (this.#alternate === undefined) return;
    this.#screen = this.#alternate;
    this.#alternate = undefined;
    this.#lineKeys = this.#screen.lines.map(() => this.#lineKey++);
    if (withCursor) this.#restoreCursor();
    this.#row = clamp(this.#row, 0, this.#rows - 1);
    this.#column = clamp(this.#column, 0, this.#columns - 1);
  }

  #applySgr(parameters: readonly number[]): void {
    if (parameters.length === 0) { this.#fg = DEFAULT_COLOR; this.#bg = DEFAULT_COLOR; this.#attr = 0; return; }
    for (let index = 0; index < parameters.length; index++) {
      const parameter = parameters[index]!;
      switch (parameter) {
        case 0: this.#fg = DEFAULT_COLOR; this.#bg = DEFAULT_COLOR; this.#attr = 0; break;
        case 1: this.#attr |= ATTR_BOLD; break;
        case 2: this.#attr |= ATTR_DIM; break;
        case 3: this.#attr |= ATTR_ITALIC; break;
        case 4: this.#attr |= ATTR_UNDERLINE; break;
        case 5: case 6: break;
        case 7: this.#attr |= ATTR_INVERSE; break;
        case 8: this.#attr |= ATTR_INVISIBLE; break;
        case 9: this.#attr |= ATTR_STRIKE; break;
        case 21: case 22: this.#attr &= ~(ATTR_BOLD | ATTR_DIM); break;
        case 23: this.#attr &= ~ATTR_ITALIC; break;
        case 24: this.#attr &= ~ATTR_UNDERLINE; break;
        case 27: this.#attr &= ~ATTR_INVERSE; break;
        case 28: this.#attr &= ~ATTR_INVISIBLE; break;
        case 29: this.#attr &= ~ATTR_STRIKE; break;
        case 38: index = this.#extendedColor(parameters, index, true); break;
        case 39: this.#fg = DEFAULT_COLOR; break;
        case 48: index = this.#extendedColor(parameters, index, false); break;
        case 49: this.#bg = DEFAULT_COLOR; break;
        default:
          if (parameter >= 30 && parameter <= 37) this.#fg = parameter - 30;
          else if (parameter >= 40 && parameter <= 47) this.#bg = parameter - 40;
          else if (parameter >= 90 && parameter <= 97) this.#fg = parameter - 90 + 8;
          else if (parameter >= 100 && parameter <= 107) this.#bg = parameter - 100 + 8;
          break;
      }
    }
  }

  #extendedColor(parameters: readonly number[], index: number, foreground: boolean): number {
    const mode = parameters[index + 1];
    if (mode === 5) {
      const value = parameters[index + 2];
      if (value !== undefined && value >= 0 && value <= 255) {
        if (foreground) this.#fg = value; else this.#bg = value;
      }
      return index + 2;
    }
    if (mode === 2) {
      const red = parameters[index + 2] ?? 0;
      const green = parameters[index + 3] ?? 0;
      const blue = parameters[index + 4] ?? 0;
      const quantized = quantizeRgb(red, green, blue);
      if (foreground) this.#fg = quantized; else this.#bg = quantized;
      return index + 4;
    }
    return index;
  }

  #blankLines(rows: number): TerminalCell[][] {
    return Array.from({ length: rows }, () => blankLine(this.#columns));
  }
}

const CUBE_LEVELS = Object.freeze([0, 95, 135, 175, 215, 255]);

/**
 * 24-bit colour to the nearest xterm-256 index; see the module note on CSP.
 * Both candidates are evaluated — the 6x6x6 cube and the greyscale ramp — and
 * the closer one wins, so pure black stays the cube's black rather than becoming
 * the ramp's near-black.
 */
export function quantizeRgb(red: number, green: number, blue: number): number {
  const target = [clamp(Math.round(red), 0, 255), clamp(Math.round(green), 0, 255), clamp(Math.round(blue), 0, 255)] as const;
  const distance = (candidate: readonly [number, number, number]): number =>
    (candidate[0] - target[0]) ** 2 + (candidate[1] - target[1]) ** 2 + (candidate[2] - target[2]) ** 2;
  const nearestLevel = (value: number): number => CUBE_LEVELS.reduce((best, level, index) => Math.abs(level - value) < Math.abs(CUBE_LEVELS[best]! - value) ? index : best, 0);
  const cubeIndex = [nearestLevel(target[0]), nearestLevel(target[1]), nearestLevel(target[2])] as const;
  const cube = 16 + cubeIndex[0] * 36 + cubeIndex[1] * 6 + cubeIndex[2];
  const cubeColor = [CUBE_LEVELS[cubeIndex[0]]!, CUBE_LEVELS[cubeIndex[1]]!, CUBE_LEVELS[cubeIndex[2]]!] as const;
  const greyLevel = clamp(Math.round(((target[0] + target[1] + target[2]) / 3 - 8) / 10), 0, 23);
  const greyValue = 8 + greyLevel * 10;
  return distance([greyValue, greyValue, greyValue]) < distance(cubeColor) ? 232 + greyLevel : cube;
}

export function terminalRunClassName(cell: TerminalCell, cursor: boolean): string {
  const inverse = (cell.attr & ATTR_INVERSE) !== 0;
  const foreground = inverse ? cell.bg : cell.fg;
  const background = inverse ? cell.fg : cell.bg;
  const names: string[] = [];
  if (foreground !== DEFAULT_COLOR) names.push(`wb-tf${foreground}`);
  else if (inverse) names.push("wb-tf-default-inverse");
  if (background !== DEFAULT_COLOR) names.push(`wb-tb${background}`);
  else if (inverse) names.push("wb-tb-default-inverse");
  if ((cell.attr & ATTR_BOLD) !== 0) names.push("is-bold");
  if ((cell.attr & ATTR_DIM) !== 0) names.push("is-dim");
  if ((cell.attr & ATTR_ITALIC) !== 0) names.push("is-italic");
  if ((cell.attr & ATTR_UNDERLINE) !== 0) names.push("is-underline");
  if ((cell.attr & ATTR_INVISIBLE) !== 0) names.push("is-invisible");
  if ((cell.attr & ATTR_STRIKE) !== 0) names.push("is-strike");
  if (cursor) names.push("is-cursor");
  return names.join(" ");
}

function renderLine(cells: readonly TerminalCell[], key: string, cursorColumn: number): TerminalLine {
  const runs: TerminalRun[] = [];
  let text = "";
  let className: string | undefined;
  const flush = (): void => {
    if (text.length === 0 || className === undefined) return;
    runs.push(Object.freeze({ text, className }));
    text = "";
  };
  const lastPainted = lastMeaningfulColumn(cells, cursorColumn);
  for (let column = 0; column <= lastPainted; column++) {
    const cell = cells[column]!;
    const nextClassName = terminalRunClassName(cell, column === cursorColumn);
    if (className === undefined) className = nextClassName;
    else if (nextClassName !== className) { flush(); className = nextClassName; }
    text += cell.char;
  }
  flush();
  return Object.freeze({ key, runs: Object.freeze(runs) });
}

/**
 * Trailing default-styled blanks are dropped so a row is not a full-width span
 * of spaces; a trailing background colour or the cursor keeps its column.
 */
function lastMeaningfulColumn(cells: readonly TerminalCell[], cursorColumn: number): number {
  let last = cursorColumn;
  for (let column = cells.length - 1; column >= 0; column--) {
    const cell = cells[column]!;
    if (cell.char !== " " || cell.bg !== DEFAULT_COLOR || (cell.attr & (ATTR_INVERSE | ATTR_UNDERLINE | ATTR_STRIKE)) !== 0) {
      last = Math.max(last, column);
      break;
    }
  }
  return Math.min(last, cells.length - 1);
}

function parseParameters(raw: string): readonly number[] {
  if (raw.length === 0) return [];
  return raw
    .split(";")
    .slice(0, MAX_PARAMETERS)
    // Sub-parameters (`38:5:n`) are accepted by taking the leading value, which
    // is what the colour handler above expects.
    .map((part) => {
      const value = Number.parseInt(part.split(":")[0] ?? "", 10);
      return Number.isFinite(value) ? value : 0;
    });
}

function blankCell(): TerminalCell {
  return { char: " ", fg: DEFAULT_COLOR, bg: DEFAULT_COLOR, attr: 0 };
}

function blankLine(columns: number): TerminalCell[] {
  return Array.from({ length: columns }, blankCell);
}

function resetCell(cell: TerminalCell, background: number): void {
  cell.char = " ";
  cell.fg = DEFAULT_COLOR;
  cell.bg = background;
  cell.attr = 0;
}

function resizeLine(line: TerminalCell[], columns: number): void {
  while (line.length > columns) line.pop();
  while (line.length < columns) line.push(blankCell());
}

function clamp(value: number, minimum: number, maximum: number): number {
  return Math.min(Math.max(value, minimum), maximum);
}

function boundedSize(value: number, minimum: number, maximum: number): number {
  if (!Number.isFinite(value)) return minimum;
  return clamp(Math.floor(value), minimum, maximum);
}
