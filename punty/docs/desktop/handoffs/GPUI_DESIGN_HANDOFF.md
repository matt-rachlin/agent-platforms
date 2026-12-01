# GPUI, Design Tokens, and Component Contract Handoff

Status: foundation slice complete

Scope: `crates/desktop_theme`, `crates/desktop_components`, `crates/desktop_gpui`

Architecture decision: [`ADR-0001`](../ADR-0001-gpui-pin-and-adaptation-boundary.md)

## Outcome

The desktop now has a native Wayland rendering boundary without putting GPUI in
product widgets or duplicating the Python control plane:

- a versioned, serializable plum/charcoal design-token contract;
- a custom, accessible vector icon registry with no font-icon dependency;
- a serializable render tree containing only reusable UI primitives and stable
  action IDs;
- deterministic tree validation and a populated component-gallery fixture;
- one generic GPUI interpreter with no page, widget, route, resource, agent, or
  backend-specific branches;
- keyboard focus-visible controls, accessibility roles/labels, and event
  translation;
- a reusable IME-aware text input/composer with clipboard, grapheme-safe
  editing, controlled-value synchronization, multiline entry, Enter-to-submit,
  and Shift+Enter newline behavior;
- a native application/window adapter at the exact Fedora-validated GPUI pin.

Every `gpui` and `gpui_platform` import remains inside `desktop_gpui`. Neither
`desktop_theme` nor `desktop_components` depends on a UI framework, async
runtime, transport crate, application state, or backend DTO.

## Dependency direction

```text
desktop_widgets -> desktop_components -> desktop_theme
desktop_shell   -> desktop_widgets + desktop_components + desktop_state
desktop_gpui    -> desktop_components + desktop_theme
apps/desktop    -> desktop_shell + desktop_gpui + desktop_api/state
```

The shell/widgets should build `UiNode` values and receive `UiEvent` values.
They must not ask for a GPUI `Div`, `Entity`, `FocusHandle`, color, font, window,
or application context. `desktop_gpui` must not import product widget crates.

For a running workbench, `desktop_components` also exposes the neutral
`UiTreeSource`, `UiTreeSnapshot`, `UiTreeSubscription`, `UiFrameObserver`, and
`UiFramePresented` contracts. These preserve the same dependency direction:
the shell publishes immutable compositions and receives presentation evidence;
it never owns or imports a GPUI entity.

## Exact framework contract

The workspace pins both upstream packages to Zed commit:

```text
4bd1993783703e92affb781503916d1f152f599f
```

That commit contains GPUI `0.2.2` and was validated with Rust `1.97.1`. The
workspace disables default GPUI features and explicitly enables the
`gpui_platform/wayland` path. The public constant
`desktop_gpui::GPUI_REVISION` records the accepted hash so diagnostics can
report it without leaking GPUI types.

Do not float the Git dependency. Follow ADR-0001 for every revision change.

## Framework-neutral render contract

`desktop_components` exposes these stable building blocks:

| Contract | Purpose |
|---|---|
| `UiId` | Stable element identity for state, focus, tests, and accessibility. |
| `UiActionId` | Stable intent name emitted at the framework boundary. |
| `UiNode` / `UiNodeKind` | Declarative primitive tree interpreted by the framework adapter. |
| `UiStyle` | Token-only layout/appearance; it contains no literal product colors. |
| `UiSemantics` / `UiRole` | Accessible name, description, role, and state. |
| `UiEvent` | Activated, value-changed, submitted, selection-changed, and focus events. |
| `UiEventSink` | Thread-safe event boundary implemented by the shell action dispatcher. |

The current primitive set is intentionally small but compositional:

- text;
- row and column;
- framed panel with heading, optional subtitle, header actions, and body;
- list;
- status badge;
- button;
- select;
- single-line text input and multiline composer;
- horizontal, vertical, or two-axis scroll container;
- registry icon;
- spacer and divider.

This is the permitted branching vocabulary in the GPUI interpreter. Adding a
new product widget does not add a match arm. Add a primitive only when several
widgets need an interaction/rendering behavior that cannot be composed from the
existing set.

### Validation invariants

`UiNode::validate` fails before contacting the compositor when:

- an ID or action ID is empty or contains unsupported characters;
- a stable ID is duplicated;
- an interactive primitive lacks an ID or accessible label;
- a select has no enabled options or references an absent value;
- a submit action is invalid;
- the tree exceeds the defensive depth limit.

The tree and all events are Serde-compatible. Product code may snapshot or
inspect them, but persisted window/layout state should continue to use its own
versioned schema rather than serializing the rendered tree as application
state.

## Event semantics

The adapter emits intent; it never performs domain mutations:

