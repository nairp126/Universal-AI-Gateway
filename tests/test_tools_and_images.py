"""Tool calls and images, translated for each provider."""

import json

import botocore.session
import pytest
from botocore.validate import validate_parameters
from pydantic import ValidationError

from app.providers import openai_responses
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.bedrock_provider import BedrockProvider
from app.providers.google_provider import GoogleProvider
from app.providers.openai_provider import OpenAIProvider
from app.schemas.chat import ChatRequest
from tests.test_provider_streaming import _aws_frame, _provider

PIXEL = "data:image/png;base64,iVBORw0KGgo="
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}


def _request(model="claude-sonnet-5-6", **extra):
    """A finished round of two parallel tool calls, after a question with an image."""
    return ChatRequest(
        model=model,
        max_tokens=100,
        tools=[{"type": "function", "function": {"name": "weather", "parameters": SCHEMA}}],
        messages=[
            {"role": "system", "content": "Be brief"},
            {"role": "user", "content": [
                {"type": "text", "text": "Weather here and in Pune?"},
                {"type": "image_url", "image_url": {"url": PIXEL}},
            ]},
            {"role": "assistant", "tool_calls": [
                {"id": "call_1__sig__c2ln", "function": {"name": "weather", "arguments": '{"city": "Delhi"}'}},
                {"id": "call_2", "function": {"name": "weather", "arguments": '{"city": "Pune"}'}},
            ]},
            {"role": "tool", "tool_call_id": "call_1__sig__c2ln", "content": "31C"},
            {"role": "tool", "tool_call_id": "call_2", "content": "27C"},
        ],
        **extra,
    )


def test_anthropic_request():
    payload = AnthropicProvider().transform_request(_request(tool_choice="auto"))

    user, assistant, results = payload["messages"]
    assert user["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
    assert [b["id"] for b in assistant["content"]] == ["call_1", "call_2"]
    assert assistant["content"][0]["input"] == {"city": "Delhi"}
    # both results in one user turn
    assert [b["tool_use_id"] for b in results["content"]] == ["call_1", "call_2"]
    assert payload["tools"][0]["input_schema"] == SCHEMA
    assert payload["tool_choice"] == {"type": "auto"}


def test_bedrock_request_matches_the_aws_api_model():
    provider = BedrockProvider()
    request = _request("bedrock/claude-sonnet-5-6", tool_choice={"type": "function", "function": {"name": "weather"}})
    payload = provider.transform_request(request)

    service = botocore.session.get_session().get_service_model("bedrock-runtime")
    shape = service.operation_model("Converse").input_shape
    validate_parameters({"modelId": "m", **payload}, shape)  # raises on an unknown or missing field
    assert len(payload["messages"]) == 3
    assert payload["toolConfig"]["toolChoice"] == {"tool": {"name": "weather"}}


def test_gemini_request():
    payload = GoogleProvider().transform_request(_request("gemini-3.8-flash", tool_choice="required"))

    user, model, results = payload["contents"]
    assert user["parts"][1]["inlineData"]["mimeType"] == "image/png"
    assert model["role"] == "model"
    assert model["parts"][0]["thoughtSignature"] == "c2ln"
    assert "thoughtSignature" not in model["parts"][1]
    assert [p["functionResponse"]["name"] for p in results["parts"]] == ["weather", "weather"]
    assert payload["toolConfig"]["functionCallingConfig"] == {"mode": "ANY"}


def test_openai_uses_the_responses_api_for_tools():
    assert OpenAIProvider._needs_responses(_request("gpt-6.2-sol"))
    assert not OpenAIProvider._needs_responses(_request("gpt-6-luna"))

    payload = openai_responses.transform_request(_request("gpt-6.2-sol"))
    kinds = [item.get("type", item.get("role")) for item in payload["input"]]
    assert kinds == ["system", "user", "function_call", "function_call",
                     "function_call_output", "function_call_output"]
    assert payload["store"] is False
    assert payload["input"][2]["call_id"] == "call_1"


def test_openai_luna_takes_tools_without_reasoning():
    payload = OpenAIProvider().transform_request(_request("gpt-6-luna"))

    assert payload["reasoning_effort"] == "none"
    assert payload["messages"][2]["tool_calls"][0]["id"] == "call_1"
    assert "content" not in payload["messages"][2]


def _sse(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


STREAMS = [
    (AnthropicProvider, "claude-sonnet-5-6", _sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
        {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "call_9", "name": "weather"}},
        {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"city": '}},
        {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '"Pune"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}},
    )),
    (GoogleProvider, "gemini-3.8-flash", _sse(
        {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "weather", "args": {"city": "Pune"}}, "thoughtSignature": "c2ln"}
        ]}, "finishReason": "STOP"}]},
    )),
    (BedrockProvider, "bedrock/claude-sonnet-5-6", b"".join([
        _aws_frame("messageStart", {"role": "assistant"}),
        _aws_frame("contentBlockStart", {"start": {"toolUse": {"toolUseId": "call_9", "name": "weather"}}}),
        _aws_frame("contentBlockDelta", {"delta": {"toolUse": {"input": '{"city": "Pune"}'}}}),
        _aws_frame("messageStop", {"stopReason": "tool_use"}),
    ])),
    (OpenAIProvider, "gpt-6.2-sol", _sse(
        {"type": "response.created"},
        {"type": "response.output_item.added", "output_index": 1,
         "item": {"type": "function_call", "call_id": "call_9", "name": "weather"}},
        {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"city": "Pune"}'},
        {"type": "response.completed", "response": {"status": "completed",
                                                    "usage": {"input_tokens": 1, "output_tokens": 2}}},
    )),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("cls,model,body", STREAMS, ids=[c[0].__name__ for c in STREAMS])
