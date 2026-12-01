# Rust desktop workspace module plan

Status: accepted after Phase 0 spikes, 2026-08-10.

## Dependency direction

```text
desktop_theme
      ↓
desktop_components            desktop_api
      ↓                           ↓
desktop_shell                 desktop_state
      ↓                  ↙       ↓       ↘
desktop_widgets      desktop_artifacts  desktop_terminal
            \             |             /
                     desktop_app
                           ↓
                     desktop_gpui
                           ↓
                      apps/desktop

desktop_testing consumes framework-neutral public contracts and fixture-only
composition helpers; production crates never depend on desktop_testing.
```

Arrows mean “may be depended on by the item below.” If implementation details
require a shared type, move it inward rather than introducing a cycle. GPUI may
appear only in `desktop_gpui` and the isolated Phase 0 spike.

## Responsibilities

| Path | Responsibility | Forbidden authority |
|---|---|---|
| `apps/desktop` | argument parsing and composition entry point | domain logic, HTTP, concrete widgets |
| `desktop_app` | registries, effect coordination, persistence coordinator | GPUI, provider SDKs, backend lifecycle |
| `desktop_shell` | layout tree, widget/config registries, shell render model | concrete widget matches, HTTP |
| `desktop_state` | actions, reducers, selectors, cursor/read-model state | GPUI, direct effects |
| `desktop_api` | typed REST/SSE, auth, retries, capability discovery | widgets, lifecycle inference |
| `desktop_theme` | tokens, typography, density, semantic icon registry | GPUI types, widget colors |
| `desktop_components` | neutral reusable UI/render-node contracts | product workflows, HTTP |
| `desktop_widgets` | registered workbench/config page factories | direct I/O, widget-to-widget references |
| `desktop_artifacts` | message/artifact renderer registries and host policy | ambient file/network/secret access |
| `desktop_terminal` | bounded log viewport and future session trait | local shell execution |
| `desktop_gpui` | Wayland app/window, input, generic node rendering | backend/domain policy |
| `desktop_testing` | deterministic fixtures, mocks, screenshot scenarios | production credentials/state |

## V1 composition

The composition root registers every factory and page. The default three-column
layout comes from `assets/desktop/layouts/default-workbench.ron`; a compact/focus
preset demonstrates alternate-shell compatibility. Unknown widgets and pages
render recoverable placeholders.

The state/effect coordinator can run against either a real `PuntyApi` or the
deterministic mock service. Both paths dispatch the same actions and canonical
events. The application never branches widget behavior on “mock mode.”

## Integration gates

1. Each crate builds and tests without GPUI unless it is `desktop_gpui`.
2. Registry substitution/config-page/renderer tests pass.
3. Snapshot plus SSE resume tests prove no duplicate event reduction.
4. Mock fixture launches the exact production shell.
5. Real authenticated smoke covers workspace/run/select/send/stream/approval.
6. Native Wayland screenshot scenarios cover the supplied reference sizes.

