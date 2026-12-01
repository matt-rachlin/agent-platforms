# Widget and layout platform contracts

## Authority

The authoritative serialized contracts are:

- `schemas/widget-manifest.schema.json` for widget metadata (`schema_version: 1`);
- `schemas/layout-manifest.schema.json` for hierarchical layouts (`schemaVersion: 2`).

The same schemas under `packages/widget-runtime/schemas/` are package-distribution
mirrors. `scripts/validate-contracts.py` rejects semantic drift between either
package mirror and its root authority. Contract changes therefore start in root
`schemas/`, update the mirror in the same change, and then update runtime types,
migrations, examples, and tests as needed. Both schemas use draft 2020-12 and stable
root `$id` values.

The current examples are `examples/widgets/task-list.widget.v1.json` and
`examples/layouts/default-workbench.layout.v2.json`. The schema-1 layout under
`examples/layouts/migrations/` is intentionally a migration input, not a valid
schema-2 example, so the normal validator does not mistake legacy input for the
current wire contract.

## Layout load and migration seam

Serialized layout data crosses into the widget runtime through `migrateLayout` in
`packages/widget-runtime/src/layout.ts`. It detects the declared schema version,
applies registered one-version-at-a-time migrations, parses the current shape, and
runs semantic validation. The default registry currently owns the deterministic
`layout-schema-1-to-2` migration. A future schema version must add the next adjacent
migration; it must not make an old manifest jump multiple versions or silently
reinterpret a future version.

After migration, composition code registers the manifest in
`LayoutPresetRegistry`. `WorkbenchRuntime.resolvePreset` or `resolveLayout` resolves
the tree. A shell layout host only renders the resolved discriminated union; it does
not own a separate layout model. The six stable node kinds are:

1. `split`
2. `stack`
3. `tabs`
4. `widget`
5. `overlay-slot`
6. `conditional`

The root default-workbench file is a canonical fixture and handoff contract. Loading
it into an application remains an explicit composition action: import it, migrate
it, and register the resulting preset. Merely adding the JSON file does not mutate a
running shell.

## Widget registration seam

A serialized widget manifest is an interchange and validation contract. In the
current compile-time plugin phase, trusted application composition translates it to
a `WidgetRegistration` containing the descriptor and factory, then registers it in
`WidgetRegistry`. The `factory` string is declarative identity; the runtime does not
dynamically import arbitrary manifest paths.

`WorkbenchRuntime` resolves every `widgetId` through `WidgetRegistry`. An unknown ID
produces a recoverable `widget.missing` diagnostic with the original widget and
instance IDs. The host must render that diagnostic as a placeholder instead of
dropping the tree or blanking the app.

Registration and replacement are late-bound. Each registry mutation increments its
revision. A subsequent layout resolution sees a newly registered widget, and a
subsequent resolution/mount sees a replacement factory. Registries deliberately do
not own a UI subscription mechanism; application composition is responsible for
observing its registration lifecycle or revision and requesting another resolve.
Already-mounted output is not mutated behind the host's back.

## Registry and service seams

`WorkbenchRegistries` is the application-shell dependency and owns the ten platform
registries required by the architecture:

- widgets;
- configuration pages;
- transcript renderers;
- artifact renderers;
- typed commands;
- Skill slash commands;
- Hook UI contributions;
- icons;
- layout presets;
- themes.

The shell and notebook consume these registries rather than importing concrete
domain panes. A widget receives a scoped `WidgetContext`: projection reads, typed
service access, command dispatch, event subscription, navigation/selection,
versioned local state, theme, palette, notification, telemetry, and accessibility
ports. Fetch, EventSource, Electron IPC, filesystem, process, and Git imports remain
outside widget implementations and are enforced by the package boundary check.

Backend objects remain authoritative. Layout settings and widget-local presentation
state do not become a second copy of workspace, run, task, agent, Skill, Hook, Git,
process, or artifact state.

## Settings, state, and recovery contract

`settingsSchema` and `stateSchema` are enforced runtime boundaries, not descriptive
metadata. The widget runtime compiles a bounded, local-reference-only JSON Schema
subset and rejects remote/dynamic references, regular expressions, unresolved or
cyclic local references, excessive reference expansion, and excessive schema or
instance depth, node count, or encoded size. Layout-owned settings are validated,
cloned, and deeply frozen before a factory receives them.

Presentation state is validated when loaded, after the final declared migration,
and before every `set` or `update`. Failed validation never replaces the last valid
state. A successful version migration is persisted immediately so the same migration
is not replayed on the next mount. The production workbench store uses a versioned,
bounded renderer `localStorage` document with an injectable storage port for tests and
alternate hosts. Corrupt or legacy primary storage is quarantined: a valid fallback is
repaired into both stores, otherwise an empty version-1 document is installed. Each
widget mount also has an isolated diagnostic boundary, so one bad state record or
factory cannot blank the hierarchical shell.

When renderer storage rejects a write, the synchronized in-memory fallback preserves
the current session but cannot promise restart durability. This is an explicit
degraded presentation-state condition; no backend authority or command state is ever
stored in this channel.

## Verification seams

`scripts/validate-contracts.py` meta-validates every root schema, validates current
widget/layout examples, and checks root/package schema parity. The focused Python
contract tests assert the authoritative location, exact six-kind union, default
workbench structure, and the legacy/current distinction. The companion Node test
executes the real runtime to prove schema-1 migration, all six migrated node kinds,
recoverable unknown-widget placeholders, state/settings validation and migration,
corrupt-store recovery, late registration, and registry-only replacement.

Run:

```text
python scripts/validate-contracts.py
pytest -q tests/test_widget_contract_authority.py
npm --workspace @punty/widget-runtime run test
npm --workspace @punty/widget-runtime run test:boundaries
```
