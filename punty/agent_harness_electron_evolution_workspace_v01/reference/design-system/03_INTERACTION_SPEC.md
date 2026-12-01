# Lumen Slate Interaction Specification

## 1. Primary Agent model

The operator communicates with the **Primary Agent**.

Any eligible agent definition can be selected as Primary Agent. The selection appears in the center header.

The Worker Agents panel contains only agents spawned or attached by the Primary Agent. It never duplicates the Primary Agent as a worker card.

Changing the Primary Agent affects subsequent turns; it does not rewrite prior transcript attribution.

---

## 2. Transcript scopes

### Primary conversation

Default scope. Shows all enabled message types across the conversation.

### Worker scope

Selecting a worker card scopes the transcript to entries owned by that worker:

- worker messages;
- worker tool calls/results;
- worker approvals;
- worker artifacts;
- worker-scoped progress and errors.

Selecting the same worker again clears the scope. The `Primary conversation` chip also clears worker scope.

Worker scope and message-type filters combine using logical AND.

---

## 3. Message-type filtering

The transcript exposes independent toggles:

- User
- Primary
- Workers
- Tools
- System
- Approvals
- Artifacts

`All` restores every type.

Rules:

- Multiple types may be active.
- Filters remain stable while changing worker scope.
- The UI displays an explicit empty state when no item matches.
- Filter state is local presentation state and does not mutate the run.
- Production may persist filters per workspace or per user.
- Hidden messages still contribute to canonical run state; filtering only changes the projection.

---

## 4. Worker cards

Each card displays:

- initials/avatar;
- worker name;
- current assignment;
- semantic state;
- categorical ownership color.

Interactions:

- click or Enter/Space selects;
- selected card receives `aria-pressed=true`;
- hover does not change transcript;
- selected worker is reflected in the scope chip;
- topology node selection should mirror card selection in production.

Large teams scroll inside the roster. Do not shrink card text below the design-system floor.

---

## 5. Topology

The topology shows the Primary Agent and current worker relationships.

Interactions:

- select worker;
- fit graph;
- zoom;
- collapse nested team;
- inspect lineage;
- inspect effective capability summary;
- focus active message edge.

Graph position should remain stable as events arrive. Avoid full re-layout on every state update.

---

## 6. Managed shells

Every background process is created through the backend execution broker and represented as a managed shell/process record.

Selecting a shell changes the terminal context.

Required actions:

- focus;
- stop gracefully;
- kill process tree;
- extend lease where authorized;
- inspect agent/task/run/sandbox lineage.

Electron never kills agent processes directly. It sends a command to the backend.

---

## 7. Transcript insertion and streaming

- Streaming tokens update the active message in place.
- Completed canonical events replace provisional stream state.
- New messages use a short opacity/vertical insertion transition.
- The transcript does not auto-scroll if the operator has intentionally scrolled upward.
- A “new activity” control appears when new entries arrive off-screen.
- Event deduplication uses event ID/sequence.
- Unknown events render as safe generic event blocks.

---

## 8. Inference controls

Provider, model, mode, and reasoning apply to the next Primary Agent turn unless the operator elects to make them run defaults.

- Values come from the model catalog/policy.
- Invalid combinations are disabled with an explanation.
- Auto remains available.
- Routed concrete provider/model is inspectable after execution.

---

## 9. Composer

- Multiline input.
- Draft saved per run.
- Enter sends by default; Shift+Enter inserts newline.
- Context opens source selection.
- Agent opens worker/definition addressing.
- Command opens slash-command completion.
- Attach accepts governed file/artifact references.
- Send creates an authoritative backend command; it does not append a fake local message.

---

## 10. Configuration notebook

Tools, KB, Agents, Cron, and Conf tabs are presentation modules within one notebook.

Toggles:

- use centered knob travel;
- expose switch role and checked state;
- show pending state until backend confirmation;
- show denial/explanation when policy prevents change.

Complex agent editing opens a dedicated editor rather than expanding indefinitely inside the sidebar.

---

## 11. Keyboard model

Recommended commands:

- `Ctrl/Cmd+K` — command palette
- `Ctrl/Cmd+L` — focus composer
- `Ctrl/Cmd+Shift+A` — focus workers
- `Ctrl/Cmd+P` — workspace file search
- `Ctrl/Cmd+J` — toggle terminal
- `Alt+1…8` — select visible worker
- `Escape` — clear worker scope / close temporary surface
- `[` / `]` in graph focus — previous/next worker

All shortcuts must be configurable.