| Operator interaction | Event |
|---|---|
| Button click, Enter, or Space | `UiEvent::Activated` |
| Select click, Enter, Space, or arrow key | `UiEvent::SelectionChanged` |
| Text insertion/deletion/IME replacement | `UiEvent::ValueChanged` |
| Composer Enter with a submit action | `UiEvent::Submitted` |
| Input focus/blur | `UiEvent::FocusChanged` |

Disabled controls are removed from the tab order, use a disabled visual state,
and emit no action. The sink should translate IDs into `DesktopAction` values;
the adapter must not learn what those actions mean.

## Theme and icon contract

`ThemeTokens::plum_charcoal()` implements the supplied HTML/reference visual
contract. The palette includes app/frame/panel/control/paper surfaces, primary
and muted text, hard/soft borders, focus/selection colors, and the yellow,
blue, red, green, orange, violet, and cyan accent family. Geometry is compact
and instrument-like: square-to-subtle radii, strong borders, dense controls,
and explicit panel headers.

Typography retains semantic stacks and styles:

- Barlow Condensed / Arial Narrow / sans-serif for display and panel headings;
- Inter / Noto Sans / sans-serif for body text;
- Azeret Mono / Noto Sans Mono / monospace for metadata, control labels, and
  code.

The adapter supplies ordered GPUI font fallbacks. A missing preferred font is
therefore a packaging/visual-regression issue, not a crash.

`IconRegistry::instrument_panel()` provides stable custom paths and accessible
names for add, send, attach, agent, command, expand, completed, close, folder,
file, tools, knowledge, schedule, and settings. The GPUI adapter draws normalized
stroke geometry through a canvas. Product widgets refer only to `icon_ids`.
Registering duplicate IDs or unlabeled icons fails closed.

Product colors belong only in `desktop_theme`. A widget may choose a semantic
token; it must not embed an RGB/hex value. The gallery and adapter tests enforce
the token path for representative controls.

## Native application API

The composition root starts a window through a GPUI-free signature:

```rust
DesktopWindowAdapter::default().run(
    WindowSpec::new("Punty", "dev.punty.Desktop"),
    shell_ui_node,
    Arc::new(shell_event_sink),
)?;
```

`WindowSpec` carries title, stable desktop application ID, and advisory initial
dimensions. It also accepts an optional restored origin and a maximized flag;
width, height, and origin become restore bounds when opening maximized. Position
is best effort because Wayland compositors retain final placement authority.
Invalid identities and dimensions fail before launch. The adapter validates the
theme and tree, binds navigation/input keys, opens the native window, creates
one generic tree view, and blocks in the platform event loop. It contains no
transport, SSE, scheduler, tool, model, policy, file, Git, artifact, or agent
lifecycle behavior.

The static `run` entry point remains available for gallery fixtures. The live
composition root uses the push-driven entry point:

```rust
DesktopWindowAdapter::default().run_live(
    restored_window_spec,
    Arc::new(shell_tree_source),
    Arc::new(shell_event_sink),
    Arc::new(frame_observer),
)?;
```

`UiTreeSource::subscribe` installs a thread-safe wake callback and returns an
RAII `UiTreeSubscription`. The adapter subscribes before taking the initial
snapshot, so a startup race is either represented in that snapshot or leaves a
queued wake. Bursts coalesce to one pending read. Each wake pulls one immutable
`UiTreeSnapshot`; duplicate/stale revisions and malformed replacement trees are
ignored while the last valid frame remains visible. There is no timer,
continuous refresh, or transport logic in the GPUI layer.

Stable IDs reconcile native state across accepted revisions. Buttons and
selects retain focus handles. Composer entities retain focus, caret, selection,
marked IME text, and locally typed content while their current configuration,
theme, sink, and controlled external value are rebound.

`UiFrameObserver` is invoked through two bounded GPUI platform-frame barriers.
At the pinned revision, the first callback registered during render is drained
only after that render's `draw` and `present` calls. The second lets a Wayland
compositor expose the committed surface before external screenshot readiness is
signaled. Neither callback dirties the view, so the adapter does not create a
continuous animation frame. Evidence includes a monotonic frame sequence, tree
revision, an exact first-presented flag, current viewport size, restore
placement, and maximized/fullscreen state. The callback runs on the GPUI thread
and must only perform a fast, nonblocking signal or enqueue operation.

`component_gallery_fixture()` plus the
`desktop_gpui/examples/component_gallery.rs` launcher is the deterministic
smoke surface for primitive work. It includes populated control and task-list
panels rather than an empty-state-only demo.

## Focus, accessibility, and composer behavior

- Tab and Shift+Tab move through the GPUI focus chain.
- Buttons, selects, and inputs have stable focus handles and keyboard-only
  focus rings from `ColorToken::FocusRing`.
- Button and select semantics use AccessKit roles, author IDs, labels, values,
  and optional descriptions/states.
- Icons are named unless explicitly marked decorative by the neutral contract.
- The selected GPUI/AccessKit version does not expose a passive separator role;
  dividers therefore remain out of the accessibility tree rather than claiming
  the incorrect adjustable `Splitter` role.
