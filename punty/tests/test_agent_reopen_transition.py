"""A finished agent instance must still accept a further operator turn.

The compare-and-set lifecycle work made agent terminal states absorbing, on the
reasoning that a failed instance is never restarted — the factory creates a new
one with lineage. That is true of *retry*, and false of the product's actual
message flow.

``LangGraphRuntime._reopen_terminal_agent`` (graph_runtime.py:481) exists solely
to move a finished instance back to ``running`` when the operator addresses
another turn to it, and ``_process_message`` calls it on every turn. With the
terminal states absorbing, that ordinary second message raised ``Conflict`` out
of the store instead of being answered.

Nothing in the 1128-test suite covered it, which is why the whole tranche went
green with a real user flow broken. This test is that coverage. It drives the
store write the reopen path performs, for each state the reopen path revives, and
asserts the transition is permitted — and it asserts ``expired`` stays absorbing,
so the fix cannot be over-applied into "agents have no terminal states at all".
"""

from __future__ import annotations

import pytest

from punty.control.lifecycle_states import TERMINAL_AGENT_STATES, require_agent_transition
from punty.domain import AgentState
from punty.errors import Conflict

#: The three states ``_reopen_terminal_agent`` lists as revivable. Kept as a
#: literal rather than derived, so that widening the runtime's set without
#: revisiting the transition table fails here rather than silently agreeing.
REOPENABLE = (AgentState.COMPLETED, AgentState.FAILED, AgentState.CANCELLED)


@pytest.mark.parametrize("finished", REOPENABLE)
def test_a_finished_instance_can_be_reopened_for_a_further_turn(finished: AgentState) -> None:
    require_agent_transition(finished, AgentState.RUNNING)


@pytest.mark.parametrize("finished", REOPENABLE)
def test_reopening_is_the_only_way_out_of_a_finished_instance(finished: AgentState) -> None:
    """Reopening returns to ``running``; it never rewrites one outcome as another.

    This is what keeps the guard worth having after the fix: a completed instance
    still cannot be recorded as failed, which is the corruption the table exists
    to prevent.
    """

    for other in TERMINAL_AGENT_STATES - {finished}:
        with pytest.raises(Conflict):
            require_agent_transition(finished, other)


def test_an_expired_instance_stays_absorbing() -> None:
    """``expired`` is not in the runtime's revival set — its lease is gone."""

    for target in (AgentState.RUNNING, AgentState.WAITING, AgentState.COMPLETED):
        with pytest.raises(Conflict):
            require_agent_transition(AgentState.EXPIRED, target)


def test_exactly_the_reopenable_states_lead_back_to_running() -> None:
    """No terminal state acquires a route back to ``running`` unnoticed.

    Asserted over the table itself rather than over the source text of
    ``_reopen_terminal_agent``: a test that greps another function's body passes
    for reasons unrelated to whether anything works, which is the failure this
    whole effort keeps rediscovering.

    The end-to-end binding — a second operator message answered by a finished
    instance, driven through ``_process_message`` — is owed and not yet written;
    ``graph_runtime.py`` is owned by the next tranche of work. Until then this
    pins the table, and the deliberate absence of that coverage is recorded here
    rather than implied by a green suite.
    """

    from punty.control.lifecycle_states import AGENT_TRANSITIONS

    lead_back = {
        state for state in TERMINAL_AGENT_STATES if AgentState.RUNNING in AGENT_TRANSITIONS[state]
    }
    assert lead_back == set(REOPENABLE)
