# Phase 0 feasibility spikes: transport, artifacts, and screenshots

- Status: passed with bounded fallbacks
- Measured: 2026-08-10 on the target Fedora/Wayland workstation
- Scope: feasibility evidence only; this document does not select a production
  web engine or put framework/network behavior in widgets
- Related audit: [`CURRENT_REPOSITORY_INTEGRATION.md`](CURRENT_REPOSITORY_INTEGRATION.md)
- GPUI decision: [`ADR-0001-gpui-pin-and-adaptation-boundary.md`](ADR-0001-gpui-pin-and-adaptation-boundary.md)

## 1. Gate result

The desktop may proceed past Phase 0 with these constraints:

1. Typed asynchronous REST and canonical SSE resume work against the live
   authenticated backend with ordinary Tokio/Reqwest code. The resume cursor is
   the event envelope's per-run `sequence`, not the SSE `id` and not
   `Last-Event-ID`.
2. Do not generate the desktop client from the current OpenAPI document. Most
   response types are erased to `Any`, `EventEnvelope` is absent, and the SSE
   response is incorrectly advertised as generic JSON. Use hand-maintained
   transport DTOs behind traits until the Python routes receive response models
   and contract tests.
3. Do not embed Wry/WebKitGTK directly inside a GPUI message bubble. Wry's
   supported Wayland path needs a GTK container; the GPUI window is not a GTK
   widget hierarchy. The target also does not currently have either supported
   WebKitGTK development stack installed.
4. V1 can safely ship a native artifact card plus inert/static preview and an
   explicit isolated-view action. A future HTML engine belongs behind the
   `ArtifactRenderer` boundary, preferably out of process or in a separately
   owned top-level window after another measured spike.
5. Linux GPUI has no upstream headless renderer at the selected revision.
   Deterministic pixel tests are nevertheless feasible using a real app in a
   headless Cage/wlroots compositor and `grim`. This path was exercised at
   800x600 and 1920x1080 with software rendering.

These decisions preserve the mandatory structure: widgets consume read models
and dispatch actions; the API, artifact host, and screenshot driver remain
replaceable services.

## 2. Target host evidence

| Item | Measured value |
|---|---|
| OS | Fedora Linux 44 |
| Kernel | `7.1.6-201.fc44.x86_64` |
| Session | native Wayland (`XDG_SESSION_TYPE=wayland`, `WAYLAND_DISPLAY=wayland-1`) |
| Rust | Fedora `rustc/cargo 1.97.1`; no rustup shim |
| GPUI candidate | Zed commit `4bd1993783703e92affb781503916d1f152f599f`, GPUI `0.2.2` |
| GTK | GTK4 development files `4.22.4` installed |
| WebKitGTK | neither `webkitgtk6.0-devel` nor `webkit2gtk4.1-devel` installed |
| Screenshot stack | Cage `0.3.1`, wlroots `0.20.2`, wlr-randr `0.5.0`, grim `1.5.0` |
| GPU/display spike | the separately recorded GPUI spike compiled, linked, and mapped a native, non-XWayland window |

No WebKit packages were installed and no production renderer was selected in
this spike.

## 3. Typed asynchronous REST and SSE resume

### 3.1 Live wire behavior

The authoritative code is:

- `src/punty/api/auth.py` for bearer/session authentication;
- `src/punty/api/routers/core.py` for run and event routes;
- `src/punty/api/sse.py` for the SSE encoder and polling loop;
- `src/punty/events/models.py` for the actual event envelope.

Measured behavior against a fresh SQLite-backed instance with authentication
enabled:

- a bearer-authenticated typed `GET /api/v1/workspaces` deserialized correctly;
- an idempotent typed run create returned a run and emitted `run.created` at
  per-run sequence 1;
- a snapshot from `after_sequence=0` returned that one event;
- the live response had `Content-Type: text/event-stream; charset=utf-8`;
- the SSE frame `id` matched the JSON `event_id`;
- after deliberately dropping that response, creating a task emitted
  `task.created` at sequence 2;
- reconnecting with `after_sequence=1` returned sequence 2, not sequence 1;
- a snapshot from sequence 1 returned the same event and no duplicate;
- all REST and streaming requests used the same Reqwest connection pool and
  bearer credential.