async def test_streamed_tool_calls_are_in_openai_format(cls, model, body):
    provider, _ = _provider(cls, body)
    request = _request(model, stream=True)

    events = [json.loads(chunk[6:]) async for chunk in provider.stream_completion(request)]
    choices = [e["choices"][0] for e in events if e["choices"]]
    calls = [c for choice in choices for c in choice["delta"].get("tool_calls", [])]

    assert calls[0]["function"]["name"] == "weather"
    assert calls[0]["id"].startswith("call_")
    assert json.loads("".join(c["function"]["arguments"] for c in calls)) == {"city": "Pune"}
    assert choices[-1]["finish_reason"] == "tool_calls"


RESPONSES = [
    (AnthropicProvider(), {"content": [{"type": "tool_use", "id": "c", "name": "weather", "input": {"city": "Pune"}}],
                           "stop_reason": "tool_use"}),
    (BedrockProvider(), {"output": {"message": {"content": [
        {"toolUse": {"toolUseId": "c", "name": "weather", "input": {"city": "Pune"}}}]}}, "stopReason": "tool_use"}),
    (GoogleProvider(), {"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "weather", "args": {"city": "Pune"}}}]}, "finishReason": "STOP"}]}),
    (OpenAIProvider(), {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Pune"}'}}]},
        "finish_reason": "tool_calls"}]}),
]


@pytest.mark.parametrize("provider,body", RESPONSES, ids=[type(r[0]).__name__ for r in RESPONSES])
def test_tool_calls_in_a_response(provider, body):
    choice = provider.transform_response(body, "m").choices[0]

    assert choice.finish_reason == "tool_calls"
    assert choice.message.content is None
    assert json.loads(choice.message.tool_calls[0].function.arguments) == {"city": "Pune"}


def test_openai_responses_reply():
    reply = openai_responses.transform_response({
        "status": "completed",
        "output": [{"type": "reasoning"},
                   {"type": "function_call", "call_id": "c", "name": "weather", "arguments": "{}"}],
        "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
    }, "gpt-6.2-sol")

    assert reply.choices[0].finish_reason == "tool_calls"
    assert reply.usage.completion_tokens == 4


@pytest.mark.parametrize("message", [
    {"role": "user"},
    {"role": "tool", "content": "31C"},
    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]},
    {"role": "assistant", "tool_calls": [{"id": "c", "function": {"name": "f", "arguments": "not json"}}]},
])
def test_malformed_messages_are_rejected(message):
    with pytest.raises(ValidationError):
        ChatRequest(model="gpt-6-luna", messages=[message])
