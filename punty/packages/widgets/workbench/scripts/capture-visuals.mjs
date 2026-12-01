import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDirectory = dirname(fileURLToPath(import.meta.url));
const repositoryRoot = resolve(scriptDirectory, "../../../..");
const rendererRoot = resolve(repositoryRoot, "apps/electron/dist/renderer");
const evidenceRoot = resolve(repositoryRoot, "docs/implementation/evidence/electron-workbench");
const chrome = process.env.CHROME_BIN ?? "/usr/bin/google-chrome";
const reportTimestamp = reproducibleTimestamp();
const updateVisualBaselines = process.env.UPDATE_VISUAL_BASELINES === "1";
const matrix = Object.freeze([
  { id: "default-2048x1152", scenario: "default", agents: 8, width: 2048, height: 1152 },
  { id: "default-1920x1080", scenario: "default", agents: 8, width: 1920, height: 1080 },
  { id: "default-1600x900", scenario: "default", agents: 8, width: 1600, height: 900 },
  { id: "default-1380x800", scenario: "default", agents: 8, width: 1380, height: 800 },
  { id: "narrow-1280x900", scenario: "default", agents: 8, width: 1280, height: 900 },
  { id: "narrow-1024x768", scenario: "default", agents: 8, width: 1024, height: 768 },
  // The smallest three-column viewport: every configuration tab must still be
  // on screen and hit-testable here. At 960x650 the trailing tab used to land
  // at x=983, outside the window, with no page scrollbar to reach it.
  { id: "narrow-960x650", scenario: "default", agents: 8, width: 960, height: 650 },
  // Below the three-column minimum the workbench reflows to one column.
  { id: "reflow-900x700", scenario: "default", agents: 8, width: 900, height: 700 },
  { id: "wide-2560x1440", scenario: "default", agents: 8, width: 2560, height: 1440 },
  { id: "scale-125-1600x900", scenario: "default", agents: 8, width: 1600, height: 900, deviceScaleFactor: 1.25 },
  { id: "scale-150-1600x900", scenario: "default", agents: 8, width: 1600, height: 900, deviceScaleFactor: 1.5 },
  { id: "text-scale-200-2048x1152", scenario: "default", agents: 8, width: 2048, height: 1152, textScale: 2 },
  { id: "reduced-motion-1600x900", scenario: "default", agents: 8, width: 1600, height: 900, mediaFeature: "prefers-reduced-motion", mediaValue: "reduce" },
  { id: "reduced-transparency-1600x900", scenario: "palette", agents: 8, width: 1600, height: 900, action: "slash-key", mediaFeature: "prefers-reduced-transparency", mediaValue: "reduce" },
  { id: "forced-colors-1600x900", scenario: "default", agents: 8, width: 1600, height: 900, mediaFeature: "forced-colors", mediaValue: "active" },
  { id: "agents-20-2048x1152", scenario: "default", agents: 20, width: 2048, height: 1152 },
  { id: "agents-100-2048x1152", scenario: "default", agents: 100, width: 2048, height: 1152 },
  { id: "skills-2048x1152", scenario: "skills", agents: 8, width: 2048, height: 1152 },
  { id: "hooks-2048x1152", scenario: "hooks", agents: 8, width: 2048, height: 1152 },
  { id: "skill-editor-2048x1152", scenario: "skill-editor", agents: 8, width: 2048, height: 1152 },
  { id: "hook-editor-1600x900", scenario: "hook-editor", agents: 8, width: 1600, height: 900 },
  { id: "palette-keyboard-2048x1152", scenario: "palette", agents: 8, width: 2048, height: 1152, action: "slash-key" },
  { id: "palette-mouse-1600x900", scenario: "skills", agents: 8, width: 1600, height: 900, action: "skill-button" },
  { id: "long-content-1600x900", scenario: "long", agents: 20, width: 1600, height: 900 },
  { id: "delegated-scope-1600x900", scenario: "delegated", agents: 8, width: 1600, height: 900 },
  { id: "filter-empty-1600x900", scenario: "default", agents: 8, width: 1600, height: 900, action: "empty-filter" },
  { id: "disabled-provider-1600x900", scenario: "disabled-provider", agents: 8, width: 1600, height: 900 },
  { id: "empty-1600x900", scenario: "empty", agents: 8, width: 1600, height: 900 },
  { id: "stale-1600x900", scenario: "stale", agents: 8, width: 1600, height: 900 },
  { id: "approval-1600x900", scenario: "approval", agents: 8, width: 1600, height: 900 },
  { id: "git-conflict-1600x900", scenario: "git-conflict", agents: 8, width: 1600, height: 900 },
]);

