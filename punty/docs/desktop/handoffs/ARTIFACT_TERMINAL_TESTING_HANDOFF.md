# Artifact, terminal, and deterministic testing handoff

Status: implementation complete for the framework-neutral v1 slice  
Date: 2026-08-10  
Owners integrated: `desktop_artifacts`, `desktop_terminal`, `desktop_testing`,
and `scripts/desktop-screenshot.sh`

## Outcome

The owned crates contain no GPUI, web-engine, filesystem, process-launch, or
control-plane implementation. They expose bounded semantic models that the
desktop UI can adapt to GPUI components and services that the Python backend can
implement. The safety and authority decisions in ADR-0004 and ADR-0005 are
encoded in the types and tests rather than left to widget convention.

The package-level tests, package formatting gate, and strict Clippy gate pass
for all three crates in the assembled repository workspace.

## Integration boundaries

### Rich transcript

`desktop_artifacts::MessageContent` is the normalized input boundary. The
built-in `MessageRendererRegistry::with_safe_defaults()` produces semantic
`MessageRenderNode` values for:

- literal text;
- Markdown with `allow_raw_html == false`;
- code;
- tool invocation state;
- approval state;
- plans and task rows;
- agent events;
- images;
- files;
- inert HTML artifact cards; and
- unknown future content with its original JSON payload preserved.

`desktop_widgets` should own a single adapter from `MessageRenderNode` to the
component library's `UiNode`/GPUI tree. It must treat renderer output as data:
do not reinterpret Markdown as raw HTML, do not load image/file bytes by a path
from message metadata, and dispatch actions back through the state/service
layer. Renderers are registered behind object-safe traits, are priority ordered,
and can be replaced by stable ID without changing transcript widgets.

Use `TranscriptVirtualizer` for long transcripts. It holds variable row heights,
prefix offsets, binary-searches the visible range, preserves bottom position,
and applies a bounded overscan. The 10,000-row test demonstrates that a normal
viewport materializes fewer than 64 entries.

### Artifact preview and interaction

`ArtifactRendererRegistry::with_safe_defaults()` handles text, code, images,
files, and HTML. Every preview carries an `ArtifactRef` (ID, media type, digest,
and bounded metadata); bytes are retrieved only through `ArtifactHost::fetch`.

HTML is deliberately represented by `ArtifactPreview::InertHtml`. No HTML bytes
enter a message render node. The default `ArtifactHostPolicy` requires:

- no inline rendering in the GPUI process;
- an explicit isolated top-level open action;
- denied ambient network and filesystem access;
- disabled scripts and host bridge;
- no persistent browser storage;
- confirmation before external navigation; and
- finite byte/time ceilings.

`ArtifactHostPolicy::validate_inert_html()` fails closed if any invariant is
weakened. `HtmlSafeFallbackArtifactRenderer` exposes an explicit open request,
but no v1 host executes it. The UI should show the action as unavailable until a
separately reviewed helper/top-level renderer exists, with source download as an
operator-directed alternative. Do not embed Wry/WebKitGTK into a GPUI pane.

Interactive native artifacts use a versioned state protocol rather than an
ambient JavaScript bridge:

1. Read `ArtifactInteractionState` through the host.
2. Send a bounded `ArtifactInteractionCommand` against `base_revision`.
3. Render the returned proposed state.
4. Commit deliberately with `CommitArtifactInteraction`, optionally addressing
   an agent and attaching an operator message.

Commands are limited to 64 JSON-pointer patch operations and 64 KiB. A backend
adapter must enforce revision conflicts and authorization again. These types are
a desktop client contract; they do not create the missing server endpoints.

### Runtime terminal

`desktop_terminal` is a log/event surface, not a local shell. The UI owns a
`LogStreamModel` and feeds it canonical events/execution output through an
implementation of `RuntimeLogService`. The model provides:

- stream, level, agent, job, and text filters;
- follow/unfollow and jump-to-latest state;
- pause as a local arrival watermark while ingestion continues;
- forward/backward case-insensitive search with wraparound;
- bounded copy of visible records;
- bounded record count, total bytes, per-record bytes, query length, and
  materialized window size;
- duplicate suppression and non-monotonic sequence evidence; and
- local clear that retains the resume cursor and never deletes backend evidence.

The UI should virtualize `visible_window` rows and surface `unseen_count` while
paused or scrolled away. The default ceiling is 50,000 records / 16 MiB, with at
most 2,000 rows returned by a single window request.