- The composer participates in the platform input-method protocol through
  `EntityInputHandler`, including UTF-8/UTF-16 range conversion and marked text.
- Cursor motion and deletion use Unicode grapheme boundaries.
- Copy, cut, paste, select-all, Home, and End are wired in the input key context.
- Single-line inputs normalize pasted line endings to spaces. Multiline inputs
  normalize CRLF/CR to LF.
- Local insertion is capped at 2 MiB and truncation preserves UTF-8 boundaries.
- A controlled parent value changes the input only when the external revision
  changes; an unchanged stale render cannot erase local typing.
- The fixed-row multiline viewport follows the caret and clips excess lines.
  Full editor-grade vertical navigation, wheel scrolling, syntax highlighting,
  and undo history belong in a later editor primitive if a product surface
  genuinely requires them.

## Fedora and visual verification

The original technical spike established the system dependency and native
Wayland gate. `libxkbcommon-devel-1.13.1-2.fc44` was the only missing link-time
development package on the live Fedora 44 workstation. After installing it,
the exact pin built and opened a mapped non-XWayland window on Hyprland.

The production adapter/gallery was then verified separately:

- `cargo check --offline -p desktop_gpui` passed;
- `cargo build --offline -p desktop_gpui --example component_gallery` passed;
- Hyprland reported class `dev.punty.ComponentGallery`, title
  `Punty · Component Gallery`, `mapped: true`, and `xwayland: false`;
- the gallery was run under isolated Cage with `WLR_BACKENDS=headless` and
  `WLR_RENDERER=pixman` at exactly 1440x960;
- `grim` produced a valid 1440x960 RGB PNG, SHA-256
  `c26c9c2fc7fa925dfec2736ff1882cd0308c3d75bbd17bb1739d98f0d2bdca0e`;
- the capture was visually inspected: plum frame, charcoal framed panels,
  display/body/mono hierarchy, accent buttons/badges, custom check/add icons,
  select, composer, and populated task rows all rendered correctly.

Initial dimensions remain advisory under a tiling compositor. Widget layouts
must be responsive and must not assert the requested outer window size.

## Validation

Commands run against the integrated workspace:

```text
cargo check --offline -p desktop_gpui
  passed

cargo test --offline -p desktop_theme -p desktop_components -p desktop_gpui
  desktop_theme:      4 passed
  desktop_components: 6 passed
  desktop_gpui:       12 passed
  doc tests:          passed

cargo build --offline -p desktop_gpui --example component_gallery
  passed
```

The tests cover theme schema/contrast, icon uniqueness/accessibility, stable-ID
and action validation, Serde round trips, deterministic gallery output,
subscription cancellation, owned presentation evidence, window identity and
restored-placement validation, live revision/validation gating, frame evidence,
role/color mapping, multiline range preservation, line-ending normalization,
and UTF-8-safe input limits.

Rust still reports the accepted upstream future-incompatibility warning for
transitive `proc-macro-error2 2.0.1`. Treat it as an upgrade gate per ADR-0001,
not as an ignored application warning.

## Integration checklist

1. Keep product-specific composition in `desktop_widgets` and `desktop_shell`.
2. Build one `UiNode` tree from immutable read models; do not retain GPUI
   entities in widgets.
3. Implement `UiEventSink` by dispatching stable IDs into the state/action
   coordinator.
4. Use `UiNode::composer` for chat/message entry so Enter submits and
   Shift+Enter inserts a line break.
5. Source every color, space, border, radius, font, and icon from
   `desktop_theme`.
6. Use the gallery fixture for primitive changes and product fixtures for page
   screenshots. Pixel captures on Linux require the Cage/grim path; this GPUI
   pin has no Linux headless renderer.
7. If a primitive is missing, first try composition. If a new primitive is
   justified, extend the neutral enum, validation, generic interpreter,
   accessibility contract, gallery fixture, and tests together.

## Deliberate limits and next refinements

- The current select is a compact cycling control, not a popup/menu overlay.
  Introduce a neutral overlay/listbox primitive before implementing searchable
  model catalogs or long option sets; do not add a model-specific branch.
- GPUI's high-level style API at this pin does not expose the theme's
  letter-spacing value. Font face, fallback, size, line height, weight, and
  uppercase behavior are applied; letter spacing remains a recorded visual gap.
- AccessKit state setters exposed by this GPUI pin do not include a convenient
  disabled-state setter. Disabled controls still fail behaviorally closed and
  are absent from keyboard traversal.
- Focus-visible and native launch are runtime-verified. Automated keyboard and
  IME interaction tests should be added through GPUI's test platform as the
  shell fixture driver lands.
- Release binary size, startup time, frame time, software-renderer behavior,
  packaged font availability, and a clean Fedora BuildRequires/Requires split
  remain later release gates from ADR-0001.