/*
 * Continuous containment sweep. The screenshot matrix samples a handful of
 * sizes, so a composer that clipped its own action row at every viewport below
 * 690px survived a width-only guard. This sweep walks heights and widths across
 * the whole range a window can actually have — including the 1260x657 the app
 * launches at on a tiling compositor — and asserts that the composer never
 * clips its own content and never pushes Send or the action row outside itself.
 */
const containmentSweep = Object.freeze({
  scenario: "default",
  agents: 8,
  passes: Object.freeze([
    Object.freeze({ id: "height-1260", width: 1260, from: 600, to: 1200, step: 20, axis: "height" }),
    Object.freeze({ id: "height-1000", width: 1000, from: 600, to: 1200, step: 50, axis: "height" }),
    Object.freeze({ id: "height-1920", width: 1920, from: 600, to: 1200, step: 50, axis: "height" }),
    Object.freeze({ id: "width-657", height: 657, from: 700, to: 2048, step: 64, axis: "width" }),
    Object.freeze({ id: "width-900", height: 900, from: 700, to: 2048, step: 64, axis: "width" }),
  ]),
});

const CONTAINMENT_EXPRESSION = `(() => {
  const composer = document.querySelector(".wb-composer");
  if (composer === null) return { present: false };
  const box = composer.getBoundingClientRect();
  const send = composer.querySelector(".wb-send");
  const tools = composer.querySelector(".wb-composer-tools button:last-child");
  const outside = (element) => {
    if (element === null) return "missing";
    const rect = element.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return "collapsed";
    return rect.bottom <= box.bottom + 1 && rect.top >= box.top - 1 && rect.right <= box.right + 1 && rect.left >= box.left - 1
      ? null
      : "clipped by " + Math.round(Math.max(rect.bottom - box.bottom, box.top - rect.top, rect.right - box.right, box.left - rect.left)) + "px";
  };
  return {
    present: true,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    clientHeight: composer.clientHeight,
    scrollHeight: composer.scrollHeight,
    selfContained: composer.scrollHeight <= composer.clientHeight,
    send: outside(send),
    actionRow: outside(tools),
  };
})()`;