The isolated Rust probe used cached, locked-capable versions `reqwest 0.12.28`,
`tokio 1.53.1`, `serde 1.0.229`, and `futures-util 0.3.33`. Its first offline
build completed in 8.38 seconds and printed:

```text
PASS ... first=1 resumed=2 kind=task.created ...
```

The backend log independently recorded 200/201 responses for workspace list,
run creation, both snapshots, both streams, and task creation.

### 3.2 Exact cursor and frame contract

The event stream currently:

- accepts `after_sequence: u64` as an exclusive resume boundary and returns
  events strictly newer than it;
- uses `id: <event_id>` and one compact JSON `data:` value per canonical event;
- emits no named `event:` field;
- emits `: heartbeat` comment frames after 12 idle seconds;
- drains journal rows in batches of 250;
- permits an optional comma-delimited `kinds` filter;
- does not inspect `Last-Event-ID`;
- exposes a snapshot capped at 1,000 rows per request.

The client must commit a cursor only after the event has been accepted by its
projection pipeline. On reconnect it should:

1. mark the selected run stale/reconnecting;
2. fetch snapshot pages after the last committed sequence until a page contains
   fewer than 1,000 rows;
3. verify the run ID and strictly increasing sequence;
4. deduplicate by `(run_id, sequence, event_id)` and preserve unknown kinds/raw
   payloads;
5. reduce and persist each accepted cursor;
6. open SSE with `after_sequence=<committed>`;
7. repeat with capped exponential backoff and jitter after transport failure.

Do not use the server-side `kinds` filter for the authoritative store; doing so
would create an intentionally incomplete projection. It is suitable only for a
disposable diagnostic stream.

### 3.3 Required trait boundaries

The transport crate should expose intent-oriented traits and keep Reqwest/Tokio
out of widgets and read models. Representative boundaries are:

```rust
#[async_trait]
pub trait PuntyApi: Send + Sync {
    async fn capabilities(&self) -> Result<Capabilities, ApiError>;
    async fn list_workspaces(&self) -> Result<Vec<Workspace>, ApiError>;
    async fn list_runs(&self, workspace: &WorkspaceId) -> Result<Vec<Run>, ApiError>;
    async fn send_message(&self, command: SendMessage) -> Result<CommandReceipt, ApiError>;
    async fn decide_approval(&self, command: DecideApproval) -> Result<Approval, ApiError>;
}

pub trait CredentialProvider: Send + Sync {
    fn bearer_token(&self) -> Result<SecretString, CredentialError>;
}

#[async_trait]
pub trait CanonicalEventSource: Send + Sync {
    async fn snapshot_page(
        &self,
        run: &RunId,
        after: EventSequence,
    ) -> Result<Vec<RawCanonicalEvent>, EventSourceError>;

    async fn subscribe(
        &self,
        run: &RunId,
        after: EventSequence,
    ) -> Result<CanonicalEventStream, EventSourceError>;
}

pub trait CursorStore: Send + Sync {
    fn load(&self, run: &RunId) -> Result<Option<EventCursor>, CursorError>;
    fn commit(&self, cursor: EventCursor) -> Result<(), CursorError>;
}
```

`RawCanonicalEvent` should retain the original JSON plus the typed envelope
fields required for ordering. Payload-specific decoding belongs in projection
reducers, with a safe unknown-event reducer. No service trait contains GPUI
types.

### 3.4 Backend API gaps exposed by the spike

These are backend contract gaps, not logic to reproduce in Rust:

1. OpenAPI lacks useful success schemas for most live endpoints. It omits the
   event envelope and describes SSE as `application/json` with an empty schema.
2. **Resolved after the spike:** `/api/v1/system/event-contract` now exposes
   vocabulary/envelope/API versions, current event kinds, and cursor semantics.
   Retention and build identity remain unspecified.
3. SSE does not accept a sequence-bearing standard resume header. This is not a
   correctness blocker for the native client because the query cursor works,
   but it must be explicit in the transport contract.
4. The stream has no retention boundary, epoch, or `410 Gone`/resync signal.
   Cursor validity after future pruning cannot be distinguished from an idle
   stream.
5. Snapshot has a fixed 1,000-row response with no `has_more`/next cursor.
   Repeated sequence paging works now, but the response should state this.
