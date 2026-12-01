# 08 — Recursive Visual QA Protocol

## Principle

Visual QA is an iterative gate, not one final screenshot.

```text
render
→ inspect every region
→ record defects
→ fix
→ rerender all affected viewports/states
→ inspect again
→ repeat until no observable P0/P1/P2 defect remains
```

## Required viewport matrix

- 2048 × 1152;
- 1920 × 1080;
- 1600 × 900;
- 1380 × 800;
- 125% scale;
- 150% scale;
- 200% text scale;
- reduced motion;
- reduced transparency;
- high-contrast/forced-colors where supported.

## Required states

- default Tools page;
- Skills page;
- Hooks page;
- slash command palette;
- 8, 20 and 100 delegated agents;
- task list with long names;
- many running shells;
- empty transcript;
- very long transcript;
- delegated-agent scope;
- message filters producing empty state;
- approval waiting;
- backend reconnecting/stale;
- large workspace tree;
- Git conflict;
- disabled/unavailable provider.

## Inspection checklist

### Geometry

- no body overflow;
- app fits viewport;
- left/right columns consume full height;
- internal scroll containers have nonzero usable height;
- no clipped border/radius/shadow;
- alignment baselines are consistent;
- toggles have equal internal margin;
- resizers do not overlap content.

### Typography

- no required text below defined minimum token;
- no accidental mono/body/display misuse;
- truncation preserves meaning and has tooltip/detail;
- 200% text does not lose controls or content.

### Color/material

- every state works in grayscale;
- color is not sole signifier;
- focus distinct from selection;
- contrast checked against actual adjacent surface;
- translucency does not impair content;
- no arbitrary chroma spread.

### Content density

- unused areas are intentional and support focus;
- useful sidebar space is not left blank while lists are cramped;
- list capacity uses scrolling/virtualization before shrinking text;
- hierarchy remains clear under maximum data.

### Interaction

- keyboard focus visible;
- tab order logical;
- hover/pressed/selected/disabled/stale/error states present;
- popovers remain inside viewport;
- motion can be interrupted and disabled.

## Automation

Each CI visual job records:

- viewport/body/app dimensions;
- scroll width/height;
- panel bounding boxes;
- tabs and widget counts;
- screenshot path;
- interaction assertions;
- accessibility scan;
- pixel/structural visual diff.

## Current prototype QA

The packaged prototype was rendered and inspected at:

- 2048 × 1152;
- 1600 × 900;
- 1380 × 800;
- Skills page;
- Hooks page;
- slash palette.

Recorded metrics are in `reference/prototype/VISUAL_QA_METRICS.json`.

At all three viewports:

- body width/height equals viewport;
- application and sidebars use full available height;
- seven configuration tabs are present;
- eight delegated agents are present;
- Skills and Hooks panes exist.

The slash palette inserted `/review`, and the Hooks pane contained six lifecycle hooks.
