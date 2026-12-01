from typing import Literal

from pydantic import BaseModel


class ToolFunction(BaseModel):
    name: str
    description: str
    parameters: dict


class ToolSpec(BaseModel):
    type: Literal["function"] = "function"
    function: ToolFunction


class FunctionCall(BaseModel):
    name: str
    arguments: dict


class ToolCall(BaseModel):
    function: FunctionCall


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    images: list[str] | None = None  # base64-encoded image data for vision
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    stream: bool = True
    tools: list[ToolSpec] | None = None
    options: dict | None = None


class StreamChunk(BaseModel):
    content: str
    done: bool = False
    type: str = "content"  # "content", "status", "tool_call", "tool_result"
    metadata: dict | None = None  # carries token counts on done=True chunk


class ChatResponse(BaseModel):
    message: ChatMessage
    model: str
    tool_calls: list[ToolCall] | None = None
    total_duration: int | None = None
    eval_count: int | None = None
    prompt_eval_count: int | None = None
