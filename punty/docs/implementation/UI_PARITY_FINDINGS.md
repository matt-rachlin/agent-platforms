# UI Parity Findings — target display, 2026-08-09

## Method

Both workbenches were rendered headlessly through the operator's installed Google Chrome 151 at an exact
**2560×1440** viewport (the probe-confirmed display size; the previously documented 2048×1152 was wrong)
and compared against the approved reference `docs/reference/frontend_mockup_v04.html` rendered at the same size.

```bash
# demo API + static workbench
PYTHONPATH=src .venv/bin/python -m uvicorn punty.api.app:create_app --factory \
  --host 127.0.0.1 --port 8000
# React workbench (5173 is occupied on this host by an unrelated dev server)
npx vite --host 127.0.0.1 --port 5174    # bound 5175
# screenshots via playwright driving channel="chrome", viewport 2560x1440, 6s settle
```

Evidence: `docs/implementation/evidence/{react,static,mockup}-2560x1440.png`.

## Layout result — both pass

| Surface | scrollWidth / clientWidth | scrollHeight / clientHeight | Events rendered | Console |
|---|---|---|---|---|
| React (`apps/web`) | 2560 / 2560 | 1440 / 1440 | 45 | one 404 (unresolved asset, non-fatal) |
| Static (`apps/static-demo`) | 2560 / 2560 | 1440 / 1440 | 45 | clean |

Neither surface clips, overflows, or leaves an unused external band at 2560×1440. Both correctly show the
seeded run in `interrupted` state with the pending `Outbound access to registry.fedoraproject.org` approval.

## Result that contradicts `BUILD_STATUS.md`

`BUILD_STATUS.md` frames the React app as "the intended production UI" and the static workbench as a
zero-build stand-in. **At the level of fidelity to the approved reference, the ordering is currently reversed.**

The static workbench already implements, and the React app does not:

1. **Live topology as a graph** — static draws root → children with connectors, matching the mockup. React
   renders a flat list of agent rows.
2. **Inline approval card in the transcript** — mockup and static both place the amber Approve/Deny card in
   the event stream where the approval occurred. React surfaces approvals only in the right inspector.
3. **Context / runtime panel** — static shows estimated context, run state, model, budget, event sequence.
   The mockup shows a fuller Context Budget with an allocation bar. React has neither.
4. **Policy summary with effective grants** — static lists workspace read/write, shell/tests, network egress,
   child capability expansion with ALLOW/SCOPED/APPROVAL/DENY. React has no policy panel.
5. **Structured event card types** — mockup renders semantically distinct cards (operator turn, agent turn,
   plan-created task grid, dynamic-team chips, tool-execution card with terminal output and a
   `workspace diff +824/-17 · 11 files · artifact test-report.json` line). Static renders typed cards with
   payload JSON. React renders every event with one generic time + kind + one-line-summary row.
6. **Chain verification affordance** — static has a `Verify chain` button; React does not expose it.

## Invariant violation to fix before the React app is promoted

`apps/web/src/components/BottomDrawer.tsx` renders **hardcoded fabricated terminal output** — a literal
`pytest -q` / `............... 15 passed` / `M src/punty/runtime/demo.py` block that is not derived
from any event or execution result. This breaks the stated invariant that *the API UI transcript is a
projection of canonical events* and it displays a test result that did not happen in the displayed run.
It must be replaced with real execution output (or an explicit empty state) before this component ships.

## Also outstanding on the React side

- Top bar lacks the mockup's CTX token meter and elapsed-time metric.
- Run sidebar has a single "Recent" group; the mockup groups Active / Today / Yesterday and shows per-run
  agent/tool/elapsed counts.
- Status bar lacks the mockup's keyboard hints (⌘K command, ⌘P files, ⌘⇧A agents).
- Event stream is not virtualized (45 events today; the spec calls for virtualization).
- No PTY WebSocket; the drawer terminal is static markup.
- `apps/web/src/styles.css` line 1 fetches DM Mono / Rubik / Urbanist from `fonts.googleapis.com`, so the
  workbench makes an **external network request on load**. Fixing this by dropping the fonts would change
  approved typography, and self-hosting adds redistributed binaries — either way it needs an ADR, so it is
  left as a recorded gap rather than changed unilaterally.

## Recommendation

Do not treat "React builds" as "React is the production UI". The React app compiles and is functionally
correct (typed client, real `EventSource` SSE, react-query invalidation, working approve/deny and composer),
but closing items 1–6 plus the `BottomDrawer` fabrication is the actual remaining L5-UI milestone.
