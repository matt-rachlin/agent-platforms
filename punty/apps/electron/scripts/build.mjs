import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { build } from "vite";

const electronRoot = resolve(fileURLToPath(new URL("..", import.meta.url)));
const sourceRoot = resolve(electronRoot, "src");
const outputRoot = resolve(electronRoot, "dist");
const sharedBuild = {
  configFile: false,
  clearScreen: false,
  logLevel: "info",
};

await build({
  ...sharedBuild,
  root: electronRoot,
  build: {
    outDir: resolve(outputRoot, "main"),
    emptyOutDir: true,
    sourcemap: true,
    minify: false,
    lib: {
      entry: resolve(sourceRoot, "main/main.ts"),
      formats: ["es"],
      fileName: () => "main.js",
    },
    rollupOptions: {
      external: ["electron", "node:fs", "node:fs/promises", "node:os", "node:path", "node:url"],
    },
  },
});

await build({
  ...sharedBuild,
  root: electronRoot,
  build: {
    outDir: resolve(outputRoot, "main"),
    emptyOutDir: false,
    sourcemap: true,
    minify: false,
    lib: {
      entry: resolve(sourceRoot, "main/preload.ts"),
      formats: ["cjs"],
      fileName: () => "preload.cjs",
    },
    rollupOptions: {
      external: ["electron"],
      output: { entryFileNames: "preload.cjs" },
    },
  },
});

await build({
  ...sharedBuild,
  root: resolve(sourceRoot, "renderer"),
  base: "./",
  build: {
    outDir: resolve(outputRoot, "renderer"),
    emptyOutDir: true,
    sourcemap: true,
    minify: false,
    rollupOptions: {
      input: resolve(sourceRoot, "renderer/index.html"),
    },
  },
});
