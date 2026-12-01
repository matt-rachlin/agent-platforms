from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from punty.domain import RunView
from punty.runtime.spawning import AttachmentMode, ChildAgentRequest


@dataclass(frozen=True, slots=True)
class ToolCallSpec:
    """One capability-broker call a task performs. Never a host command."""

    tool_name: str
    arguments: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"tool_name": self.tool_name, "arguments": dict(self.arguments)}


@dataclass(frozen=True, slots=True)
class TaskSpec:
    title: str
    description: str
    child: ChildAgentRequest
    tool_calls: tuple[ToolCallSpec, ...] = ()
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TeamPlan:
    """A compiled team template (specification 03 section 9).

    The planner is a harness component, not model-generated code. A run-specific plan is
    data that the Agent Factory validates before anything is instantiated.
    """

    topology: str
    tasks: tuple[TaskSpec, ...]
    approval_kind: str
    approval_title: str
    approval_summary: str
    approval_details: dict[str, Any]
    final_message: str
    approval_required: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


TeamPlanner = Callable[[RunView, str], TeamPlan]

_DELEGABLE = (
    "workspace.list",
    "workspace.read",
    "workspace.write",
    "workspace.shared_list",
    "workspace.shared_read",
    "task.list",
    "task.manage",
)


def _child(
    name: str,
    purpose: str,
    template: str,
    tools: tuple[str, ...],
    *,
    side_effect: str = "workspace_write",
    attachment_mode: AttachmentMode = "tool_subagent",
    model_profile: str = "logical/reasoning-medium",
) -> ChildAgentRequest:
    return ChildAgentRequest(
        name=name,
        purpose=purpose,
        base_template=template,
        title=name.replace("-", " ").title(),
        requested_tools=frozenset(tools),
        requested_side_effect=side_effect,
        requested_network=False,
        requested_may_spawn=False,
        requested_max_children=0,
        model_profile=model_profile,
        attachment_mode=attachment_mode,
        reason_existing_insufficient="Run-specific scope narrower than any premade definition.",
    )


def default_team_plan(run: RunView, goal: str) -> TeamPlan:
    """The default dynamic team for a run.

    It mirrors the deterministic demo team so that the two runtimes produce comparable
    transcripts, but every agent here is created through the Agent Factory with grants
    attenuated from the root agent's effective capability.
    """
    return TeamPlan(
        topology="root_with_specialists",
        tasks=(
            TaskSpec(
                title="Define contracts",
                description="Specify job, result, and adapter contracts.",
                child=_child(
                    "contract-designer",
                    "Produce precise interfaces and typed contracts for the requested system.",
                    "interface-architect",
                    _DELEGABLE,
                ),
                tool_calls=(
                    ToolCallSpec(
                        "workspace.write",
                        {
                            "path": "execution_contracts.txt",
                            "content": "job envelope\nresult envelope\nworker lease\n",
                        },
                    ),
                ),
                evidence=("execution_contracts.txt",),
            ),
            TaskSpec(
                title="Implement worker path",
                description="Implement queue, lease, and execution lifecycle.",
                child=_child(
                    "worker-implementer",
                    "Implement the worker lifecycle in the assigned worktree and record evidence.",
                    "worker-engineer",
                    _DELEGABLE,
                    attachment_mode="dynamic_subgraph",
                    model_profile="logical/coding-large",
                ),
                tool_calls=(
                    ToolCallSpec(
                        "workspace.write",
                        {
                            "path": "worker_lifecycle.txt",
                            "content": "queued -> leased -> running -> completed\n",
                        },
                    ),
                ),
                evidence=("worker_lifecycle.txt",),
            ),
            TaskSpec(
                title="Review trust boundaries",
                description="Review mounts, network, secrets, and capability attenuation.",
                child=_child(
                    "boundary-reviewer",
                    "Review mounts, network scope, secrets, and capability attenuation adversarially.",
                    "security-reviewer",
                    (
                        "workspace.list",
                        "workspace.read",
                        "workspace.shared_list",
                        "workspace.shared_read",
                        "task.list",
                    ),
                    side_effect="read_only",
                ),
            ),
        ),
        approval_kind="runtime_review",
        approval_title="Continue the run after operator review",
        approval_summary=(
            "Authorize one exact runtime continuation after reviewing the recorded results."
        ),
        approval_details={
            "action": "runtime.continue",
            "requested_scope": "once",
        },
        final_message=(
            "The dynamic team completed its assigned tasks. Contracts, worker lifecycle, and "
            "boundary review are recorded with correlated evidence."
        ),
        metadata={"goal": goal, "run_id": run.id},
    )
