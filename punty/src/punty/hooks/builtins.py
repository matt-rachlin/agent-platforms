from __future__ import annotations

from typing import Any

WORKSPACE_TRUST_GATE_ID = "hook_workspace_trust_gate"


def workspace_trust_gate_manifest() -> dict[str, Any]:
    """Return the pinned, mandatory trust gate installed by the control plane."""

    return {
        "hook_id": WORKSPACE_TRUST_GATE_ID,
        "name": "workspace-trust-gate",
        "title": "Workspace trust gate",
        "version": "1.0.0",
        "lifecycle_point": "workspace.before_trust",
        "kind": "validator",
        "scope": "system",
        "status": "enabled",
        "priority": 0,
        "before": [],
        "after": [],
        "conditions": {},
        "execution": {
            "mode": "builtin",
            "handler_ref": "harness.hooks.workspace_trust",
            "synchronous": True,
            "timeout_ms": 2_000,
        },
        "failure_policy": "fail_closed",
        "retry_policy": {"max_attempts": 1, "backoff_ms": 0},
        "required_capabilities": [],
        "secret_refs": [],
        "input_schema": {
            "type": "object",
            "required": ["decision", "root_path", "evidence_refs"],
            "properties": {
                "decision": {"const": "trust"},
                "root_path": {"type": "string"},
                "reason": {"type": ["string", "null"]},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "required": ["decision"],
            "properties": {
                "decision": {"enum": ["continue", "deny", "approval_required", "retry"]}
            },
        },
        "mutation_policy": {"allowed": False, "paths": []},
        "provenance": {
            "source": "builtin",
            "mandatory": True,
            "module": "punty.hooks.builtins",
        },
    }


__all__ = ["WORKSPACE_TRUST_GATE_ID", "workspace_trust_gate_manifest"]