async function captureAll() {
  await mkdir(evidenceRoot, { recursive: true });
  const profileRoot = await mkdtemp(join(tmpdir(), "punty-visual-"));
  const candidateRoot = resolve(profileRoot, "captures");
  await mkdir(candidateRoot, { recursive: true });
  const baselineReport = updateVisualBaselines ? undefined : await readBaselineReport();
  const server = createServer(async (request, response) => {
  try {
    const requested = decodeURIComponent(new URL(request.url ?? "/", "http://127.0.0.1").pathname);
    const baselinePrefix = "/__visual_baseline__/";
    const root = requested.startsWith(baselinePrefix) ? evidenceRoot : rendererRoot;
    const relativeRequest = requested.startsWith(baselinePrefix) ? requested.slice(baselinePrefix.length) : requested === "/" ? "index.html" : requested.slice(1);
    const candidate = resolve(root, relativeRequest);
    if (candidate !== root && !candidate.startsWith(`${root}${sep}`)) throw new Error("Path rejected");
    const body = await readFile(candidate);
    response.writeHead(200, { "Content-Type": mediaType(candidate), "Cache-Control": "no-store" });
    response.end(body);
  } catch {
    response.writeHead(404, { "Content-Type": "text/plain" });
    response.end("Not found");
  }
  });

try {
  await new Promise((resolveListen, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolveListen);
  });
  const address = server.address();
  if (address === null || typeof address === "string") throw new Error("Static server did not bind an IP port");
  const browser = await launchChrome(profileRoot);
  const target = await getPageTarget(browser.port);
  const cdp = await CdpClient.connect(target.webSocketDebuggerUrl);
  const results = [];
  try {
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Network.enable");
    await cdp.send("Network.setCacheDisabled", { cacheDisabled: true });
    for (const capture of matrix) {
      const screenshot = resolve(candidateRoot, `${capture.id}.png`);
      const query = new URLSearchParams({ fixture: capture.scenario, agents: String(capture.agents), ...(capture.action === undefined ? {} : { action: capture.action }), ...(capture.textScale === undefined ? {} : { textScale: String(capture.textScale * 100) }) });
      const url = `http://127.0.0.1:${address.port}/?${query.toString()}`;
      await cdp.send("Emulation.setDeviceMetricsOverride", { width: capture.width, height: capture.height, deviceScaleFactor: capture.deviceScaleFactor ?? 1, mobile: false, screenWidth: capture.width, screenHeight: capture.height });
      await cdp.send("Emulation.setPageScaleFactor", { pageScaleFactor: 1 });
      const emulationUnsupported = await emulateMedia(cdp, capture);
      const loaded = cdp.once("Page.loadEventFired");
      await cdp.send("Page.navigate", { url });
      await loaded;
      await waitForQaReady(cdp);
      if (capture.action === "slash-key") {
        await cdp.send("Input.dispatchKeyEvent", { type: "keyDown", key: "/", code: "Slash", text: "/", windowsVirtualKeyCode: 191 });
        await cdp.send("Input.dispatchKeyEvent", { type: "keyUp", key: "/", code: "Slash", windowsVirtualKeyCode: 191 });
        await waitForExpression(cdp, "document.querySelector(\"[aria-label='Skill command palette']\") !== null", "keyboard-opened Skill palette");
      } else if (capture.action === "skill-button") {
        await cdp.send("Runtime.evaluate", { expression: "document.querySelector('.wb-composer-tools button:last-child')?.click()" });
        await waitForExpression(cdp, "document.querySelector(\"[aria-label='Skill command palette']\") !== null", "mouse-opened Skill palette");
      } else if (capture.action === "empty-filter") {
        await cdp.send("Runtime.evaluate", { expression: "[...document.querySelectorAll('.wb-filter-bar button')].find((button) => button.textContent?.trim() === 'Approval')?.click()" });
        await waitForExpression(cdp, "document.querySelector('.wb-message-list > .wb-empty-state') !== null", "empty transcript filter state");
      }
      const evaluation = await cdp.send("Runtime.evaluate", { expression: "document.querySelector('#workbench-qa-metrics')?.textContent ?? ''", returnByValue: true });
      const metrics = JSON.parse(evaluation.result.value);
      const unsupported = emulationUnsupported ?? mediaMismatch(capture, metrics);
      validateCapture(capture, metrics, unsupported);
      const captured = await cdp.send("Page.captureScreenshot", { format: "png", fromSurface: true, captureBeyondViewport: false });
      await writeFile(screenshot, Buffer.from(captured.data, "base64"));
      const result = Object.freeze({ ...capture, screenshot: relative(repositoryRoot, resolve(evidenceRoot, `${capture.id}.png`)), ...(unsupported === undefined ? {} : { unsupported }), metrics });
      if (!updateVisualBaselines) {
        const baseline = baselineReport.captures.find((candidate) => candidate.id === capture.id);
        if (baseline === undefined) throw new Error(`${capture.id}: committed structural baseline is missing; use UPDATE_VISUAL_BASELINES=1 to create it intentionally`);
        const structural = structuralDifferences(baseline, result);
        if (structural.length > 0) throw new Error(`${capture.id}: structural baseline drift: ${structural.slice(0, 8).join("; ")}`);
        const pixel = await compareScreenshotPixels(cdp, captured.data, `http://127.0.0.1:${address.port}/__visual_baseline__/${encodeURIComponent(capture.id)}.png`);
        if (pixel.width !== pixel.baselineWidth || pixel.height !== pixel.baselineHeight) throw new Error(`${capture.id}: pixel baseline dimensions changed from ${pixel.baselineWidth}x${pixel.baselineHeight} to ${pixel.width}x${pixel.height}`);
        if (pixel.differingPixels !== 0) throw new Error(`${capture.id}: pixel baseline drift (${pixel.differingPixels} differing pixels, maximum channel delta ${pixel.maximumChannelDelta})`);
      }
      results.push(result);
      process.stdout.write(`captured ${capture.id}\n`);
    }
    if (!updateVisualBaselines) validateBaselineInventory(baselineReport, results);
    const sweep = await runContainmentSweep(cdp, `http://127.0.0.1:${address.port}`);
    const comparison = Object.freeze({ result: "pass", pixel: Object.freeze({ algorithm: "exact-rgba", captures: results.length, differingPixels: 0 }), structural: Object.freeze({ algorithm: "exact-json-values", captures: results.length, differences: 0 }) });
    const report = Object.freeze({ generatedAt: reportTimestamp, renderer: relative(repositoryRoot, rendererRoot), comparison, containmentSweep: sweep, unsupportedCapabilities: Object.freeze(results.flatMap((result) => result.unsupported === undefined ? [] : [{ capture: result.id, reason: result.unsupported }])), captures: Object.freeze(results) });
    await writeFile(resolve(candidateRoot, "metrics.json"), `${JSON.stringify(report, null, 2)}\n`, "utf8");
    if (updateVisualBaselines) {
      for (const result of results) await copyFile(resolve(candidateRoot, `${result.id}.png`), resolve(evidenceRoot, `${result.id}.png`));
      await copyFile(resolve(candidateRoot, "metrics.json"), resolve(evidenceRoot, "metrics.json"));
      process.stdout.write(`updated ${results.length} visual baselines\n`);
    } else {
      process.stdout.write(`verified ${results.length} exact pixel and structural baselines\n`);
    }
  } finally {
    await cdp.send("Browser.close").catch(() => undefined);
    cdp.close();
    if (browser.child.exitCode === null) browser.child.kill("SIGTERM");
    await waitForExit(browser.child);
  }
} finally {
  await new Promise((resolveClose) => server.close(resolveClose));
  await rm(profileRoot, { recursive: true, force: true });
}
}

