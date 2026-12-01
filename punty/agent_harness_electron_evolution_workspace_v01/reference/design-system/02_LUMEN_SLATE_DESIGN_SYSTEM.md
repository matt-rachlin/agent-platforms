# Lumen Slate Design System

**Product:** Agent Harness  
**Target:** Electron + React workbench  
**Status:** prototype baseline  
**Version:** 1.0

---

## 1. Design intent

Lumen Slate is a dense operational interface with a calm center of attention.

It should feel:

- precise but not clinical;
- modern but not ornamental;
- dimensional but not skeuomorphic;
- minimal in treatment, not capability;
- comfortable for hours of reading and monitoring;
- unmistakably a desktop instrument rather than a generic web dashboard.

---

## 2. Product vocabulary

### Primary Agent

The agent currently receiving operator messages and owning top-level orchestration for the conversation.

Any eligible agent definition may become the Primary Agent.

The Primary Agent is shown in the center header and transcript. It is **not** duplicated in the Worker Agents panel.

### Worker Agent

An agent spawned or attached by the Primary Agent.

Worker cards are selectable. Selecting a worker scopes the central transcript to activity owned by that worker.

### Primary conversation

The default transcript scope. It includes the operator, Primary Agent, system events, workers, tools, approvals, and artifacts subject to the current message-type filters.

### Worker view

A scoped transcript containing the selected worker's messages, tools, approvals, and artifacts.

---

## 3. Information architecture

### Left operational sidebar

1. Product identity
2. Tasks
3. Worker Agents
4. Current topology
5. Managed running shells
6. Provider windows, context use, and activity state

### Center workspace

1. Workspace/run breadcrumb
2. Primary Agent selector
3. Transcript scope control
4. Message-type filters
5. Canonical transcript
6. Provider/model/mode/reasoning controls
7. Composer
8. Selected-shell runtime terminal

### Right workspace sidebar

1. Workspace selector
2. File explorer and Git status
3. Workspace conversations
4. Tools / KB / Agents / Cron / Conf notebook

---

## 4. Color tokens

The machine-readable source is `DESIGN_TOKENS.json`.

### Structural dark scale

- Night environment: `#0b1018`
- Smoked glass: `#131a24`
- Raised glass: `#182130`
- Selected glass: `#202b3c`
- Border: `#2b3748`
- Strong border: `#42516a`

### Reading scale

- Mist: `#fbfaf7`
- Warm mist: `#f5f1e9`
- Raised paper: `#ffffff`
- Inset: `#eee9df`
- Ink: `#171a20`
- Secondary ink: `#59616d`
- Rule: `#d7d2c9`

### Interaction

- Solid primary: `#4f5cd0`
- Primary marker/focus: `#6f7cff`
- Hover: `#5b68db`
- Pressed: `#424db8`

### Semantic

- Information: `#4fa7f7`
- Success/running: `#35c6b0`
- Waiting/warning/approval: `#e8b84b`
- Danger/blocked/failure: `#ee6d61`
- Planning: `#aa7cf4`
- Neutral/inactive: `#9ba6b4`

### Worker categories

1. Indigo `#6f7cff`
2. Aqua `#35c6b0`
3. Amber `#e8b84b`
4. Coral `#ee6d61`
5. Violet `#aa7cf4`
6. Sky `#4fa7f7`
7. Leaf `#78c86e`
8. Rose `#d86aa6`

---

## 5. Typography

### Intended production families

- **Inter Display / Inter:** structural UI
- **Noto Sans:** reading and explanatory copy
- **PT Mono:** machine information

Production builds should bundle fonts locally and define robust fallbacks.

### Type roles

| Role | Size | Weight | Use |
|---|---:|---:|---|
| App title | 15 px | 650 | Product identity |
| Panel title | 13 px | 650 | Sidebar sections |
| Reading body | 14 px | 400 | Standard prose |
| Transcript | 15.5 px | 400 | Central conversation |
| Compact body | 12.5 px | 400 | Rows and descriptions |
| Control | 11.5 px | 600 | Buttons/tabs/labels |
| Metadata | 9.5 px | 400 | IDs/timestamps/metrics |
| Terminal | 11.5 px | 400 | Runtime output |

### Rules

- Sentence case by default.
- Uppercase only for very short machine/status labels.
- Do not use thin weights.
- Use mono only for machine data.
- Keep transcript measure below roughly 95 characters at the primary viewport.
- Preserve line-height when the user increases UI scale.

---

## 6. Materials

### Smoked glass

Persistent sidebars and application chrome.

