"""
Pydantic schemas for chat request/response following OpenAI-compatible format.
Supports Requirements 1.1 (unified endpoint), 1.3 (standardized format), 1.5 (OpenAI schema).
"""

import json
from decimal import Decimal
from typing import Optional, List, Dict, Any, Literal, Union

from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator

from app.providers.content import images_of, parse_data_url


# --- Request Schemas ---


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class ImageURL(BaseModel):
    url: str
    detail: Optional[Literal["auto", "low", "high"]] = None

    @field_validator("url")
    @classmethod
    def inline_only(cls, value):
        parse_data_url(value)
        return value


class ImagePart(BaseModel):
    type: Literal["image_url"]
    image_url: ImageURL


class FunctionCall(BaseModel):
    name: str
    # Not validated here: a model cut off by max_tokens returns partial JSON
    arguments: str = "{}"


class ToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class FunctionDefinition(BaseModel):
    name: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")
    description: Optional[str] = None
    parameters: Optional[Dict[str, Any]] = None


class Tool(BaseModel):
    type: Literal["function"] = "function"
    function: FunctionDefinition


class Message(BaseModel):
    """A single message in the conversation."""
    role: str = Field(..., description="Role: system, user, assistant, or tool")
    content: Union[str, List[Union[TextPart, ImagePart]], None] = Field(
        None, description="Text, or a list of text and image parts"
    )
    name: Optional[str] = Field(None, description="Optional name for the participant")
    tool_calls: Optional[List[ToolCall]] = None
    tool_call_id: Optional[str] = None

    @model_validator(mode="after")
    def check_shape(self):
        if self.content is None and not (self.role == "assistant" and self.tool_calls):
            raise ValueError("content is required")
        if self.role == "tool" and not (self.tool_call_id and isinstance(self.content, str)):
            raise ValueError("a tool message needs a tool_call_id and text content")
        if images_of(self.content) and self.role != "user":
            raise ValueError("only user messages can contain images")
        return self


class ChatRequest(BaseModel):
    """
    OpenAI-compatible chat completion request.
    Supports Requirement 1.5: follow OpenAI request schema.
    """
    model: str = Field(..., description="Model identifier (e.g. gpt-6.2-sol, claude-sonnet-5-6)")
    messages: List[Message] = Field(..., description="Conversation messages")
    temperature: Optional[float] = Field(0.7, ge=0.0, le=2.0, description="Sampling temperature")
    max_tokens: Optional[int] = Field(
        None, ge=1, le=1_000_000,
        validation_alias=AliasChoices("max_tokens", "max_completion_tokens"),
    )
    top_p: Optional[float] = Field(None, ge=0.0, le=1.0, description="Nucleus sampling")
    stream: Optional[bool] = Field(False, description="Enable streaming response")
    stop: Optional[List[str]] = Field(None, description="Stop sequences")
    presence_penalty: Optional[float] = Field(0.0, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(0.0, ge=-2.0, le=2.0)
    routing_tags: Optional[Dict[str, Any]] = Field(None, description="Custom routing tags")
    ensemble_strategy: Optional[str] = Field(None, description="Strategy for model ensembling: 'fastest', 'longest'")
    ensemble_models: Optional[List[str]] = Field(None, max_length=5)
    tools: Optional[List[Tool]] = Field(None, max_length=128)
    tool_choice: Union[Literal["none", "auto", "required"], Dict[str, Any], None] = None

    @model_validator(mode="after")
    def complete_arguments(self):
        for message in self.messages:
            for call in message.tool_calls or []:
                try:
                    if call.function.arguments and not isinstance(json.loads(call.function.arguments), dict):
                        raise ValueError
                except ValueError:
                    raise ValueError("tool call arguments must be a JSON object") from None
        return self

    @field_validator("tool_choice")
    @classmethod
    def named_choice(cls, value):
        if isinstance(value, dict):
            function = value.get("function")
            if value.get("type") != "function" or not isinstance(function, dict) or not function.get("name"):
                raise ValueError('tool_choice must be {"type": "function", "function": {"name": ...}}')
        return value


# --- Response Schemas ---


class Choice(BaseModel):
    """A single completion choice."""
    index: int = 0
    message: Message
    finish_reason: Optional[str] = Field("stop", description="Reason generation stopped")


class Usage(BaseModel):
    """Token usage statistics."""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class GatewayMetadata(BaseModel):
    """
    Gateway-specific metadata attached to every response.
    Supports Requirements 4.5 (routing metadata), 5.5 (cache status), 9.5 (cost).
    """
    provider: str = Field(..., description="Provider that handled the request")
    cache_status: str = Field("MISS", description="HIT, MISS, or BYPASS")
    latency_ms: int = Field(0, description="Total gateway latency in milliseconds")
    cost_usd: Decimal = Field(Decimal("0.0"), description="Estimated cost in USD")
    request_id: str = Field(..., description="Unique request correlation ID")
    routing_decision: Optional[Dict[str, Any]] = Field(None, description="Routing details")


class ChatResponse(BaseModel):
    """
    OpenAI-compatible chat completion response.
    Supports Requirement 1.3: standardized response format.
    """
    id: str = Field(..., description="Response ID")
    object: str = Field("chat.completion", description="Object type")
    created: int = Field(..., description="Unix timestamp")
    model: str = Field(..., description="Model used")
    choices: List[Choice] = Field(..., description="Completion choices")
    usage: Usage = Field(default_factory=Usage, description="Token usage")
    gateway_metadata: Optional[GatewayMetadata] = Field(None, description="Gateway metadata")


# --- Streaming Schemas ---


class DeltaMessage(BaseModel):
    """Partial message for streaming responses."""
    role: Optional[str] = None
    content: Optional[str] = None


class StreamChoice(BaseModel):
    """A streaming chunk choice."""
    index: int = 0
    delta: DeltaMessage = Field(default_factory=DeltaMessage)
    finish_reason: Optional[str] = None


class ChatStreamResponse(BaseModel):
    """Streaming chunk response (SSE format)."""
    id: str
    object: str = "chat.completion.chunk"
    created: int
    model: str
    choices: List[StreamChoice]
