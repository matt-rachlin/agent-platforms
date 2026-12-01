# Native desktop release-readiness audit

Status: automated release gate passed; manual native-desktop approval remains  
Observed: 2026-08-10 on Fedora 44/Wayland  
Scope: the completion target in `CODEX_CONTINUATION_PROMPT.md`, followed by the
more detailed acceptance tests in `docs/07_ACCEPTANCE_TESTS.md`

The live working tree is authoritative and intentionally dirty. This report
separates a present interface from a completed operator workflow. An honest
capability-unavailable card is good architecture, but it does not satisfy an
acceptance test that requires the capability to work.

## Completion-target matrix

| Target | Status | Live evidence |
| --- | --- | --- |
| Native Fedora Wayland launch | Implemented and measured | `docs/desktop/handoffs/GPUI_DESIGN_HANDOFF.md` records a mapped `xwayland: false` window at the exact GPUI pin. `desktop_gpui` is the only framework adapter. |
| Connect to Python Punty | Implemented | `crates/desktop_app/src/effects.rs:138-248` performs auth/health/capability/query bootstrap through `PuntyApi`; `:458-582` owns cursor-based SSE recovery. |
| List/create/select workspaces and runs | Implemented baseline | `crates/desktop_widgets/src/workspace.rs` provides selectors plus first-workspace and new-conversation forms. `DesktopAction::CreateWorkspace/CreateRun` execute through `effects.rs`, select the authoritative response, and hydrate/follow a newly created run. |
| Stream a canonical transcript | Implemented with a scale caveat | `effects.rs:360-376,458-582` hydrates snapshots and resumes SSE; `desktop_widgets/src/transcript.rs` renders through `MessageRendererRegistry`. The widget takes only the last 120 rows rather than integrating the existing variable-height virtualizer. |
| Display tasks and live agents | Implemented | `desktop_widgets/src/tasks.rs` supports filtering, authored title/description/assignee creation, complete, and remove; `agents.rs` renders the selected run and supports choosing the active agent. |
| Display a live topology graph | Implemented baseline | `desktop_state/src/model.rs` derives parent/team edges. `desktop_widgets/src/agents.rs` renders a cycle-safe, unbounded layered projection with explicit edge navigation, agent focus actions, and two-axis scrolling. |
| Send messages with model/mode/thinking controls | Implemented | `desktop_widgets/src/inference.rs:44-209` derives provider-native reasoning choices; `composer.rs:137-166` sends those exact choices and the active agent. Enter/Shift+Enter behavior is implemented in `desktop_gpui/src/text_input.rs`. |
| Display and decide approvals | Implemented baseline | `transcript.rs:194-202,414-445` renders approve-once/deny actions and dispatches the backend command. The API's broader approval scopes/comments are not exposed. |
| Browse workspace files and Git state | Implemented read/view baseline | `workspace.rs` shows backend file and Git projections. `effects.rs` retains bounded UTF-8-safe file or textual artifact content, and `resource.rs` renders the selected resource in a dedicated workbench pane. HTML remains inert source. |
| Show workspace conversations | Implemented for the v1 run-to-conversation mapping | `workspace.rs` lists/selects runs and creates a backend-authoritative conversation/run with agent, model, budget, and initial-message controls. Rename/archive/pin/search/fork actions do not exist. |
| Show runtime/tool output | Partial | `desktop_widgets/src/terminal.rs` displays persisted execution results with local search/pause/clear. It does not use the richer `desktop_terminal::LogStreamModel`, has no live filtered log endpoint, agent/job filters, follow/jump UI, or copy action. |
| Tools, KB, Agent, Cron, Conf plugins | Implemented baseline, with depth gaps | Tools enable/disable and Agent create/edit/retire are wired. KB creates/attaches/detaches/reindexes named backend resources. Conf validates and saves local endpoint/layout/notification/log preferences. Cron creates, edits, pauses, runs, and archives durable schedules. |
| Persist layout, theme, window and selection | Implemented baseline | `desktop_app/src/persistence.rs` uses versioned private XDG files and restores safe placement, selection, and local preferences. The only shipped theme/density remains `plum-charcoal`/compact; endpoint and startup-layout changes intentionally apply after restart. |
| Deterministic mock/fixture mode | Implemented | `--mock` is in the production graph; named QA fixtures remain behind the non-default `fixtures` feature. Post-present readiness is used by `scripts/desktop-screenshot.sh`. |
| Match reference and remain usable at operator sizes | Deterministic matrix inspected; **manual approval remains** | Full-workbench captures exist at 1660x930, 1920x1080, and 2048x1152, and the five additional fixtures were captured at 1920x1080. Inspection caught and drove fixes for zero-height list rows, nested full-height panels, and latest-event following. Reviewed baselines/diffs and real-compositor 125%/150% evidence remain absent. |

## Open release blockers

### P0 — completion claims that are not yet true

1. **Integrated visual acceptance still needs its manual half.** The rebuilt
   fixture binary produced and passed visual inspection at all three required
   full-workbench sizes plus every named 1920x1080 scenario. The captured review
   exposed and then verified fixes for collapsed transcript/list rows, nested
   panel sizing, latest-event following, approval visibility, 10,000-row end
   position, deep-file scrolling, and form/config reachability. Before promotion,
   compare and approve baselines against the supplied HTML contract, exercise
   keyboard and pointer scrolling, and manually test 125%/150% scaling, IME,
   accessibility, and hardware rendering on the actual compositor. Cage cannot
   establish those facts.

### P1 — required acceptance depth and high-value operator workflows