6. There are no SSE transport/reconnect tests in the current Python suite.
7. **Resolved after the spike:** message submission accepts `Idempotency-Key`;
   same-body retries return the original typed receipt and conflicting key reuse
   fails closed.

The current-repository audit lists the wider product API gaps. These were the
seven gaps directly relevant to the original transport spike; items 2 and 7
are retained here as historical findings with their resolution noted.

## 4. HTML artifact rendering on Fedora/Wayland

### 4.1 Options measured

| Option | Fedora/Wayland finding | Phase 0 result |
|---|---|---|
| Wry `0.55.1` | Official Linux build uses GTK3 + `webkit2gtk4.1`; Wayland requires `build_gtk` into a GTK `Container`. | Not an inline GPUI solution. |
| WebKitGTK 6.0/GTK4 directly | Fedora 44 packages exist, but development files are absent on this host. It would still require a separately integrated GTK widget/window and a Rust binding/security spike. | Deferred; no host mutation. |
| Wry child webview from a raw window handle | Official Wry documentation says Linux child-window construction is X11-only. | Rejected for the Wayland contract. |
| Separate GTK/WebKit top-level or helper process | Does not need to be a child of the GPUI render tree and gives a stronger failure/secret boundary. | Plausible future isolated viewer; not selected without a build/security spike. |
| Native card + inert preview/fallback | Requires no web runtime inside GPUI and keeps transcript/layout independent of engine availability. | Required V1 baseline. |
| System browser | Suitable only for an explicit operator-controlled export/open action; it cannot enforce the app's artifact policy. | Last-resort external action, never implicit inline rendering. |

The Wry constraint is architectural rather than a missing-package accident:
installing `webkit2gtk4.1-devel` would allow Wry to compile, but it would not turn
a GPUI pane into the GTK container required for its Wayland integration.

### 4.2 Renderer and host-policy boundaries

The message bubble asks a registry for a renderer and knows nothing about
WebKit, processes, filesystem paths, or network clients:

```rust
pub trait ArtifactRenderer: Send + Sync {
    fn descriptor(&self) -> &ArtifactRendererDescriptor;
    fn supports(&self, artifact: &ArtifactMetadata) -> bool;
    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview;
    fn open(
        &self,
        artifact: &ArtifactRef,
        host: &dyn ArtifactHost,
        policy: &ArtifactHostPolicy,
    ) -> Result<ArtifactSession, ArtifactError>;
}

#[async_trait]
pub trait ArtifactHost: Send + Sync {
    async fn fetch(&self, id: &ArtifactId) -> Result<BoundedArtifactBytes, ArtifactError>;
    async fn read_interaction_state(
        &self,
        id: &ArtifactId,
    ) -> Result<ArtifactInteractionState, ArtifactError>;
    async fn propose_interaction(
        &self,
        command: ArtifactInteractionCommand,
    ) -> Result<ArtifactInteractionState, ArtifactError>;
    async fn commit_interaction(
        &self,
        command: CommitArtifactInteraction,
    ) -> Result<CommandReceipt, ArtifactError>;
}
```

`ArtifactHostPolicy` is immutable per session and should include byte/time
limits, allowed media type, script mode, allowed custom origin, navigation and
download policy, bridge method allowlist, interaction schema/size/rate limits,
and a default-deny network policy. The renderer receives bytes, never an
absolute workspace or secret path.

### 4.3 Minimum security contract

Any future interactive HTML implementation must meet all of these before being
enabled:

- unique opaque origin per immutable artifact revision;
- ephemeral storage/session with cache, cookies, service workers, downloads,
  clipboard, geolocation, camera, microphone, USB, payment, and popups disabled;
- `default-src 'none'` CSP, with only the exact in-memory/custom-origin resources
  needed for that revision;
- no `file:`, `http:`, `https:`, loopback, data-directory, or workspace access by
  default; redirects and DNS rebinding must not bypass the policy;
- external navigation converted into a visible operator action;
- a versioned, schema-checked JSON bridge with no generic eval, filesystem,
  shell, token, API, or model method;
- interaction state sent through the existing Python artifact endpoints so the
  control plane remains authoritative;
- process termination, timeout, memory limits, crash fallback, and a renderer
  unavailable state;
- test fixtures proving network and file denial, CSP behavior, bridge rejection,
  revision conflict behavior, and recovery after renderer crash.