async function runContainmentSweep(cdp, origin) {
  const url = `${origin}/?fixture=${containmentSweep.scenario}&agents=${containmentSweep.agents}`;
  const first = containmentSweep.passes[0];
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: first.axis === "height" ? first.width : first.from, height: first.axis === "height" ? first.from : first.height, deviceScaleFactor: 1, mobile: false });
  const loaded = cdp.once("Page.loadEventFired");
  await cdp.send("Page.navigate", { url });
  await loaded;
  // Not `waitForQaReady`: the QA blob deliberately declines to measure below
  // 680px of viewport height, which is precisely the band this sweep exists to
  // cover. The composer element itself is the readiness signal here.
  await waitForExpression(cdp, "document.querySelector('.wb-composer .wb-send') !== null", "composer containment sweep renderer");
  const failures = [];
  let steps = 0;
  for (const pass of containmentSweep.passes) {
    for (let value = pass.from; value <= pass.to; value += pass.step) {
      const width = pass.axis === "height" ? pass.width : value;
      const height = pass.axis === "height" ? value : pass.height;
      await cdp.send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false, screenWidth: width, screenHeight: height });
      const measurement = await settledContainment(cdp, width, height);
      steps++;
      const problems = [
        ...(measurement.present ? [] : ["composer missing"]),
        ...(measurement.selfContained === false ? [`composer clips its own content (client ${measurement.clientHeight} < scroll ${measurement.scrollHeight})`] : []),
        ...(measurement.send === null || measurement.send === undefined ? [] : [`Send ${measurement.send}`]),
        ...(measurement.actionRow === null || measurement.actionRow === undefined ? [] : [`action row ${measurement.actionRow}`]),
      ];
      if (problems.length > 0) failures.push(`${width}x${height}: ${problems.join("; ")}`);
    }
  }
  if (failures.length > 0) throw new Error(`composer containment sweep failed at ${failures.length} of ${steps} viewport sizes: ${failures.slice(0, 6).join(" | ")}`);
  process.stdout.write(`verified composer containment across ${steps} viewport sizes\n`);
  return Object.freeze({
    scenario: containmentSweep.scenario,
    steps,
    failures: 0,
    passes: Object.freeze(containmentSweep.passes.map((pass) => Object.freeze({ ...pass }))),
  });
}

/** Resizes are asynchronous: re-read until the viewport reports the new size. */
async function settledContainment(cdp, width, height) {
  let measurement = { present: false };
  for (let attempt = 0; attempt < 40; attempt++) {
    await delay(25);
    const evaluation = await cdp.send("Runtime.evaluate", { expression: CONTAINMENT_EXPRESSION, returnByValue: true });
    measurement = evaluation.result.value;
    if (measurement.present && measurement.viewport.width === width && measurement.viewport.height === height) return measurement;
  }
  throw new Error(`viewport did not settle at ${width}x${height}`);
}

async function launchChrome(profile) {
  const child = spawn(chrome, [
    "--headless=new",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-sync",
    "--metrics-recording-only",
    "--mute-audio",
    "--remote-debugging-port=0",
    `--user-data-dir=${profile}`,
    "about:blank",
  ], { stdio: "ignore" });
  const activePortFile = join(profile, "DevToolsActivePort");
  for (let attempt = 0; attempt < 200; attempt++) {
    if (child.exitCode !== null) throw new Error(`Chrome exited ${child.exitCode} before DevTools became ready`);
    try {
      const [port] = (await readFile(activePortFile, "utf8")).trim().split("\n");
      if (port !== undefined && Number.isInteger(Number(port))) return { child, port: Number(port) };
    } catch (error) {
      if (!(error && typeof error === "object" && error.code === "ENOENT")) throw error;
    }
    await delay(25);
  }
  child.kill("SIGTERM");
  throw new Error("Chrome DevTools did not become ready");
}

async function getPageTarget(port) {
  const response = await fetch(`http://127.0.0.1:${port}/json/list`);
  const targets = await response.json();
  const target = targets.find((candidate) => candidate.type === "page");
  if (target?.webSocketDebuggerUrl === undefined) throw new Error("Chrome exposed no inspectable page target");
  return target;
}

