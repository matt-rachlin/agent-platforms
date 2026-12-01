# Managed Shell and Background Process Tracking

## Goal

Every process started by an agent must be represented in the Running Shells panel, including servers, test watchers, build daemons, browser drivers, background commands, and interactive shells.

Electron is only the viewer and command client. Enforcement belongs to the Agent Harness backend and sandbox runtime.

## Required execution path

```text
agent request
→ process.spawn / shell.start tool
→ Tool and Capability Broker
→ Execution Manager
→ sandbox process supervisor
→ tracked process tree
→ canonical events
→ Running Shells projection
```

Agents must not receive direct access to Python `subprocess`, `os.system`, Node `child_process`, a host shell, or Electron process APIs.

## Required process record

- process ID and optional shell/PTY ID
- execution job, run, task, agent, workspace, and sandbox IDs
- argv and working directory
- environment-profile reference without secret values
- PID inside sandbox and parent PID
- container/PID namespace/cgroup identity
- lifecycle state
- start time, lease, and TTL
- CPU, memory, I/O, and optional GPU metrics
- stdout/stderr stream references
- exit code or signal
- artifact/log references
- correlation and causation IDs

## Process lifecycle

```text
requested
→ authorized
→ provisioning
→ starting
→ running / waiting
→ stopping
→ exited / failed / killed / timed_out / orphaned
→ collected
→ released
```

## Background-process enforcement

- Detached execution must be explicit.
- `&`, `nohup`, double-forking, and spawned descendants remain visible.
- The sandbox supervisor acts as init/subreaper and owns the complete process tree.
- Track the PID namespace/cgroup, not only the first PID.
- Orphaned descendants are terminated by default.
- Long-running processes require renewable leases and a TTL.
- Cancelling a run or agent signals its process group, waits a grace period, then kills survivors.
- A sandbox is not released until its tracked process tree is empty or explicitly preserved.
- Output and metrics produce canonical process/execution events.

## UI projection

Each Running Shells row displays:

- agent/task color
- agent
- shell/process ID
- command
- PID
- sandbox
- lifecycle state
- elapsed time
- CPU and memory
- output/unread state

Selecting a row focuses the stream in the center terminal.

Operator actions—focus, stop, kill, lease extension, details—are backend commands. Electron never directly kills agent processes.

## Electron boundary

Electron may launch only fixed application-owned commands used to start or monitor the Agent Harness service. No renderer IPC method may accept an arbitrary command string.