1. **Transcript scale and provenance actions.** `transcript.rs:21,67-103` keeps
   the newest 120 items and calls them virtual rows; it does not use
   `desktop_artifacts::TranscriptVirtualizer`, expose scroll-driven windows,
   support partial deltas, or offer copy/export with provenance. The model's
   10,000-row unit test is necessary but does not prove the GPUI transcript.

2. **Workspace lifecycle and file management.** Workspace creation is now wired,
   and the API trait also exposes archive, write/delete/upload/download, and ZIP
   download. The desktop still has no portal picker, archive form, file filter/search, upload target chooser,
   download/export destination, editor, or archive button. The backend list is
   recursive/capped rather than lazy and emits no file-change event, as recorded
   in `CURRENT_REPOSITORY_INTEGRATION.md`.

3. **Model/provider management.** The typed API contains provider discovery and
   model register/update/remove/refresh (`desktop_api/src/service.rs:115-128`),
   but those commands have no `DesktopAction`, effect, or configuration page.
   Inference selection works only for routes already configured in Python.

4. **Runtime integration.** The bounded, tested log model in
   `desktop_terminal/src/model.rs` is not wired to the runtime widget. The live
   backend has only canonical SSE plus execution queries, not a filtered
   resumable log stream. A UI adapter can still provide bounded local
   follow/pause/search/copy, but it must not invent a PTY or backend evidence.

5. **Configuration workflow depth.** KB and local-preference baselines are
   functional. Cron now creates and edits schedules, and task creation collects
   title, description, and an optional live-agent assignment. Agent supports
   create/edit/retire but not clone or client-side schema diagnostics. Memory
   create/search/edit/archive/delete has no native-desktop surface.

6. **Authentication ergonomics.** The bearer transport is appropriately
   redacted and never persisted, but only an environment credential provider is
   integrated. An application-menu launch cannot unlock an authenticated local
   backend unless the graphical session already owns that environment variable.
   A keyring-backed credential provider or explicit unlock UI is still needed;
   never place the token in the desktop entry.

7. **Release measurement and reproducibility.** First-use startup, input/frame
   latency, 1,000-event bursts, 10,000-row transcript scroll, memory, release
   size, and fractional scaling are unmeasured for the combined workbench. A
   source RPM is not honest yet because Cargo sources are not vendored and no
   reviewed third-party license inventory exists. `deploy/desktop/install.sh`
   provides a deterministic staging boundary for later RPM `%install` work.

## Packaging and QA evidence

The repository now includes:

- `deploy/desktop/dev.punty.Desktop.desktop` — launcher using the exact
  Wayland application ID, with no credential or backend supervision;
- `deploy/desktop/dev.punty.Desktop.svg` — scalable repository-owned app
  icon using the theme palette;
- `deploy/desktop/dev.punty.Desktop.metainfo.xml` — AppStream metadata;
- `deploy/desktop/install.sh` and `uninstall.sh` — exact-file installation,
  staging, dry-run, and confirmed removal while preserving all user/backend
  state;
- `deploy/desktop/bundle.sh` — reproducible single-root binary distribution
  archive with path validation;
- `deploy/desktop/validate.sh` — desktop/AppStream/XML/ShellCheck validation,
  temporary staged install/uninstall, CLI identity, and dynamic-link checks;
- `docs/desktop/FEDORA_RUNBOOK.md` — build, backend, auth, launch, visual QA,
  and address-in-use recovery.

Fresh packaging validation on Fedora 44:

```text
deploy/desktop/validate.sh --binary target/debug/punty-desktop
  AppStream validation successful
  staged install/uninstall successful under /tmp
  CLI identity/help and dynamic links valid
  desktop package validation passed

cargo build --release --locked --offline -p punty-desktop
  production feature graph built successfully
  stripped PIE executable: 27 MiB
  no RPATH/RUNPATH and no unresolved dynamic libraries
  accepted upstream future-incompatibility warning: proc-macro-error2 2.0.1

deploy/desktop/bundle.sh (run twice from the same release binary)
  byte-identical tar.xz archives
  every entry remained below punty-desktop-0.1.0/
  extracted installer staged all six files with 0755/0644 modes
```

Fresh combined-tree validation after the completion pass (`make release-gate-full`):

```text
cargo test --workspace --all-targets --locked
  all Rust unit, integration, fixture, and documentation tests passed

cargo clippy --workspace --all-targets --locked -- -D warnings
cargo fmt --all -- --check
  passed (accepted upstream future-incompatibility warning: proc-macro-error2 2.0.1)

uv run ruff check .
targeted ruff format --check for the six changed Python modules/tests
scripts/validate-contracts.py
git diff --check
  passed; 14 schemas, 5 examples, 188 tools, and 109 event kinds validated

apps/web: 22 tests, TypeScript check, and the Vite production build passed

Python deterministic/PostgreSQL/real-container phase: 374 passed, 0 skipped,
7 live tests deselected. Live local inference phase: 7 passed. The earlier
`TestClient` stall was isolated to the managed sandbox denying AnyIO's
cross-thread socket wakeup; the same suite passes normally on the target host.

The hash-locked API image also passed a separate authenticated, read-only,
capability-dropped runtime smoke. The digest-pinned worker image passed all 47
real-container sandbox/adversarial tests inside the deterministic phase.
```

The exact deterministic PNGs and dimensions are under
`docs/implementation/evidence/`: full-workbench at 1660x930, 1920x1080, and
2048x1152; waiting-approval, failed-run, long-transcript, deep-tree, and
config-pages at 1920x1080.

This packaging result does not override the product blockers above. Final
promotion requires a stable combined tree, all workspace tests/Clippy/format
gates, a production release build, live authenticated smoke coverage, and visual
approval of the exact binaries being packaged.
