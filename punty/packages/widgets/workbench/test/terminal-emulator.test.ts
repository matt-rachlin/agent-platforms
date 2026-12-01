import { describe, expect, it } from "vitest";
import {
  DEFAULT_COLOR,
  TerminalEmulator,
  quantizeRgb,
} from "../src/terminal/emulator.ts";
import { encodeTerminalKey, encodeTerminalPaste } from "../src/terminal/keyboard.ts";
import { describeExitReason } from "../src/widgets/terminal.tsx";

const ESC = "\u001b";
const BEL = "\u0007";

/** The rendered text of one visible row, cursor cell included. */
function row(emulator: TerminalEmulator, index: number): string {
  const snapshot = emulator.snapshot();
  const line = snapshot.lines.at(snapshot.lines.length - emulator.rows + index);
  return (line?.runs ?? []).map((run) => run.text).join("");
}

function classes(emulator: TerminalEmulator, index: number): readonly string[] {
  const snapshot = emulator.snapshot();
  const line = snapshot.lines.at(snapshot.lines.length - emulator.rows + index);
  return (line?.runs ?? []).map((run) => run.className);
}

describe("terminal emulator", () => {
  it("prints text, wraps at the column boundary and honours CR/LF/BS/TAB", () => {
    const emulator = new TerminalEmulator({ columns: 10, rows: 4 });
    emulator.writeText("hello\r\nworld");
    expect(emulator.screenText()[0]).toBe("hello");
    expect(emulator.screenText()[1]).toBe("world");

    emulator.writeText("\b\b!");
    expect(emulator.screenText()[1]).toBe("wor!d");

    emulator.writeText("\r\n0123456789abc");
    expect(emulator.screenText()[2]).toBe("0123456789");
    expect(emulator.screenText()[3]).toBe("abc");

    const tabbed = new TerminalEmulator({ columns: 20, rows: 2 });
    tabbed.writeText("a\tb");
    expect(tabbed.screenText()[0]).toBe("a       b");
  });

  it("applies SGR colour and attributes as class runs, including 256-colour and inverse", () => {
    const emulator = new TerminalEmulator({ columns: 30, rows: 2 });
    emulator.writeText(`${ESC}[31mred${ESC}[0m plain${ESC}[1;38;5;208mbold-orange${ESC}[0m`);
    const runs = emulator.snapshot().lines.at(-2)?.runs ?? [];
    expect(runs[0]).toEqual({ text: "red", className: "wb-tf1" });
    expect(runs[1]).toEqual({ text: " plain", className: "" });
    expect(runs[2]).toEqual({ text: "bold-orange", className: "wb-tf208 is-bold" });

    const inverse = new TerminalEmulator({ columns: 10, rows: 1 });
    inverse.writeText(`${ESC}[7mON`);
    expect(classes(inverse, 0)[0]).toContain("wb-tf-default-inverse");
    expect(classes(inverse, 0)[0]).toContain("wb-tb-default-inverse");
  });

  it("quantizes 24-bit colour into the palette the CSP-safe class set can express", () => {
    const emulator = new TerminalEmulator({ columns: 10, rows: 1 });
    emulator.writeText(`${ESC}[38;2;255;0;0mX`);
    expect(classes(emulator, 0)[0]).toBe(`wb-tf${quantizeRgb(255, 0, 0)}`);
    expect(quantizeRgb(255, 0, 0)).toBe(196);
    expect(quantizeRgb(0, 0, 0)).toBe(16);
    expect(quantizeRgb(128, 128, 128)).toBe(244);
  });

  it("moves the cursor, erases and scrolls the way a shell redraws a line", () => {
    const emulator = new TerminalEmulator({ columns: 12, rows: 3 });
    emulator.writeText("first line");
    emulator.writeText(`${ESC}[1;1H${ESC}[2Ksecond`);
    expect(emulator.screenText()[0]).toBe("second");

    emulator.writeText(`${ESC}[3;1Hbottom\n`);
    expect(emulator.screenText()[2]).toBe("");
    expect(emulator.screenText()[1]).toBe("bottom");
    // The scrolled-off row is kept as history, not lost.
    const snapshot = emulator.snapshot();
    expect(snapshot.lines.length).toBeGreaterThan(emulator.rows);
    expect(snapshot.lines[0]?.runs.map((run) => run.text).join("")).toBe("second");
  });

  it("consumes escapes it does not implement instead of printing them", () => {
    const emulator = new TerminalEmulator({ columns: 24, rows: 2 });
    // Bracketed paste, mouse reporting, an OSC title, a DCS string and a charset
    // selection: none of these may leave debris on the screen.
    emulator.writeText(`${ESC}[?2004h${ESC}[?1000h${ESC}]0;build${BEL}${ESC}Pq~~${ESC}\\${ESC}(Bready`);
    expect(emulator.screenText()[0]).toBe("ready");
    expect(emulator.snapshot().title).toBe("build");
    expect(emulator.snapshot().bracketedPaste).toBe(true);
  });

  it("hides the cursor, switches to the alternate screen and restores the primary one", () => {
    const emulator = new TerminalEmulator({ columns: 12, rows: 2 });
    emulator.writeText("primary");
    emulator.writeText(`${ESC}[?25l${ESC}[?1049h`);
    expect(emulator.snapshot().cursorVisible).toBe(false);
    expect(emulator.snapshot().alternateScreen).toBe(true);
    emulator.writeText("full-screen");
    expect(emulator.screenText()[0]).toBe("full-screen");
    emulator.writeText(`${ESC}[?1049l${ESC}[?25h`);
    expect(emulator.snapshot().alternateScreen).toBe(false);
    expect(emulator.screenText()[0]).toBe("primary");
  });

  it("answers cursor-position and device-attribute queries so a shell cannot stall", () => {
    const replies: string[] = [];
    const emulator = new TerminalEmulator({ columns: 20, rows: 4, onReply: (reply) => replies.push(reply) });
    emulator.writeText(`${ESC}[3;7H${ESC}[6n${ESC}[c`);
    expect(replies).toEqual([`${ESC}[3;7R`, `${ESC}[?6c`]);
  });

  it("decodes UTF-8 split across socket frames", () => {
    const emulator = new TerminalEmulator({ columns: 10, rows: 1 });
    const bytes = new TextEncoder().encode("é✓");
    emulator.write(bytes.subarray(0, 1));
    emulator.write(bytes.subarray(1));
    expect(emulator.screenText()[0]).toBe("é✓");
  });

  it("bounds scrollback and keeps blank cells free of styling", () => {
    const emulator = new TerminalEmulator({ columns: 8, rows: 2, scrollbackLimit: 3 });
    for (let index = 0; index < 20; index++) emulator.writeText(`row${index}\r\n`);
    const snapshot = emulator.snapshot();
    expect(snapshot.lines.length).toBe(3 + 2);
    const blank = new TerminalEmulator({ columns: 4, rows: 1 });
    expect(blank.snapshot().lines[0]?.runs.map((run) => run.className)).toEqual(["is-cursor"]);
    expect(DEFAULT_COLOR).toBe(-1);
  });

  it("resizes without losing the screen and clamps to the protocol's bounds", () => {
    const emulator = new TerminalEmulator({ columns: 20, rows: 4 });
    emulator.writeText("keep me");
    emulator.resize(40, 8);
    expect(emulator.columns).toBe(40);
    expect(emulator.rows).toBe(8);
    expect(emulator.screenText()[0]).toBe("keep me");
    emulator.resize(10_000, 10_000);
    expect(emulator.columns).toBe(500);
    expect(emulator.rows).toBe(200);
  });
});

