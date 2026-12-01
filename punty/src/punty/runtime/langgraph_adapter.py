from __future__ import annotations

import inspect
import operator
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, TypedDict, cast


class RootGraphState(TypedDict, total=False):
    """Typed root-graph state.

    Only harness-owned identifiers and JSON-serializable values are allowed here.
    Service objects, provider handles and grant objects never enter graph state:
    they reach a node through the harness runtime context instead, so that a
    checkpoint stays a pure data record that can be restored in a fresh process.
    """

    run_id: str
    turn_id: str
    correlation_id: str
    goal: str
    plan: list[dict[str, Any]]
    task: dict[str, Any]
    results: Annotated[list[dict[str, Any]], operator.add]
    approval_required: bool
    approval: dict[str, Any]
    status: str


AgentRunner = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]
NodeObserver = Callable[[str, str, dict[str, Any]], Awaitable[None]]
StateHook = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

EXECUTE_TOOL_NODE = "execute_agent"
EXECUTE_SUBGRAPH_NODE = "execute_subgraph"


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class LangGraphRuntimeAdapter:
    """Production graph adapter loaded only with the ``agents`` extra.

    The harness owns definitions, policy, agent instances, messages, model/tool clients,
    workspaces and canonical events. This class only translates a compiled team into a
    LangGraph execution graph. Its node callbacks must call harness services rather than
    reaching directly into providers or the host.
    """

    def __init__(self) -> None:
        try:
            import langgraph  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "Install the 'agents' optional dependency to enable LangGraph runtime"
            ) from exc

    @staticmethod
    def available() -> bool:
        try:
            import langgraph  # noqa: F401

            return True
        except ImportError:
            return False

    # -- attachment mode: tool-wrapped subagent -----------------------------------
    def _tool_subagent_node(
        self,
        agent_runner: AgentRunner,
        node_observer: NodeObserver | None,
    ) -> Callable[[RootGraphState], Awaitable[RootGraphState]]:
        async def execute_agent(state: RootGraphState) -> RootGraphState:
            task = state["task"]
            if node_observer is not None:
                await node_observer(EXECUTE_TOOL_NODE, "started", {"task": task})
            try:
                result = await _maybe_await(agent_runner(task))
            except Exception as exc:
                if node_observer is not None:
                    await node_observer(
                        EXECUTE_TOOL_NODE, "failed", {"task": task, "error": repr(exc)}
                    )
                raise
            if node_observer is not None:
                await node_observer(EXECUTE_TOOL_NODE, "completed", {"task": task})
            return {
                "results": [
                    {
                        "task_id": task.get("id"),
                        "agent_instance_id": task.get("agent_instance_id"),
                        "attachment_mode": "tool_subagent",
                        "result": result,
                    }
                ]
            }

        return execute_agent

    # -- attachment mode: dynamic subgraph ----------------------------------------
    def build_child_subgraph(
        self,
        agent_runner: AgentRunner,
        *,
        node_observer: NodeObserver | None = None,
    ) -> Any:
        """Compile the per-child subgraph used by the ``dynamic_subgraph`` mode.

        The subgraph is attached as a node of the root graph, so LangGraph gives it a
        nested checkpoint namespace and its interrupts surface through the parent thread.
        """
        from langgraph.graph import END, START, StateGraph

        child = StateGraph(RootGraphState)

        async def child_prepare(state: RootGraphState) -> RootGraphState:
            task = state["task"]
            if node_observer is not None:
                await node_observer("child_prepare", "started", {"task": task})
            prepared = dict(task)
            prepared["prepared"] = True
            if node_observer is not None:
                await node_observer("child_prepare", "completed", {"task": task})
            return {"task": prepared}

        async def child_act(state: RootGraphState) -> RootGraphState:
            task = state["task"]
            if node_observer is not None:
                await node_observer("child_act", "started", {"task": task})
            try:
                result = await _maybe_await(agent_runner(task))
            except Exception as exc:
                if node_observer is not None:
                    await node_observer("child_act", "failed", {"task": task, "error": repr(exc)})
                raise
            if node_observer is not None:
                await node_observer("child_act", "completed", {"task": task})
            return {
                "results": [
                    {
                        "task_id": task.get("id"),
                        "agent_instance_id": task.get("agent_instance_id"),
                        "attachment_mode": "dynamic_subgraph",
                        "result": result,
                    }
                ]
            }

        child.add_node("child_prepare", cast(Any, child_prepare))
        child.add_node("child_act", cast(Any, child_act))
        child.add_edge(START, "child_prepare")
        child.add_edge("child_prepare", "child_act")
        child.add_edge("child_act", END)
        return child.compile()

    def build_root_graph(
        self,
        compiled_team: dict[str, Any],
        agent_runner: AgentRunner,
        *,
        checkpointer: Any = None,
        store: Any = None,
        node_observer: NodeObserver | None = None,
        review_hook: StateHook | None = None,
        finish_hook: StateHook | None = None,
    ) -> Any:
        """Compile a dynamic fan-out/join graph.

        ``compiled_team`` is expected to be the already authorized output of Agent
        Factory/Team Compiler. The graph never validates or expands capabilities itself.
        Each task identifies an existing ``agent_instance_id`` and an input contract.

        ``review_hook`` and ``finish_hook`` are harness callbacks. ``review_hook`` runs
        before the approval interrupt and must be idempotent: LangGraph re-executes the
        whole node when the thread resumes, so any side effect it performs is committed
        once and re-read afterwards.
        """
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Send, interrupt

        tasks: Sequence[dict[str, Any]] = list(compiled_team.get("tasks", []))
        graph = StateGraph(RootGraphState)

        async def plan_node(state: RootGraphState) -> RootGraphState:
            if node_observer is not None:
                await node_observer("plan", "started", {})
            supplied = state.get("plan") or list(tasks)
            if node_observer is not None:
                await node_observer("plan", "completed", {"task_count": len(supplied)})
            return {"plan": list(supplied), "status": "planned", "results": []}

        # No return annotation: LangGraph resolves a branch function's type hints at
        # ``add_conditional_edges`` time, and ``Send`` is only imported inside this method
        # so that the module stays importable without the 'agents' extra.
        def dispatch(state: RootGraphState):  # type: ignore[no-untyped-def]
            plan = state.get("plan", [])
            if not plan:
                return "review"
            sends: list[Any] = []
            for task in plan:
                target = (
                    EXECUTE_SUBGRAPH_NODE
                    if task.get("attachment_mode") == "dynamic_subgraph"
                    else EXECUTE_TOOL_NODE
                )
                sends.append(
                    Send(
                        target,
                        {
                            "run_id": state.get("run_id", ""),
                            "correlation_id": state.get("correlation_id", ""),
                            "goal": state.get("goal", ""),
                            "task": task,
                        },
                    )
                )
            return sends

        async def review(state: RootGraphState) -> RootGraphState:
            if node_observer is not None:
                await node_observer(
                    "review", "started", {"result_count": len(state.get("results", []))}
                )
            requires = bool(compiled_team.get("approval_required"))
            if not requires:
                if node_observer is not None:
                    await node_observer("review", "completed", {"approval": False})
                return {"status": "reviewed"}
            request: dict[str, Any] = {
                "kind": "team_result_review",
                "summary": compiled_team.get("approval_summary", "Review dynamic team results"),
                "results": state.get("results", []),
            }
            if review_hook is not None:
                request = await review_hook(dict(state))
            decision = interrupt(request)
            approved = (
                bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
            )
            if node_observer is not None:
                await node_observer("review", "completed", {"approval": True, "approved": approved})
            return {
                "approval": decision if isinstance(decision, dict) else {"approved": approved},
                "status": "approved" if approved else "denied",
            }

        async def finish(state: RootGraphState) -> RootGraphState:
            if node_observer is not None:
                await node_observer("finish", "started", {"status": state.get("status")})
            if state.get("status") == "denied":
                if finish_hook is not None:
                    await finish_hook(dict(state) | {"terminal_status": "interrupted"})
                if node_observer is not None:
                    await node_observer("finish", "completed", {"status": "interrupted"})
                return {"status": "interrupted"}
            if finish_hook is not None:
                await finish_hook(dict(state) | {"terminal_status": "completed"})
            if node_observer is not None:
                await node_observer("finish", "completed", {"status": "completed"})
            return {"status": "completed"}

        # LangGraph accepts async node callables; its overloads do not model them, so
        # the node objects are handed over as Any.
        graph.add_node("plan", cast(Any, plan_node))
        graph.add_node(
            EXECUTE_TOOL_NODE, cast(Any, self._tool_subagent_node(agent_runner, node_observer))
        )
        graph.add_node(
            EXECUTE_SUBGRAPH_NODE,
            self.build_child_subgraph(agent_runner, node_observer=node_observer),
        )
        graph.add_node("review", cast(Any, review))
        graph.add_node("finish", cast(Any, finish))
        graph.add_edge(START, "plan")
        graph.add_conditional_edges(
            "plan", dispatch, [EXECUTE_TOOL_NODE, EXECUTE_SUBGRAPH_NODE, "review"]
        )
        graph.add_edge(EXECUTE_TOOL_NODE, "review")
        graph.add_edge(EXECUTE_SUBGRAPH_NODE, "review")
        graph.add_edge("review", "finish")
        graph.add_edge("finish", END)
        return graph.compile(checkpointer=checkpointer, store=store)