`PtySurfaceService` is an explicit future boundary and returns `Unsupported`
unless the backend gains a governed session protocol. Do not implement shell
launching in Rust as a fallback.

## Deterministic fixtures

`DeterministicFixtureProvider` supplies stable, serializable
`WorkbenchFixture`s. All fixtures use a frozen timestamp, stable IDs, the 1920 ×
1080 reference viewport, and no live backend:

| Scenario | Required coverage |
| --- | --- |
| `full-workbench` | chat, safe HTML card, tasks, agents/topology, terminal, files, conversations, configuration |
| `waiting-approval` | interrupted run and a pending policy decision |
| `failed-run` | failed task/tool card and bounded stderr |
| `long-transcript` | 10,000 unique ordered transcript entries |
| `deep-tree` | 64 nested directory levels plus root/leaf |
| `config-pages` | Tools, Knowledge Bases, Agent Profiles, Schedules, and Configuration |

The desktop fixture CLI should parse `FixtureScenario`, load through the
`FixtureProvider` trait, seed the normal state projection, disable animation and
external effects, and render the same workbench widgets used in production. A
fixture must not grow a second fixture-only view hierarchy.

## Screenshot readiness and driver

The desktop binary must accept:

```text
--fixture NAME
--screenshot-ready-file PATH
--screenshot-width PX
--screenshot-height PX
--screenshot-scale-milli N
```

After state is projected and at least one fully settled frame has presented, it
must atomically write a serialized `ScreenshotReadiness::ready(...)` document to
the requested path. Populate the actual theme, density, fixture revision, frame
number, and viewport; readiness validation requires zero pending effects and
disabled animation. Write to a sibling temporary file, flush, then rename so the
driver never observes partial JSON.

`scripts/desktop-screenshot.sh` launches the executable under Cage with a
headless wlroots output and the software renderer. It polls and validates the
readiness document, captures with `grim`, verifies exact pixel dimensions using
ImageMagick, and then atomically moves the PNG into place. It rejects unknown
scenarios, unsafe/symlink targets, unbounded dimensions/timeouts, and accidental
overwrites.

Availability and capture commands:

```bash
scripts/desktop-screenshot.sh --check

scripts/desktop-screenshot.sh \
  --binary target/debug/punty-desktop \
  --scenario full-workbench \
  --output /tmp/punty-full-workbench.png \
  --width 1920 --height 1080 --scale-milli 1000
```

The driver was exercised end to end on the Fedora host with a deterministic
Wayland fixture executable: Cage launched, readiness gated capture, and `grim`
produced an 800 × 600 PNG whose dimensions and visible contents were inspected.
This validates the driver mechanics, not the as-yet-unwired desktop fixture CLI.

## Backend/API gaps that remain authoritative

The desktop cannot complete these capabilities by adding Rust-local logic:

- There is no persisted artifact-byte/state/interaction API matching
  `ArtifactHost`, including optimistic revision updates and commits visible to
  an addressed agent.
- There is no server-approved isolated HTML renderer/helper capability.
- There is no filtered resumable runtime-log stream; canonical run SSE plus
  execution queries must be adapted until one is added.
- There is no authenticated PTY protocol for create/attach/input/resize/output,
  ownership, policy approval, cancellation, and resume.

Adapters should report these as unavailable/degraded capabilities and preserve
the backend as the sole authority.

## Verification evidence

Tests cover stable-ID renderer replacement, unknown content preservation, all
required renderer registrations, inert HTML safety and bounded interaction
commands, 10,000-row transcript virtualization, terminal count/byte/window/copy
bounds, pause/follow/search semantics, deterministic fixtures, and fail-closed
screenshot readiness validation.

Once the root workspace is complete, run:

```bash
cargo fmt --all -- --check
cargo test -p desktop_artifacts -p desktop_terminal -p desktop_testing --locked
cargo clippy -p desktop_artifacts -p desktop_terminal -p desktop_testing \
  --all-targets --locked -- -D warnings
bash -n scripts/desktop-screenshot.sh
shellcheck scripts/desktop-screenshot.sh
scripts/desktop-screenshot.sh --check
```

All 28 package tests pass in the repository workspace (11 artifact, 9 terminal,
8 testing), and package-scoped Clippy passes with `-D warnings`. The screenshot
script passes Bash parsing, ShellCheck, and its live Fedora availability probe.
The full-workspace `cargo fmt --all -- --check` still reports formatting changes
in root-owned crates; the three crates documented here pass package-scoped
`cargo fmt -- --check`.