V1 can display the backend's CSP-hardened artifact preview only as an inert
rendered image/static representation or open the backend preview explicitly in
an isolated external surface. Showing trusted-looking raw HTML as live content
inside the GPUI process is not an acceptable fallback.

## 5. Deterministic screenshot harness

### 5.1 GPUI limitation and practical path

At the selected GPUI commit,
`gpui_platform::current_headless_renderer()` is gated behind test support and
returns `None` on Linux. GPUI's test context remains useful for actions, focus,
state, and structural assertions, but it does not produce Linux reference pixels.

The measured pixel path is:

```text
deterministic fixture/read models
  -> real release-like desktop executable
  -> Cage with wlroots headless backend and pixman renderer
  -> fixed custom output mode
  -> grim screencopy PNG
  -> dimensions/content sanity check
  -> perceptual and pixel-diff reports
```

This path was first proven with a real native Wayland GTK window. The independent
GPUI spike then compiled, linked, and mapped a native GPUI window on Hyprland;
its captured evidence is
[`gpui-wayland-fedora44.png`](../../spikes/gpui-fedora-wayland/evidence/gpui-wayland-fedora44.png).
The next testing-crate task is to automate that binary under the same nested
compositor and screencopy protocol.

Measured captures:

| Scenario | Result |
|---|---|
| Headless output + native window, 800x600 | valid RGB PNG; visually inspected; SHA-256 `d3775164783dca7a388b8acd685b4be672e4b42f7a6adfe8e9fc6f2152dc16cb` |
| Headless output + native window, 1920x1080 | valid RGB PNG, exact 1920x1080; visually inspected; SHA-256 `df85b7df571fb3771bb746881cc7a2ca362fa514718fdaa8ad7222a7115e2443` |

The fixed-size change requires `wlr-randr --custom-mode`; `--mode` rejects a
resolution that the synthetic output did not pre-advertise.

### 5.2 Harness controls required for determinism

- a `--fixture <scenario>` mode using frozen timestamps, IDs, ordering, metrics,
  content, and connection state;
- a `--screenshot-ready-file` or equivalent explicit readiness signal instead
  of sleeps;
- vendored/licensed test fonts or a recorded exact Fedora font package set;
- animations, cursor blinking, caret, hover, transient notifications, and
  reduced-motion differences disabled in screenshot mode;
- fixed theme, density, locale, timezone, scale, window/output size, and color
  profile;
- `WLR_RENDERER=pixman` for the deterministic baseline, plus a separate
  hardware-rendered smoke test;
- PNG dimension/alpha/content sanity checks before comparison;
- exact-diff output plus an agreed perceptual threshold and heatmap artifact;
- baselines reviewed at 1660x930, 1920x1080, and 2048x1152;
- manual tests on the real compositor for 125%/150% scaling, IME, accessibility,
  and GPU-specific behavior.

Cage `0.3.1` did not advertise fractional scaling, text-input, or several modern
desktop protocols to the fixture app. The headless harness therefore cannot
replace real-Hyprland acceptance for those behaviors.

The sandboxed command could not create its Wayland socket under `/run/user/1000`.
The same command passed with the narrowly approved compositor invocation. CI
must provide a writable, mode-0700 `XDG_RUNTIME_DIR` or run the compositor in an
appropriately isolated container/user session.

## 6. Exact reproduction commands

### 6.1 Inspect host prerequisites

```bash
uname -a
cat /etc/os-release
rustc --version
cargo --version
pkg-config --modversion gtk4
pkg-config --modversion webkitgtk-6.0
pkg-config --modversion webkit2gtk-4.1
rpm -q cage grim wlroots wlr-randr gtk4-devel \
  webkitgtk6.0-devel webkit2gtk4.1-devel
```

The two missing `pkg-config` and RPM queries are expected to fail on the measured
host; do not add `|| true` in a build prerequisite check.

### 6.2 Run the authenticated transport probe

The probe used an isolated API on port 18083 and a temporary SQLite/data root.
The production desktop test should put equivalent logic in `desktop_api`
integration tests rather than depending on this temporary port:

```bash
SPIKE_ROOT="$(mktemp -d /tmp/punty-rest-sse-spike.XXXXXX)"
export PUNTY_DATA_DIR="$SPIKE_ROOT/data"
export PUNTY_WORKSPACE_ROOT="$SPIKE_ROOT/workspaces"
export PUNTY_WORKSPACE_ALLOWED_ROOTS="$SPIKE_ROOT"
export PUNTY_ARTIFACT_ROOT="$SPIKE_ROOT/artifacts"
export PUNTY_DB_URL="sqlite:///$SPIKE_ROOT/data/harness.db"
export PUNTY_DEMO_SEED=false
export PUNTY_RUNTIME=demo
export PUNTY_AUTH_REQUIRED=true
export PUNTY_OPERATOR_TOKEN='replace-with-at-least-32-random-characters'
export PUNTY_LOCAL_EXECUTOR_ENABLED=false
export PUNTY_PODMAN_EXECUTOR_ENABLED=false
export PUNTY_SCHEDULER_ENABLED=false
PYTHONPATH=src .venv/bin/python -m uvicorn \
  punty.api.app:create_app --factory \
  --host 127.0.0.1 --port 18083
```

Then run the typed client test and assert the sequence 1 -> disconnect ->
sequence 2 behavior. Do not commit the operator token or temporary database.

### 6.3 Capture a fixed 1920x1080 nested-Wayland fixture

Substitute the desktop binary for the bounded `zenity` fixture below:

```bash
WLR_BACKENDS=headless \
WLR_HEADLESS_OUTPUTS=1 \
WLR_LIBINPUT_NO_DEVICES=1 \
WLR_RENDERER=pixman \
cage -d -- bash -lc '
  wlr-randr --output HEADLESS-1 --custom-mode 1920x1080@60Hz
  timeout 5s zenity --info \
    --title="Desktop Screenshot Spike" \
    --text="Punty deterministic fixture" \
    --width=1200 --height=800 &
  sleep 3
  grim -o HEADLESS-1 /tmp/punty-desktop-cage-1920.png
  wait || true
'
file /tmp/punty-desktop-cage-1920.png
identify /tmp/punty-desktop-cage-1920.png
sha256sum /tmp/punty-desktop-cage-1920.png
```

The production harness must replace the sleeps with an explicit ready signal.

## 7. Risks and follow-up gates

| Risk | Required mitigation/gate |
|---|---|
| OpenAPI drift from Pydantic/runtime | Backend response annotations plus serialized-fixture contract tests before generated client use. |
| Duplicate/lost events around reconnect | Snapshot-first recovery, sequence validation, committed cursor, reconnect integration tests, and an explicit retention/reset contract. |
| Full-power operator bearer in desktop memory | `CredentialProvider`, OS keyring/secret reference, redacted tracing, zeroization where practical, and later scoped desktop token. |
| Web engine compromises desktop secrets/state | Default native fallback; isolated process/session; no generic host bridge; default-deny file/network policy. |
| GTK/WebKit event-loop conflicts with GPUI | Do not attempt inline composition; only a separate top-level/process spike may change the fallback decision. |
| Screenshot flakes | Frozen fixtures, readiness handshake, pinned fonts/software renderer, diff artifacts, and real-compositor smoke tests. |
| Headless result diverges from NVIDIA/Hyprland | Keep hardware/real-compositor acceptance in addition to deterministic pixman baselines. |

## 8. Primary references

- [GPUI README and test support](https://github.com/zed-industries/zed/blob/4bd1993783703e92affb781503916d1f152f599f/crates/gpui/README.md)
- [Wry Linux/Wayland platform requirements](https://docs.rs/wry/0.55.1/wry/)
- [Wry `WebViewBuilder` Linux child-window limitation](https://docs.rs/wry/0.55.1/wry/struct.WebViewBuilder.html)
- [Wry Unix GTK container extension](https://docs.rs/wry/0.55.1/wry/trait.WebViewBuilderExtUnix.html)
- [Fedora 44 `webkitgtk6.0-devel` package](https://packages.fedoraproject.org/pkgs/webkitgtk/webkitgtk6.0-devel/fedora-44.html)
- [Fedora WebKitGTK package families](https://packages.fedoraproject.org/pkgs/webkitgtk/)
- [WebKitGTK custom URI scheme API](https://webkitgtk.org/reference/webkit2gtk/stable/method.WebContext.register_uri_scheme.html)
- [WebKitGTK website-data manager](https://webkitgtk.org/reference/webkit2gtk/stable/class.WebsiteDataManager.html)
