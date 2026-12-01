# Lumen Slate Production Implementation Guide

## 1. Architecture

Implement the visual system as tokens and primitives, not page-specific CSS.

Recommended layers:

```text
styles/
  tokens.css
  typography.css
  material.css
  motion.css
  accessibility.css
components/
  primitives/
  workbench-widgets/
  transcript-renderers/
  artifact-renderers/
layout/
  pane-system/
  presets/
```

Every major pane remains a replaceable widget registered by ID.

## 2. Token pipeline

`DESIGN_TOKENS.json` is the normative source.

Generate:

- CSS custom properties;
- TypeScript token types;
- Storybook/design-system documentation;
- optional Figma variable exports.

Do not hardcode colors inside individual widgets except content-rendering contexts.

## 3. Font delivery

- Bundle font files locally.
- Subset only when licensing and glyph coverage allow.
- Preload the three primary faces.
- Keep system fallbacks.
- Test Fedora font rendering under Wayland fractional scaling.
- Do not fetch fonts from a CDN in production.

## 4. Material performance

Backdrop blur is expensive.

- Apply one blur per persistent sidebar, not per nested row.
- Avoid animated blur.
- Prefer opaque fallback under low-power/reduced-transparency settings.
- Do not layer multiple full-window translucent surfaces.

## 5. Shadows

Use named elevation tokens. Do not author arbitrary shadows per component.

Keep the virtual light source above-left. Use border/value contrast for ordinary rows and reserve shadows for true elevation.

## 6. Transcript performance

- Virtualize long event lists.
- Keep rich artifact frames mounted only near the viewport.
- Stream active output into one message model.
- Cap terminal scrollback.
- Avoid rerendering the entire transcript for token updates.

## 7. Artifact security

- Use sandboxed iframe or a separate zero-capability webview.
- No Tauri/Electron IPC from artifact content.
- Strict CSP.
- No same-origin by default.
- Validate `postMessage` payloads.
- Network disabled unless explicitly approved.

## 8. Accessibility verification

Automate:

- contrast checks;
- keyboard traversal;
- focus visibility;
- role/name/value checks;
- reduced-motion snapshots;
- 200% zoom;
- custom text spacing;
- color-vision simulations.

## 9. Visual regression

Capture at:

- 2048 × 1152;
- 1920 × 1080;
- 1600 × 900;
- 1380 × 800;
- 125% scale;
- 150% scale.

Review every major configuration tab and transcript scope.

## 10. Color assignment service

Worker categorical colors should be assigned by a deterministic service:

- stable within run;
- persisted in run projection;
- reused in task, graph, shell, and transcript widgets;
- augmented with initials/glyph after the first eight workers.

Do not let each widget independently choose worker colors.