async function waitForQaReady(cdp) {
  for (let attempt = 0; attempt < 200; attempt++) {
    const evaluation = await cdp.send("Runtime.evaluate", { expression: "document.documentElement.dataset.qaReady === 'true' && (document.querySelector('#workbench-qa-metrics')?.textContent.length ?? 0) > 0", returnByValue: true });
    if (evaluation.result.value === true) return;
    await delay(25);
  }
  throw new Error("Renderer did not publish visual QA metrics");
}

async function waitForExpression(cdp, expression, label) {
  for (let attempt = 0; attempt < 200; attempt++) {
    const evaluation = await cdp.send("Runtime.evaluate", { expression, returnByValue: true });
    if (evaluation.result.value === true) { await delay(50); return; }
    await delay(25);
  }
  throw new Error(`${label} did not become ready`);
}

async function readBaselineReport() {
  try {
    return JSON.parse(await readFile(resolve(evidenceRoot, "metrics.json"), "utf8"));
  } catch (error) {
    if (error && typeof error === "object" && error.code === "ENOENT") {
      throw new Error("Committed visual metrics baseline is missing; use UPDATE_VISUAL_BASELINES=1 to create it intentionally");
    }
    throw error;
  }
}

function validateBaselineInventory(baselineReport, results) {
  if (!Array.isArray(baselineReport?.captures)) throw new Error("Committed visual metrics baseline has no capture inventory");
  const expected = results.map((result) => result.id).sort();
  const actual = baselineReport.captures.map((result) => result.id).sort();
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    throw new Error(`Committed visual baseline inventory drift: expected ${expected.join(", ")}; found ${actual.join(", ")}`);
  }
}

function structuralDifferences(expected, actual, path = "$", differences = []) {
  if (differences.length >= 16) return differences;
  if (Object.is(expected, actual)) return differences;
  if (Array.isArray(expected) || Array.isArray(actual)) {
    if (!Array.isArray(expected) || !Array.isArray(actual)) {
      differences.push(`${path} type changed`);
      return differences;
    }
    if (expected.length !== actual.length) differences.push(`${path}.length ${expected.length} -> ${actual.length}`);
    for (let index = 0; index < Math.max(expected.length, actual.length); index++) structuralDifferences(expected[index], actual[index], `${path}[${index}]`, differences);
    return differences;
  }
  if (expected !== null && actual !== null && typeof expected === "object" && typeof actual === "object") {
    const keys = [...new Set([...Object.keys(expected), ...Object.keys(actual)])].sort();
    for (const key of keys) structuralDifferences(expected[key], actual[key], `${path}.${key}`, differences);
    return differences;
  }
  differences.push(`${path} ${JSON.stringify(expected)} -> ${JSON.stringify(actual)}`);
  return differences;
}

async function compareScreenshotPixels(cdp, candidateBase64, baselineUrl) {
  const evaluation = await cdp.send("Runtime.evaluate", {
    expression: `(${async function compare(candidate, baseline) {
      const binary = atob(candidate);
      const bytes = new Uint8Array(binary.length);
      for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index);
      const candidateImage = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
      const baselineResponse = await fetch(baseline, { cache: "no-store", redirect: "error" });
      if (!baselineResponse.ok) throw new Error(`baseline request failed with ${baselineResponse.status}`);
      const baselineImage = await createImageBitmap(await baselineResponse.blob());
      const canvas = document.createElement("canvas");
      canvas.width = candidateImage.width;
      canvas.height = candidateImage.height;
      const context = canvas.getContext("2d", { willReadFrequently: true });
      if (context === null) throw new Error("2D comparison context unavailable");
      context.drawImage(candidateImage, 0, 0);
      const candidatePixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
      if (candidateImage.width !== baselineImage.width || candidateImage.height !== baselineImage.height) {
        return { width: candidateImage.width, height: candidateImage.height, baselineWidth: baselineImage.width, baselineHeight: baselineImage.height, differingPixels: -1, maximumChannelDelta: 255 };
      }
      context.clearRect(0, 0, canvas.width, canvas.height);
      context.drawImage(baselineImage, 0, 0);
      const baselinePixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
      let differingPixels = 0;
      let maximumChannelDelta = 0;
      for (let offset = 0; offset < candidatePixels.length; offset += 4) {
        let differs = false;
        for (let channel = 0; channel < 4; channel++) {
          const delta = Math.abs(candidatePixels[offset + channel] - baselinePixels[offset + channel]);
          if (delta !== 0) differs = true;
          maximumChannelDelta = Math.max(maximumChannelDelta, delta);
        }
        if (differs) differingPixels++;
      }
      candidateImage.close();
      baselineImage.close();
      return { width: canvas.width, height: canvas.height, baselineWidth: canvas.width, baselineHeight: canvas.height, differingPixels, maximumChannelDelta };
    }})(${JSON.stringify(candidateBase64)}, ${JSON.stringify(baselineUrl)})`,
    awaitPromise: true,
    returnByValue: true,
  });
  if (evaluation.exceptionDetails !== undefined) throw new Error(`Pixel comparison failed: ${evaluation.exceptionDetails.exception?.description ?? evaluation.exceptionDetails.text}`);
  return evaluation.result.value;
}

