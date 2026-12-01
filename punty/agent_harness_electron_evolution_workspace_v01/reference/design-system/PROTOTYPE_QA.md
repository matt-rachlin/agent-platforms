# Lumen Slate Prototype QA

## Visual review

Reviewed at:

- 2048 × 1152
- 1600 × 900
- 1380 × 800

### Confirmed

- Eight worker agents fit in the roster at the primary target size.
- The Primary Agent is represented in the center header, not duplicated as a worker card.
- Worker selection scopes the central transcript.
- Selecting the same worker again, or clearing scope, returns to the Primary conversation.
- Message-type filters combine with worker scope.
- The running-shell selector changes the terminal context.
- Tools / KB / Agents / Cron / Conf tabs switch correctly.
- Toggles retain centered knob travel.
- Sidebars scroll internally at smaller viewports.
- The transcript remains the visual center of attention.
- No panel or text overlap was observed in the three validation renders.
- No unused black region appears below the application.

## Interaction tests

- Worker cards found: 8.
- Worker transcript scope: passed.
- Message filter toggles: passed.
- Configuration tab switching: passed.
- Managed-shell selection: passed.

## Production follow-up

- Replace prototype glyphs with one normalized SVG icon family.
- Bundle fonts locally.
- Run automated accessibility checks.
- Add keyboard navigation and visible focus to every interactive item.
- Virtualize transcript, file tree, event stream and large agent lists.
- Add real backend reconnect/gap recovery.
- Isolate HTML artifacts using sandboxed iframe/webview rules.
- Verify reduced-motion behavior.

## Recorded interaction assertions

- Worker cards present: `8`.
- Selecting Sentry updates scope to `Viewing Sentry`.
- Sentry scope displays two owned entries with all message filters enabled.
- Disabling Approvals leaves only Sentry's worker message visible.
- KB tab resolves to `display: block` after selection.
- Selecting Delta's shell updates terminal context to `shell sh-b92 · Delta · pid 48377 · managed`.
- Changing the Primary Agent to Analyst updates prior Primary-agent actor labels for demonstration without changing worker cards.
