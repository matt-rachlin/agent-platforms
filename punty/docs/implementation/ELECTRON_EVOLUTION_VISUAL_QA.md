# Electron Evolution Visual QA

## Disposition

Recursive visual acceptance is **pass after cycle 4**. The final fixed-epoch baseline
contains 26 PNG captures plus structural metrics, the independent non-updating gate
reports exact RGBA and exact JSON identity, and every final PNG was inspected at original
pixels.

Cycle 3 is intentionally retained in this record because it exposed a false-positive in
the then-current automation: the expanded authoritative consent envelope placed both
approval decisions below the transcript scrollport, while a viewport-only DOM check still
reported the `Deny` control as contained. Cycle 4 bounded the evidence in its own readable
scroll region, kept both one-shot decisions persistently visible, and made the gate verify
the actual transcript scrollport as well as the card and browser viewport.

This is an iterative QA record under
`punty_electron_evolution_workspace_v01/docs/08_RECURSIVE_VISUAL_QA.md`. Pixel
identity is one gate; it is not treated as a substitute for human inspection.

## Final evidence identity

- Evidence directory: `docs/implementation/evidence/electron-workbench/` (26 PNGs and
  `metrics.json`).
- Reproducible timestamp: `SOURCE_DATE_EPOCH=1786413600`, rendered as
  `2026-08-11T02:00:00.000Z`.
- Recursive SHA-256 over sorted per-file SHA-256 records:
  `4984777df84225743967b9b022731c78326de6899750235b33ef492c4890cbdb`.
- Approval capture:
  `1e1e0e02a8fcb4ef33ea42c667742dfe0c738569db5065ecf02c7299183c28fb`.
- 200% text capture:
  `a0b17c6762f20265ea8e8ac2a86e36bb11db3320520d4107788f7e2669e625e1`.
- Minimum-viewport capture:
  `9b2d515b7f3e6d33b29b9ebf2ba432b7d8cacb188d38e1bdaa044b4fcfb7f9dd`.
- Disabled-provider capture:
  `17679cada48949ad33e61b72f83c19f1662cd84ea2d0cc0673c8855253d7942d`.
- Git-conflict capture:
  `24ba58292a9b3477c2f40f2ab3c9e75a32ca0e135dd2c5b222a42dec0db6e26a`.
- Structural metrics:
  `c2aeb6a9e57717bfc73915df08a49aac9ad1da13033e49ecceb10e456b53b523`.

The content identity can be reproduced from the repository root with:

```bash
find docs/implementation/evidence/electron-workbench -maxdepth 1 -type f -print0 \
  | sort -z | xargs -0 sha256sum | sha256sum
```

The integration commit records the final Git tree; this report does not guess a tree
identity from an uncommitted worktree.

## Final automated evidence

The intentional baseline refresh and the independent read-only comparison both passed:

```bash
SOURCE_DATE_EPOCH=1786413600 UPDATE_VISUAL_BASELINES=1 npm run test:visual
SOURCE_DATE_EPOCH=1786413600 npm run test:visual
```

The non-updating command rebuilt the Electron renderer, rendered every candidate into a
temporary directory, and deleted the candidates after comparison. It reported:

- 26 of 26 exact-RGBA captures with 0 differing pixels;
- 26 of 26 exact-JSON structural captures with 0 differences;
- 0 unsupported media capabilities;
- 0 layout diagnostics and 0 body-overflow failures;
- 16 mounted widgets and seven configuration tabs in every capture;
- 3,054 deterministic DOM accessibility checks with 0 violations;
- all named internal scroll containers with nonzero usable height;
- approval evidence present and usable in a 141 px client-height internal region with
  252 px of readable scroll content;
- `Deny` fully inside the approval card, transcript scrollport, and viewport with 6.26:1
  foreground/background contrast;
- `Approve once` fully inside the same boundaries with 5.56:1 contrast;
- at 200% text, `All states` and `Load` present, visible, and contained, a 2.0 measured
  text factor, and a 26 px transcript body font;
- dense fixtures containing 8 task rows, 18 managed-shell rows, 41 transcript rows, and
  78 workspace-tree rows;
- the disabled-provider projection rendered as unavailable and the Git-conflict fixture
  rendered three explicit conflict markers.

The deterministic accessibility contract checks control, button, link, dialog and
landmark names, image alternatives, duplicate IDs, and ARIA tab relationships. It is not
an assistive-technology run or a complete WCAG audit.

## Matrix and original-pixel inspection