class CdpClient {
  #socket;
  #nextId = 1;
  #pending = new Map();
  #events = new Map();

  static async connect(url) {
    const socket = new WebSocket(url);
    await new Promise((resolveOpen, reject) => {
      socket.addEventListener("open", resolveOpen, { once: true });
      socket.addEventListener("error", reject, { once: true });
    });
    return new CdpClient(socket);
  }

  constructor(socket) {
    this.#socket = socket;
    socket.addEventListener("message", (message) => {
      const payload = JSON.parse(String(message.data));
      if (payload.id !== undefined) {
        const pending = this.#pending.get(payload.id);
        if (pending === undefined) return;
        this.#pending.delete(payload.id);
        if (payload.error === undefined) pending.resolve(payload.result ?? {});
        else pending.reject(new Error(`${payload.error.code}: ${payload.error.message}`));
        return;
      }
      const listeners = this.#events.get(payload.method) ?? [];
      this.#events.delete(payload.method);
      for (const listener of listeners) listener(payload.params ?? {});
    });
    socket.addEventListener("close", () => {
      for (const pending of this.#pending.values()) pending.reject(new Error("Chrome DevTools connection closed"));
      this.#pending.clear();
    });
  }

  send(method, params = {}) {
    const id = this.#nextId++;
    return new Promise((resolveSend, reject) => {
      this.#pending.set(id, { resolve: resolveSend, reject: reject });
      this.#socket.send(JSON.stringify({ id, method, params }));
    });
  }

  once(method) {
    return new Promise((resolveEvent) => {
      const listeners = this.#events.get(method) ?? [];
      listeners.push(resolveEvent);
      this.#events.set(method, listeners);
    });
  }

  close() { this.#socket.close(); }
}

function delay(milliseconds) { return new Promise((resolveDelay) => setTimeout(resolveDelay, milliseconds)); }

function waitForExit(child) {
  if (child.exitCode !== null) return Promise.resolve();
  return Promise.race([
    new Promise((resolveExit) => child.once("exit", resolveExit)),
    delay(1000),
  ]);
}

async function emulateMedia(cdp, capture) {
  if (capture.mediaFeature === undefined) {
    await cdp.send("Emulation.setEmulatedMedia", { media: "screen", features: [] });
    return undefined;
  }
  try {
    await cdp.send("Emulation.setEmulatedMedia", { media: "screen", features: [{ name: capture.mediaFeature, value: capture.mediaValue }] });
    return undefined;
  } catch (error) {
    await cdp.send("Emulation.setEmulatedMedia", { media: "screen", features: [] });
    return `Chrome DevTools cannot emulate ${capture.mediaFeature}: ${error instanceof Error ? error.message : "unknown error"}`;
  }
}

function mediaMismatch(capture, metrics) {
  if (capture.mediaFeature === undefined) return undefined;
  const key = ({ "prefers-reduced-motion": "reducedMotion", "prefers-reduced-transparency": "reducedTransparency", "forced-colors": "forcedColors" })[capture.mediaFeature];
  return key !== undefined && metrics.display[key] !== true ? `Chrome accepted ${capture.mediaFeature} emulation but matchMedia did not expose the requested state` : undefined;
}

/**
 * The declared display-scale contract in workbench.css. An explicit
 * accessibility scale always wins; otherwise the scale steps with the viewport
 * so 6-11px rails stay legible on a large display.
 */
function expectedTextScale(capture) {
  if (capture.textScale !== undefined) return capture.textScale;
  if (capture.width >= 2200 && capture.height >= 1200) return 1.25;
  if (capture.width >= 1680 && capture.height >= 900) return 1.12;
  return 1;
}

/** Matches `--wb-column-*-min` plus gaps and app padding in workbench.css. */
const THREE_COLUMN_MIN_WIDTH = 940;
/** Matches `--wb-workbench-min-height`: below it the columns scroll, not clip. */
const WORKBENCH_MIN_HEIGHT = 660;

function validateCapture(capture, metrics, unsupported) {
  const failures = [];
  const threeColumn = capture.width >= THREE_COLUMN_MIN_WIDTH;
  if (metrics.viewport.width !== capture.width || metrics.viewport.height !== capture.height) failures.push(`viewport ${metrics.viewport.width}x${metrics.viewport.height}`);
  if (!metrics.noBodyOverflow) failures.push("body overflow");
  if (!metrics.noPageOverflow) failures.push("page overflow");
  // Regression guards: the composer footer was clipped by its slot at every
  // width, and the trailing configuration tabs were unreachable below 1380px —
  // and again, after that fix, below ~1000px.
  for (const [name, control] of Object.entries({ composerSend: metrics.requiredControls.composerSend, composerSkill: metrics.requiredControls.composerSkill, configurationLastTab: metrics.requiredControls.configurationLastTab })) {
    // In the reflowed single column the rails are reached by ordinary vertical
    // scrolling, so containment is asserted against the owning panel there.
    const contained = threeColumn || name !== "configurationLastTab" ? control.contained : control.containedInContainer;
    if (!control.present || !control.visible || !contained) failures.push(`${name} clipped or missing ${JSON.stringify(control)}`);
  }
  if (metrics.diagnostics !== 0) failures.push(`${metrics.diagnostics} layout diagnostics`);
  if (metrics.widgets < 14) failures.push(`only ${metrics.widgets} widgets`);
  if (metrics.accessibility.engine !== "deterministic-dom-contract-v1") failures.push("accessibility scan contract missing");
  if (metrics.accessibility.violationCount !== 0) failures.push(`${metrics.accessibility.violationCount} accessibility violations: ${metrics.accessibility.violations.join("; ")}`);
  if (Math.abs(metrics.display.deviceScaleFactor - (capture.deviceScaleFactor ?? 1)) > 0.01) failures.push(`device scale ${metrics.display.deviceScaleFactor}`);
  if (Math.abs(metrics.display.pageScaleFactor - (capture.pageScaleFactor ?? 1)) > 0.01) failures.push(`page scale ${metrics.display.pageScaleFactor}`);
  if (Math.abs(metrics.display.textScaleFactor - expectedTextScale(capture)) > 0.01) failures.push(`text scale ${metrics.display.textScaleFactor} (expected ${expectedTextScale(capture)})`);
  if (JSON.stringify(metrics.tabs) !== JSON.stringify(["Tools", "KB", "Skills", "Agents", "Hooks", "Cron", "Settings"])) failures.push("configuration tabs changed");
  if (threeColumn) {
    const columnHeight = Math.max(metrics.app.height - 20, WORKBENCH_MIN_HEIGHT);
    for (const region of [metrics.left, metrics.center, metrics.right]) if (region === null || Math.abs(region.height - columnHeight) > 1) failures.push("column height mismatch");
    if (metrics.right !== null && metrics.right.x + metrics.right.width > capture.width) failures.push(`right column ends at ${metrics.right.x + metrics.right.width} outside a ${capture.width}px viewport`);
  } else {
    // Reflowed: one full-width column per rail, stacked in reading order. The
    // upper bound is the app content box; the lower bound allows the classic
    // scrollbar the vertical scroll port takes.
    const columnWidth = metrics.app.width - 20;
    for (const region of [metrics.left, metrics.center, metrics.right]) if (region === null || region.width > columnWidth + 1 || region.width < columnWidth - 20) failures.push(`reflowed column width mismatch ${JSON.stringify(region)}`);
    if (metrics.center !== null && metrics.right !== null && metrics.center.y >= metrics.right.y) failures.push("reflowed column order changed");
  }
  if (capture.id === "default-2048x1152" && metrics.agents.visible < 8) failures.push(`only ${metrics.agents.visible} of 8 agents visible`);
  if (capture.agents > 8 && metrics.agents.scrollHeight <= metrics.agents.clientHeight) failures.push(`${capture.agents}-agent list does not scroll internally`);
  if (capture.scenario === "long" && (metrics.content.taskRows < 8 || metrics.content.shellRows < 18 || metrics.content.transcriptRows < 40 || metrics.content.workspaceTreeRows < 70)) failures.push("long-task/many-shell/long-transcript/large-tree fixture incomplete");
  if (capture.scenario === "skills" && metrics.content.skillCards < 5) failures.push("Skills registry cards missing");
  if (capture.scenario === "hooks" && metrics.content.hookRows < 6) failures.push("Hook lifecycle rows missing");
  if ((capture.scenario === "skill-editor" || capture.scenario === "hook-editor") && metrics.content.lifecycleEditors !== 1) failures.push(`lifecycle editor count ${String(metrics.content.lifecycleEditors)}`);
  if (capture.scenario === "palette" && !metrics.content.paletteOpen) failures.push("keyboard-opened Skill palette missing");
  if (capture.action === "skill-button" && !metrics.content.paletteOpen) failures.push("mouse-opened Skill palette missing");
  if (capture.scenario === "approval" && metrics.content.approvals < 1) failures.push("approval card missing");
  if (capture.scenario === "git-conflict" && metrics.content.conflicts < 1) failures.push("Git conflict posture missing");
  if (capture.scenario === "stale" && metrics.content.projectionNotices < 8) failures.push("stale projection notices missing");
  if (capture.scenario === "empty" && metrics.content.emptyStates < 1) failures.push("empty transcript state missing");
  if (capture.scenario === "empty" && !metrics.content.transcriptEmpty) failures.push("empty transcript fixture did not render in the transcript");
  if (capture.scenario === "delegated" && !metrics.content.delegatedScope) failures.push("delegated-agent transcript scope missing");
  if (capture.action === "empty-filter" && !metrics.content.transcriptEmpty) failures.push("message filter did not produce an empty transcript state");
  if (capture.scenario === "disabled-provider" && !metrics.content.providerUnavailable) failures.push("disabled provider state missing");
  if (capture.mediaFeature === "prefers-reduced-transparency" && unsupported === undefined && metrics.display.paletteBackdropFilter !== "none") failures.push(`reduced transparency retained ${metrics.display.paletteBackdropFilter || "an unknown backdrop filter"}`);
  if (capture.mediaFeature === "prefers-reduced-motion" && unsupported === undefined && !metrics.display.reducedMotion) failures.push("reduced motion preference missing");
  if (capture.mediaFeature === "forced-colors" && unsupported === undefined && !metrics.display.forcedColors) failures.push("forced-colors preference missing");
  if (capture.textScale === 2 && metrics.scrollContainers.some((container) => !container.usable)) failures.push("200% text scale lost an internal scroll region");
  if (capture.textScale === 2) for (const [name, control] of Object.entries({ shellStateFilter: metrics.requiredControls.shellStateFilter, workspaceLoad: metrics.requiredControls.workspaceLoad })) if (!control.present || !control.visible || !control.contained) failures.push(`200% text scale lost or clipped ${name} ${JSON.stringify(control)}`);
  // Every consent-evidence row must be readable: the region either fits its
  // content or scrolls. It must never silently clip rows mid-glyph.
  if (capture.scenario === "approval" && (!metrics.requiredRegions.approvalEvidence.present || !metrics.requiredRegions.approvalEvidence.usable || !metrics.requiredRegions.approvalEvidence.fullyReachable)) failures.push(`approval evidence rows are not fully reachable ${JSON.stringify(metrics.requiredRegions.approvalEvidence)}`);
  // The card itself has overflow:hidden, so it must be sized to its own content.
  if (capture.scenario === "approval" && (!metrics.requiredRegions.approvalCard.present || metrics.requiredRegions.approvalCard.scrollHeight > metrics.requiredRegions.approvalCard.clientHeight + 1)) failures.push(`approval card clips its own content ${JSON.stringify(metrics.requiredRegions.approvalCard)}`);
  // Same contract for the composer: it hides its overflow, so its own content
  // must fit its own box in every captured size as well as in the sweep.
  if (!metrics.requiredRegions.composer.present || !metrics.requiredRegions.composer.usable || metrics.requiredRegions.composer.scrollHeight > metrics.requiredRegions.composer.clientHeight + 1) failures.push(`composer clips its own content ${JSON.stringify(metrics.requiredRegions.composer)}`);
  if (capture.scenario === "approval") for (const [name, control] of Object.entries({ approvalDeny: metrics.requiredControls.approvalDeny, approvalApprove: metrics.requiredControls.approvalApprove })) if (!control.present || !control.visible || !control.containedInContainer || (control.contrastRatio ?? 0) < 4.5) failures.push(`${name} control contrast/card containment ${String(control.contrastRatio)} ${JSON.stringify(control)}`);
  if (failures.length > 0) throw new Error(`${capture.id}: ${failures.join(", ")}`);
}

function mediaType(path) {
  return ({ ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".map": "application/json", ".png": "image/png", ".svg": "image/svg+xml" })[extname(path)] ?? "application/octet-stream";
}

function reproducibleTimestamp() {
  const raw = process.env.SOURCE_DATE_EPOCH;
  if (raw === undefined) return new Date().toISOString();
  if (!/^(0|[1-9][0-9]*)$/.test(raw)) throw new Error("SOURCE_DATE_EPOCH must be a finite nonnegative integer number of seconds");
  const seconds = Number(raw);
  if (!Number.isSafeInteger(seconds) || seconds < 0) throw new Error("SOURCE_DATE_EPOCH must be a finite nonnegative safe integer number of seconds");
  const timestamp = new Date(seconds * 1_000);
  if (!Number.isFinite(timestamp.getTime())) throw new Error("SOURCE_DATE_EPOCH is outside the supported Date range");
  return timestamp.toISOString();
}

await captureAll();
