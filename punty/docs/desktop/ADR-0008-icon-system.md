# ADR-0008: Semantic icon registry

- Status: Accepted for v1
- Date: 2026-08-10

## Decision

Use a repository-owned semantic icon registry whose entries are small geometric
line/path primitives. Icons have stable IDs, accessible names, 16/20/24 pixel
sizes, a consistent two-pixel visual stroke, and theme-token colors. Widget code
asks for an `IconId`; it never embeds emoji, Unicode pictograms, fonts, or raw
GPUI paths.

The framework adapter translates neutral icon geometry into GPUI drawing. Any
future external set must be license-reviewed and imported behind the same
registry, without changing widget contracts.

