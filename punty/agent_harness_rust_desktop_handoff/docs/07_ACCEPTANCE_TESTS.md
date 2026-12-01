# 07 — Acceptance Tests

## A. Platform

- Builds from a clean checkout on the target Fedora system.
- Launches natively under Wayland.
- Survives common fractional scaling.
- Restores window geometry without placing the window off-screen.
- Uses XDG locations for configuration/cache/state.
- Does not require privileged execution.

## B. Backend integration

- Discovers backend capabilities.
- Lists and selects workspaces.
- Lists and loads runs/conversations.
- Streams canonical events.
- Resumes the stream after disconnect using sequence cursor.
- Sends a message with mode and optional agent/model override.
- Cancels a run through backend command.
- Lists and decides approvals.
- Unknown event kinds render safely.
- UI shows stale/disconnected state.

## C. Modularity

- Widget substitution test passes.
- New config page registration test passes.
- New message renderer registration test passes.
- Alternate layout preset test passes.
- GPUI-free domain/API crates compile independently.
- Static dependency check finds no concrete widget-to-widget import.
- Theme swap changes the whole app without editing widgets.

## D. Tasks and agents

- Task states and assignments update from canonical events.
- Agent roster tracks lifecycle.
- Topology supports arbitrary node count and non-tree edges.
- Agent selection updates inspector/composer context.
- Non-color state indication is present.
- Large graph remains navigable.

## E. Transcript

- Handles at least 10,000 event/message rows through virtualization.
- Supports partial streaming content.
- Renders text, Markdown, code, tool results, approvals, images, files, and HTML artifacts.
- Fallback renderer displays unknown content.
- Verbose tool output can be opened in terminal without duplicating canonical state.
- Copy/export retains provenance metadata.

## F. Workspace

- Directory picker uses the portal and creates/selects a workspace through backend.
- Deep file tree loads lazily.
- Search/filter works.
- Git status matches backend projection.
- Path escape and unsafe symlink tests fail safely.
- Missing/moved directory has a recovery state.
- File changes update without full application restart.

## G. Configuration notebook

- Tools page lists health/version/effective state.
- KB page attaches and detaches a knowledge base.
- Agent page creates/edits/clones a definition with schema validation.
- Cron page creates, edits, pauses, runs, and removes a schedule.
- Conf page persists local preferences.
- A sixth test page can be registered with no notebook source edit.

## H. Terminal and artifacts

- Runtime stream filters by agent/job.
- Follow/pause/search/copy work.
- Large output does not freeze the UI.
- HTML artifacts have no direct file access.
- Network is denied unless explicitly allowed by artifact policy.
- Renderer failure produces a safe fallback.
- External links require explicit operator action.

## I. Visual

Manual review at:
- 1660×930;
- 1920×1080;
- 2048×1152.

Verify:
- no clipped labels;
- no icon/text overlaps;
- all panes use space;
- splitters remain reachable;
- composer and approvals remain visible;
- minimum sizes prevent unusable panes;
- color/status semantics match design;
- focus is visible.

## J. Performance

Targets for the initial workstation:

- first useful window under 1.5 seconds after process start, excluding unavailable backend wait;
- input-to-render under 16 ms for ordinary interactions;
- transcript scroll remains smooth with 10,000 items;
- event burst of 1,000 updates does not lock the UI;
- inactive widgets do not continuously redraw;
- memory use is measured and documented.

Targets are subject to measured adjustment, but regressions require explanation.
