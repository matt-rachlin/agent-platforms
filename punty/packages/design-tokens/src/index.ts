import rawLumenSlateTokens from "../lumen-slate.tokens.json" with { type: "json" };

export const LUMEN_SLATE_THEME_ID = "lumen-slate" as const;
export const LUMEN_SLATE_VERSION = "1.0.0" as const;
export const lumenSlateTokens = Object.freeze(rawLumenSlateTokens);
export const lumenSlateThemeContribution = Object.freeze({
  id: LUMEN_SLATE_THEME_ID,
  version: LUMEN_SLATE_VERSION,
  title: "Lumen Slate",
  snapshot: Object.freeze({
    id: LUMEN_SLATE_THEME_ID,
    version: LUMEN_SLATE_VERSION,
    mode: "dark" as const,
    tokens: lumenSlateTokens,
  }),
  cssEntry: "@punty/design-tokens/tokens.css",
});

export type LumenSlateTokens = typeof lumenSlateTokens;
export type WorkerColorToken = LumenSlateTokens["color"]["workers"][number];