Every final capture was opened at original resolution and inspected, including all four
default viewports and every non-default state:

| Contract dimension | Captures and observations |
| --- | --- |
| Default viewports | 2048×1152, 1920×1080, 1600×900, and 1380×800; app and three columns remain contained, minimum viewport remains usable. |
| Scale and media | 1.25× and 1.5× device scale, 2× text scale, reduced motion, reduced transparency, and forced colors; requested media states were actually exposed by `matchMedia`. |
| Skills and Hooks | Registry pages, Skill editor, Hook editor, keyboard palette, and pointer-opened palette; modal and palette bounds remain inside the viewport and disabled/unavailable actions remain visually distinct. |
| Density | 8, 20, and 100 delegated agents plus the long-content state; capacity is handled through internal scrolling without shrinking or overflowing the application. |
| Operational states | Delegated scope, filtered empty, empty transcript, stale/reconnecting, approval waiting, unavailable provider, and Git conflict. |
| Git workspace truthfulness | The fixture labels main as operator-owned/protected/clean, distinguishes the integration worktree from linked agent worktrees, exposes private-remote health, distinguishes clean/dirty state, and renders workspace plus linked-worktree conflicts textually rather than by color alone. |
| Consent truthfulness | The card names the immutable Skill version, operation, side effect, affected target, selector and argument fingerprints, effective authority, actor, workspace, once-only duration, and continuation. Evidence scrolls independently; `Deny` and `Approve once` stay visible. |

The forced-colors capture preserves boundaries and textual status, reduced transparency
removes palette backdrop blur, stale notices appear in each affected projection, and the
unavailable-provider state shows `Unavailable` in both inference selectors rather than
inventing a model.

## Recursive inspection log

### Cycle 1 — original prototype defects

Human inspection found a blank, low-contrast `Deny` action and clipped `All states` and
`Load` controls at 200% text. Cycle 2 added explicit button ink, bounded fixed-panel
tracks, and structural assertions. Those defects remain closed in the final evidence.

### Cycle 2 — original remediation

The full 26-state baseline refresh, independent exact comparison, and human reinspection
passed. At that point the approval fixture contained only a short placeholder rather than
the final producer-specific consent envelope.

### Cycle 3 — consent regression and automation false-pass

After the consent and Git/configuration work landed, the full fixed-epoch update and
non-updating gate both passed. Original-pixel inspection of `approval-1600x900.png`
nevertheless found a P1: the complete consent table made the card 364 px tall and placed
both decisions at y=577–605, below the transcript scrollport ending at y=522. The old
metric compared the button only with the card and browser viewport, so it incorrectly
reported containment.

### Cycle 4 — bounded evidence and scrollport-aware gate

The approval card now has a viewport-bounded 260 px block size. Its complete consent
table scrolls internally, while its decision row stays outside that internal scroller.
The measurement contract records both buttons, the containing card, and the nearest
transcript scrollport; a button must be fully inside all clipping boundaries and meet
4.5:1 contrast. It separately requires the consent evidence region to be present, usable,
and genuinely scrollable.

After the measurement refinement, the entire baseline-update/non-update pair was run
again, not only the approval capture. Original-pixel reinspection of the complete final
matrix found no additional P0/P1/P2 issue.

Observable P0/P1/P2 defects remaining after cycle 4: **0**.

## Fixture proof versus authenticated Electron proof

The screenshot matrix is deterministic fixture-renderer proof. The built renderer is
served to headless Chrome from a bounded temporary loopback server with `fixture` query
parameters. It proves layout, state rendering, accessibility invariants, and baseline
stability; it does not prove live Python projections or persistent storage.

The separate current-tree command also passed:

```bash
npm --workspace @punty/electron run test:live-auth
```

That smoke launched the real Electron main/renderer through `app://punty` against
a bounded temporary loopback data-plane stub. It verified the main-process-owned bearer
authentication path and is transport evidence, not a live-backend end-to-end visual run.

## Remaining coverage limits

- Device-scale captures are not an operating-system desktop UI-zoom test.
- Screenshots run in headless Chrome; the real Electron check is transport-focused.
- Numeric contrast enforcement targets the two safety-critical approval decisions; a
  comprehensive all-text contrast audit is not present.
- Keyboard palette opening is exercised, but full focus traversal, hover/pressed states,
  motion interruption, and screen-reader behavior are not exhaustively automated.
- Fixture screenshots cannot replace a bounded live-backend visual smoke when such a
  backend is deliberately provisioned.