```css
background: rgba(19, 26, 36, .92);
backdrop-filter: blur(26px) saturate(115%);
border: 1px solid #2b3748;
box-shadow: 0 22px 66px rgba(2,6,12,.42), inset 0 1px rgba(255,255,255,.045);
```

### Matte mist

Transcript and composer.

- high opacity;
- warm near-neutral;
- no blur behind text;
- minimal texture;
- quiet separators.

### Raised neutral

Artifacts, rich media, tool results, selected/floating surfaces.

```css
background: #fff;
box-shadow: 0 10px 28px rgba(8,12,18,.16), 0 1px 3px rgba(8,12,18,.12);
```

### Smoke overlay

Modal blocking only.

---

## 7. Elevation

| Level | Use |
|---|---|
| 0 | environmental backdrop |
| 1 | sidebars and center frame |
| 2 | rows and controls via boundary/value |
| 3 | selected/focused row |
| 4 | artifact, tool result, popover |
| 5 | modal, command palette |

All shadows use one light source above-left.

---

## 8. Radius and edges

- Application surfaces: 22 px
- Panels/modules: 16 px
- Raised content: 12–14 px
- Rows: 10 px
- Controls: 9 px
- Pills: full radius
- Default border: 1 px
- Focus: 2 px outline + 2 px offset + halo

Rounded forms communicate containment and material—not friendliness for its own sake.

---

## 9. Core component specifications

### Task row

- narrow worker/category marker;
- completion control;
- title and assignment metadata;
- explicit semantic state pill;
- hover changes value and edge, not category color;
- selection is independent of completion.

### Worker card

- worker initials/avatar;
- worker name;
- current assignment;
- semantic state label;
- categorical edge/ring;
- selectable with keyboard and pointer;
- selected worker scopes transcript.

The roster fits eight workers at 2048 × 1152. Larger teams scroll internally.

### Topology

- Primary Agent appears as the root node;
- Primary Agent does not appear in the worker card roster;
- worker node colors match roster/task/shell identity;
- semantic state is shown through ring/glyph/label, not hue replacement;
- layout remains stable between updates;
- active message or dependency edge may pulse.

### Managed shell row

- worker identity;
- shell/process ID;
- command;
- PID/sandbox;
- elapsed time/resource use;
- explicit running/waiting/exited state;
- selected shell changes terminal context;
- stop and kill remain distinct actions.

### Transcript message

- continuous reading flow;
- message-type marker;
- actor pill;
- timestamp and event metadata;
- optional tool/artifact block;
- no heavy card around ordinary prose;
- rich content uses raised neutral frames.

### Message filters

Independent toggles:

- All
- User
- Primary
- Workers
- Tools
- System
- Approvals
- Artifacts

Filters combine with worker scope.

### Inference controls

Provider, model, mode, and reasoning remain compact machine controls between transcript and composer. Each uses a small role label and value; no broad category color.

### Composer

- calm white surface;
- persistent draft;
- context, agent, command, and attach utilities;
- one primary send action;
- configurable Enter behavior.

### Workspace explorer

- lazy tree;
- selected file state;
- file-kind icon;
- Git state pill;
- branch/upstream/ahead/behind/worktree summary;
- keyboard navigation;
- no direct ungoverned filesystem mutation.

### Configuration notebook

Tools, KB, Agents, Cron, Conf share:

- one tab grammar;
- one row grammar;
- stable toggle geometry;
- neutral surfaces;
- limited item accent;
- clear enabled/disabled state.

---

## 10. Motion tokens

- Instant: 80 ms
- Fast: 140 ms
- Normal: 200 ms
- Slow: 280 ms

Standard easing:

```css
cubic-bezier(.2,.8,.2,1)
```

Enter easing:

```css
cubic-bezier(.16,1,.3,1)
```

Motion must explain change. Reduced-motion mode removes translation, scale, blur, and loops.

---

## 11. Responsive behavior

### 2048 × 1152

Primary design target. Eight workers visible without scrolling.

### 1600 × 900

Columns narrow, transcript text reduces slightly, internal sidebar scroll becomes available.

### 1380 × 800

Minimum target. Sidebars scroll internally; all major work surfaces remain available; the transcript retains the largest center region.

The production layout should use resizable panes and persist dimensions.

---

## 12. Accessibility

- State = symbol + word + optional color.
- Focus is consistent across light and dark surfaces.
- Worker cards expose pressed/selected state.
- Filter buttons expose pressed state.
- Icon-only controls require accessible labels.
- Minimum target sizes should be tested under the user’s density preference.
- UI scale and reduced motion are first-class settings.
- HTML artifacts are rendered in a sandboxed, zero-capability context.
