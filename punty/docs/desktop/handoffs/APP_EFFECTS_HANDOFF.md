# Desktop application composition and effects handoff

Status: implementation complete and integrated with the live GPUI adapter boundary. Targeted
application tests and all-feature clippy validation are green.

## Owned implementation

- `crates/desktop_app/src/composition.rs`
  - assembles `WidgetRegistry`, `ConfigPageRegistry`, `MessageRendererRegistry`, and
    `ArtifactRendererRegistry` at one composition root;
  - instantiates only the generic serialized `WorkbenchShell`;
  - bridges neutral `UiEvent` values to `DesktopAction` through `ActionDispatcher`;
  - exposes a push-driven `UiTreeSource` backed by immutable store snapshots and monotonic redraw
    revisions, including widget-local state changes that do not emit backend actions;
  - loads shipped, persisted, or explicit-path RON layouts and persists valid layouts below XDG
    state.
- `crates/desktop_app/src/effects.rs`
  - provides an environment-only, redacted bearer credential provider;
  - performs the real auth/health/capability/workspace/catalog bootstrap;
  - loads workspace and selected-run query projections, then canonical snapshots;
  - owns the resumable SSE supervisor using the store sequence cursor;
  - publishes redraw invalidations for local actions, pending states, reconciled queries, stream
    state, and each applied canonical event;
  - exhaustively dispatches every current `DesktopAction` through `PuntyApi` or the local-only
    presentation reducer;
  - reconciles command results by refreshing authoritative query endpoints;
  - calls `send_message` exactly once and clears its pending state only after canonical sequence
    progress.
- `crates/desktop_app/src/persistence.rs`
  - stores only non-secret endpoint, theme, layout, window, and selection data;
  - restores normal-window size/origin plus maximized state, while retaining normal restore bounds
    when the last observed frame is maximized;
  - uses versioned JSON below `XDG_CONFIG_HOME` / `XDG_STATE_HOME`, private Unix permissions, and
    atomic sibling-file replacement;
  - rejects credential-bearing endpoints and symlink targets;
  - never represents or serializes bearer values.
- `crates/desktop_app/src/lifecycle.rs`
  - owns the Tokio runtime while GPUI remains on the main thread;
  - exposes live render/event-sink boundaries without introducing GPUI into application crates;
  - keeps a useful failed/offline shell when startup transport or authentication is unavailable;
  - supports deterministic pre-projected state with the production shell.
- `apps/desktop`
  - is a thin argument/composition entry point;
  - supports `--endpoint`, `--token-env`, `--mock`, `--fixture`, `--layout`, and screenshot controls;
  - gates named deterministic fixtures behind the non-default `fixtures` feature, so the default
    production graph does not depend on `desktop_testing`;
  - projects fixture data into the normal `DesktopReadModel` and production widgets rather than a
    fixture-only UI tree;
  - groups deterministic terminal records by fixture job into ordered execution evidence for the
    Runtime Stream; this adapter is fixture-only and live executions remain backend-authoritative;
  - uses the GPUI post-present observer for screenshot readiness and performs readiness-file I/O on
    a dedicated worker, never on the UI callback;
  - records the last presented native placement for XDG session persistence.

## Effect reconciliation matrix

| Action family | Backend authority used | Desktop reconciliation |
| --- | --- | --- |
| Workspace/run selection | runs, files, schedules; selected-run projections; snapshot/SSE | replace query slices and move the canonical cursor |
| Send message | `POST .../messages`, one attempt only | pending until a later canonical sequence is observed |
| Approval decision | approval command + approval query | replace approval projection |
| Cancel run / inference route | run command + workspace runs query | replace run projection |
| Task create/update/delete | task command + run task query | replace task projection |
| Agent definition management | create/replace/retire + definitions query | replace exact definition list |
| Tool enablement | tool update + tools query | replace tool catalog |
| Schedule management | schedule commands + schedule/workspace queries | replace schedules and new runs |
| Workspace Git inspect | bounded backend status + diff queries | cache both read-only projections by workspace/query |
| File/artifact open | governed read/state endpoint | retain local open-resource selection; never access host paths directly |
| Agent, turn preference, config-page selection | no I/O | presentation reducer only |

No Python lifecycle transition, approval policy, model routing, sandbox decision, schedule
calculation, or event derivation is reproduced in Rust.

## CLI behavior

```text
punty-desktop \
  --endpoint http://127.0.0.1:8000 \
  --token-env PUNTY_OPERATOR_TOKEN \
  --layout default-workbench

punty-desktop --mock

cargo run -p punty-desktop --features fixtures -- \
  --fixture full-workbench \
  --screenshot-ready-file /tmp/punty-ready.json \
  --screenshot-width 1920 --screenshot-height 1080
```

`--fixture` returns an explicit feature-unavailable error in a default build. Credential values
are read from the named environment variable on demand and never accepted as command-line values.

## Live UI and screenshot contract

`DesktopApplication::live_tree_source` implements the framework-neutral `UiTreeSource` contract.
The GPUI adapter subscribes before its initial read, coalesces wake notifications, and pulls a new
tree only when the monotonic application revision advances. The source owns no GPUI types and the
adapter owns no product/control-plane behavior.

`ApplicationFrameObserver` receives evidence after GPUI's draw/present boundary. Its callback only
records the latest placement and enqueues frame evidence. In fixture mode, a dedicated worker waits
until the normal store reports zero pending effects and then atomically writes the versioned
`ScreenshotReadiness` document using the actual presented-frame sequence. Named fixture validation
and all fixture-only dependencies remain behind the non-default `fixtures` feature.

## Validation commands

Run after the widget and GPUI slices finish landing:

```bash
cargo fmt --all -- --check
cargo test -p desktop_app
cargo test -p punty-desktop
cargo test -p punty-desktop --features fixtures
cargo test -p punty-desktop --all-features --offline
cargo clippy -p desktop_app -p punty-desktop --all-targets --features fixtures -- -D warnings
cargo test --workspace --all-features
```

Focused tests cover credential redaction, endpoint secret rejection, XDG round trips and placement
bounds, registry composition, live invalidation subscriptions, alternate layouts, deterministic
mock bootstrap, every named fixture projection, post-present readiness metadata, selected-run
projection plus snapshot hydration, ordered fixture transcript/runtime evidence, local-only
actions, and the single-attempt message command.

## Fedora/Wayland evidence

On the target Fedora environment, `scripts/desktop-screenshot.sh --check` found Cage 0.3.1, Grim
1.5.0, and wlroots 0.20.2. The fixture-enabled binary then completed the real headless
Wayland/Cage readiness-and-capture path at 1920×1080 for both `full-workbench` and
`waiting-approval`. In both cases the driver validated the versioned zero-pending-effects document
written from the GPUI post-present observer before capturing the compositor output.
