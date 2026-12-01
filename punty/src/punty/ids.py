from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import ClassVar

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ID_RE = re.compile(r"^(?P<prefix>[a-z][a-z0-9]*)_(?P<body>[0-9A-HJKMNP-TV-Z]{26})$")
_ID_LOCK = threading.Lock()
_LAST_TIMESTAMP = -1
_LAST_RANDOMNESS = 0


def _encode(value: int, length: int) -> str:
    output = ["0"] * length
    for index in range(length - 1, -1, -1):
        value, remainder = divmod(value, 32)
        output[index] = _CROCKFORD[remainder]
    return "".join(output)


def new_id(prefix: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9]*", prefix):
        raise ValueError(f"invalid ID prefix: {prefix!r}")
    # Monotonic ULID-compatible 48-bit millisecond timestamp + 80-bit entropy.
    # Within one process, IDs generated in the same millisecond increment the entropy
    # field so lexicographic order matches creation order.
    global _LAST_TIMESTAMP, _LAST_RANDOMNESS
    with _ID_LOCK:
        timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
        if timestamp > _LAST_TIMESTAMP:
            randomness = secrets.randbits(80)
            _LAST_TIMESTAMP = timestamp
            _LAST_RANDOMNESS = randomness
        else:
            timestamp = _LAST_TIMESTAMP
            randomness = (_LAST_RANDOMNESS + 1) & ((1 << 80) - 1)
            if randomness == 0:
                while timestamp <= _LAST_TIMESTAMP:
                    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
                randomness = secrets.randbits(80)
                _LAST_TIMESTAMP = timestamp
            _LAST_RANDOMNESS = randomness
    return f"{prefix}_{_encode(timestamp, 10)}{_encode(randomness, 16)}"


def validate_id(value: str, expected_prefix: str | None = None) -> str:
    match = _ID_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid typed ID: {value!r}")
    if expected_prefix is not None and match.group("prefix") != expected_prefix:
        raise ValueError(f"expected {expected_prefix}_ ID, received {value!r}")
    return value


def is_typed_id(value: object, expected_prefix: str | None = None) -> bool:
    """Non-raising form of :func:`validate_id`.

    Used where a reference is *optional* and a wrong-typed value must be rejected
    rather than propagated — most importantly ``causation_id``, which is only ever
    the ``evt_`` id of the causing canonical event.
    """

    if not isinstance(value, str):
        return False
    try:
        validate_id(value, expected_prefix)
    except ValueError:
        return False
    return True


def event_causation_id(value: object) -> str | None:
    """Return ``value`` when it is a canonical event id, otherwise ``None``.

    Callers that hold a general "what caused this" reference (a tool call id, an
    approval id, a model request id) must not smuggle it into ``causation_id``: the
    envelope field is a link into the event journal and a non-event id there is a
    dangling reference. Such references belong in the payload instead.
    """

    return value if isinstance(value, str) and is_typed_id(value, "evt") else None


@dataclass(frozen=True, slots=True)
class TypedId:
    value: str
    prefix: ClassVar[str]

    def __post_init__(self) -> None:
        validate_id(self.value, self.prefix)

    @classmethod
    def new(cls) -> TypedId:
        return cls(new_id(cls.prefix))

    def __str__(self) -> str:
        return self.value


class WorkspaceId(TypedId):
    prefix = "ws"


class SessionId(TypedId):
    prefix = "sess"


class RunId(TypedId):
    prefix = "run"


class TurnId(TypedId):
    prefix = "turn"


class TaskId(TypedId):
    prefix = "task"


class AgentDefinitionId(TypedId):
    prefix = "agentdef"


class AgentInstanceId(TypedId):
    prefix = "agentinst"


class TeamDefinitionId(TypedId):
    prefix = "teamdef"


class TeamInstanceId(TypedId):
    prefix = "teaminst"


class GraphId(TypedId):
    prefix = "graph"


class ThreadId(TypedId):
    prefix = "thread"


class CheckpointId(TypedId):
    prefix = "chk"


class ModelRequestId(TypedId):
    prefix = "modelreq"


class ToolCallId(TypedId):
    prefix = "toolcall"


class ExecutionId(TypedId):
    prefix = "exec"


class ApprovalId(TypedId):
    prefix = "approval"


class ArtifactId(TypedId):
    prefix = "artifact"


class MemoryId(TypedId):
    prefix = "mem"


class EventId(TypedId):
    prefix = "evt"


class CommandId(TypedId):
    prefix = "cmd"


class SkillId(TypedId):
    prefix = "skill"


class SkillVersionId(TypedId):
    prefix = "skillver"


class SkillInvocationId(TypedId):
    prefix = "skillinv"


class SkillEvaluationId(TypedId):
    prefix = "skilleval"


class HookId(TypedId):
    prefix = "hook"


class HookVersionId(TypedId):
    prefix = "hookver"


class HookInvocationId(TypedId):
    prefix = "hookinv"


class RepositoryId(TypedId):
    prefix = "repo"


class WorktreeId(TypedId):
    prefix = "worktree"


class IntegrationId(TypedId):
    prefix = "integration"


class GitOperationId(TypedId):
    prefix = "gitop"