describe("terminal keyboard", () => {
  const key = (over: Partial<Parameters<typeof encodeTerminalKey>[0]>) =>
    encodeTerminalKey({ key: "a", ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, ...over }, false);

  it("encodes ordinary keys, control chords and named keys", () => {
    expect(key({ key: "a" })).toBe("a");
    expect(key({ key: "c", ctrlKey: true })).toBe("\u0003");
    expect(key({ key: "Enter" })).toBe("\r");
    expect(key({ key: "Backspace" })).toBe("\u007f");
    expect(key({ key: "Tab" })).toBe("\t");
    expect(key({ key: "ArrowUp" })).toBe(`${ESC}[A`);
    expect(key({ key: "b", altKey: true })).toBe(`${ESC}b`);
  });

  it("uses application cursor keys only when the program asked for them", () => {
    const event = { key: "ArrowLeft", ctrlKey: false, altKey: false, metaKey: false, shiftKey: false };
    expect(encodeTerminalKey(event, false)).toBe(`${ESC}[D`);
    expect(encodeTerminalKey(event, true)).toBe(`${ESC}OD`);
  });

  it("leaves the clipboard and desktop chords to the browser", () => {
    expect(key({ key: "c", ctrlKey: true, shiftKey: true })).toBeUndefined();
    expect(key({ key: "v", ctrlKey: true, shiftKey: true })).toBeUndefined();
    expect(key({ key: "a", metaKey: true })).toBeUndefined();
    expect(key({ key: "Shift" })).toBeUndefined();
  });

  it("normalizes pasted newlines and wraps only when bracketed paste is active", () => {
    expect(encodeTerminalPaste("one\r\ntwo\n", false)).toBe("one\rtwo\r");
    expect(encodeTerminalPaste("x", true)).toBe(`${ESC}[200~x${ESC}[201~`);
  });
});

describe("session exit reasons", () => {
  it("gives every control-plane reason a distinct operator meaning", () => {
    const reasons = [
      "exited", "operator_closed", "client_disconnect", "idle_timeout", "session_timeout",
      "output_limit_exceeded", "input_limit_exceeded", "input_stalled", "disk_limit_exceeded",
      "server_shutdown", "start_failed",
    ];
    const described = reasons.map(describeExitReason);
    expect(new Set(described).size).toBe(reasons.length);
    expect(describeExitReason("idle_timeout")).toContain("idle timeout");
    expect(describeExitReason("output_limit_exceeded")).toContain("output cap");
    expect(describeExitReason("client_disconnect")).toContain("cannot be reattached");
    // An unknown future reason is surfaced verbatim rather than swallowed.
    expect(describeExitReason("brand_new_reason")).toContain("brand_new_reason");
    expect(describeExitReason(undefined)).toContain("without a stated reason");
  });
});
