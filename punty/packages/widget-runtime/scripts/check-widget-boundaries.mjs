#!/usr/bin/env node
import { readdir, readFile, stat } from "node:fs/promises";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const FORBIDDEN_IMPORTS = [
  /^electron(?:\/|$)/,
  /^node:(?:fs|child_process|cluster|dgram|http|https|net|process|tls|worker_threads)(?:\/|$)/,
  /^(?:fs|fs\/promises|child_process|cluster|dgram|http|https|net|tls|worker_threads)$/,
  /^(?:simple-git|isomorphic-git|nodegit|dugite|axios|ky|eventsource|ws)(?:\/|$)/,
  /^@punty\/(?:platform-browser|platform-electron)(?:\/|$)/,
  /(?:^|\/)preload(?:\/|$)/,
  /(?:^|\/)ipc(?:\/|$)/,
  /(?:^|\/)scripts?(?:\/|$)/,
];

const FORBIDDEN_GLOBALS = [
  { pattern: /\bfetch\s*\(/g, authority: "raw fetch" },
  { pattern: /\bnew\s+EventSource\s*\(/g, authority: "EventSource" },
  { pattern: /\bnew\s+WebSocket\s*\(/g, authority: "WebSocket" },
  { pattern: /\bnew\s+XMLHttpRequest\s*\(/g, authority: "XMLHttpRequest" },
  { pattern: /\bipcRenderer\b/g, authority: "Electron IPC" },
  { pattern: /\bwindow\s*\.\s*puntyHost\b/g, authority: "preload bridge" },
  { pattern: /\bprocess\s*\.\s*(?:env|argv|cwd|chdir|exit|kill|pid|platform|versions|stdout|stderr|stdin|nextTick|hrtime|memoryUsage|uptime)\b/g, authority: "Node process" },
  { pattern: /\bBun\s*\.\s*spawn\b/g, authority: "process spawning" },
  { pattern: /\bDeno\s*\.\s*Command\b/g, authority: "process spawning" },
];

const SOURCE_EXTENSIONS = new Set([".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs"]);
const IGNORED_DIRECTORIES = new Set(["node_modules", "dist", "build", "coverage", ".git"]);

export function auditWidgetSource(source, file = "<widget>") {
  const violations = [];
  for (const specifier of importSpecifiers(source)) {
    if (FORBIDDEN_IMPORTS.some((pattern) => pattern.test(specifier.value))) {
      violations.push({
        file,
        line: lineAt(source, specifier.index),
        authority: `forbidden import ${specifier.value}`,
      });
    }
  }
  const code = stripComments(source);
  for (const rule of FORBIDDEN_GLOBALS) {
    rule.pattern.lastIndex = 0;
    for (const match of code.matchAll(rule.pattern)) {
      violations.push({
        file,
        line: lineAt(code, match.index ?? 0),
        authority: rule.authority,
      });
    }
  }
  return violations;
}

export async function auditPaths(paths) {
  const files = [];
  for (const path of paths) {
    await collectFiles(resolve(path), files);
  }
  const violations = [];
  for (const file of files.sort()) {
    violations.push(...auditWidgetSource(await readFile(file, "utf8"), file));
  }
  return violations;
}

async function collectFiles(path, files) {
  let details;
  try {
    details = await stat(path);
  } catch (error) {
    if (error && typeof error === "object" && error.code === "ENOENT") return;
    throw error;
  }
  if (details.isFile()) {
    if (SOURCE_EXTENSIONS.has(extname(path))) files.push(path);
    return;
  }
  for (const entry of await readdir(path, { withFileTypes: true })) {
    if (entry.isDirectory() && IGNORED_DIRECTORIES.has(entry.name)) continue;
    await collectFiles(join(path, entry.name), files);
  }
}

function importSpecifiers(source) {
  const result = [];
  const patterns = [
    /\b(?:import|export)\s+(?:type\s+)?(?:[^;"']*?\s+from\s*)?["']([^"']+)["']/g,
    /\bimport\s*\(\s*["']([^"']+)["']\s*\)/g,
    /\brequire\s*\(\s*["']([^"']+)["']\s*\)/g,
  ];
  for (const pattern of patterns) {
    for (const match of source.matchAll(pattern)) {
      result.push({ value: match[1], index: match.index ?? 0 });
    }
  }
  return result.filter((item) => typeof item.value === "string");
}

function stripComments(source) {
  return source.replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\n]/g, " ")).replace(/\/\/[^\n]*/g, "");
}

function lineAt(source, index) {
  return source.slice(0, index).split("\n").length;
}

async function main() {
  const scriptDirectory = dirname(fileURLToPath(import.meta.url));
  const repositoryRoot = resolve(scriptDirectory, "../../..");
  const widgetPackagesRoot = resolve(repositoryRoot, "packages/widgets");
  const widgetSourceRoots = (await readdir(widgetPackagesRoot, { withFileTypes: true }))
    .filter((entry) => entry.isDirectory())
    .map((entry) => resolve(widgetPackagesRoot, entry.name, "src"));
  const defaults = [
    ...widgetSourceRoots,
    resolve(repositoryRoot, "apps/electron/src/renderer/widgets"),
    resolve(scriptDirectory, "../test/fixtures/widgets"),
  ];
  const paths = process.argv.length > 2 ? process.argv.slice(2) : defaults;
  const violations = await auditPaths(paths);
  if (violations.length > 0) {
    for (const violation of violations) {
      console.error(`${violation.file}:${violation.line}: widget boundary violation: ${violation.authority}`);
    }
    process.exitCode = 1;
    return;
  }
  console.log(`Widget dependency boundary passed for ${paths.length} root(s).`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main();
}
