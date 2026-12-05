import json

import httpx
import pytest
from pydantic import SecretStr

from autoscholar.core.budget import (
    Budget,
    BudgetedLLM,
    BudgetExceeded,
    BudgetLimits,
    current_budget,
)
from autoscholar.core.config import Settings
from autoscholar.llm.errors import LLMNotConfiguredError, LLMResponseError, LLMUnavailableError
from autoscholar.llm.factory import create_llm_provider
from autoscholar.llm.models import (
    AssistantToolCallMessage,
    ChatMessage,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
)
from autoscholar.llm.openai_compatible import OpenAICompatibleProvider


def configured_settings() -> Settings:
    return Settings(
        llm_base_url="https://llm.example/v1",
        llm_api_key=SecretStr("test-secret"),
        llm_model="test-model",
    )


@pytest.mark.asyncio
async def test_openai_compatible_provider_returns_text_and_usage() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://llm.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-secret"
        payload = json.loads(request.content)
        assert payload["messages"] == [{"role": "user", "content": "hello"}]
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "world"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        provider = OpenAICompatibleProvider(configured_settings(), http_client=http_client)
        result = await provider.generate([ChatMessage(role="user", content="hello")])

    assert result.text == "world"
    assert result.model == "test-model"
    assert result.usage is not None
    assert result.usage.total_tokens == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ConnectError, "llm_unavailable"),
        (httpx.ConnectTimeout, "llm_connect_timeout"),
        (httpx.ReadTimeout, "llm_timeout"),
    ],
)
async def test_provider_maps_connection_failures(
    error: type[httpx.RequestError], code: str
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"] == {
            "connect": 10.0,
            "write": 180.0,
            "read": 180.0,
            "pool": 180.0,
        }
        raise error("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        provider = OpenAICompatibleProvider(configured_settings(), http_client=http_client)
        with pytest.raises(LLMUnavailableError) as exc_info:
            await provider.generate([ChatMessage(role="user", content="hello")])

    assert exc_info.value.code == code
    assert "offline" not in exc_info.value.message


@pytest.mark.asyncio
async def test_provider_round_trips_native_tool_calls() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["tool_choice"] == "required"
        assert payload["parallel_tool_calls"] is False
        assert payload["tools"][0]["function"]["name"] == "calculator"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-tool",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "I should calculate this with the tool.",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "calculator",
                                        "arguments": '{"expression":"2+2"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
        )

    tool = ToolDefinition(
        name="calculator",
        description="Evaluate arithmetic",
        parameters={
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
            "additionalProperties": False,
        },
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        provider = OpenAICompatibleProvider(configured_settings(), http_client=http_client)
        result = await provider.generate(
            [ChatMessage(role="user", content="calculate 2+2")],
            tools=[tool],
            tool_choice="required",
        )

    assert result.text == ""
    assert result.tool_calls == (
        ToolCall(id="call-1", name="calculator", arguments={"expression": "2+2"}),
    )
    assert result.reasoning_content == "I should calculate this with the tool."


@pytest.mark.asyncio
async def test_provider_serializes_tool_results() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["messages"][1]["tool_calls"][0]["id"] == "call-1"
        assert payload["messages"][1]["reasoning_content"] == "I used the calculator."
        assert payload["messages"][2] == {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "4",
        }
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-after-tool",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "The answer is 4."},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    messages: list[ChatMessage | AssistantToolCallMessage | ToolResultMessage] = [
        ChatMessage(role="user", content="calculate 2+2"),
        AssistantToolCallMessage(
            tool_calls=(ToolCall(id="call-1", name="calculator", arguments={"expression": "2+2"}),),
            reasoning_content="I used the calculator.",
        ),
        ToolResultMessage(tool_call_id="call-1", content="4"),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        provider = OpenAICompatibleProvider(configured_settings(), http_client=http_client)
        result = await provider.generate(messages)

    assert result.text == "The answer is 4."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        "{invalid",
        "[]",
        "{} trailing",
        "{}{}",
        '{"status":"PASS","status":"REPLAN"}',
        '{"nested":{"x":1,"x":2}}',
        '{"x":NaN}',
        '{"x":Infinity}',
        '{"x":1e999}',
    ],
)
@pytest.mark.parametrize("has_usage", [True, False])
async def test_invalid_response_is_metered_or_stops_without_usage(
    arguments: str, has_usage: bool
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "bad-tool",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "bad",
                                    "type": "function",
                                    "function": {"name": "submit_review", "arguments": arguments},
                                }
                            ],
                        },
                    }
                ],
                "usage": (
                    {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
                    if has_usage
                    else None
                ),
            },
        )

    budget = Budget(BudgetLimits())
    token = current_budget.set(budget)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = BudgetedLLM(
                OpenAICompatibleProvider(configured_settings(), http_client=client)
            )
            with pytest.raises(LLMResponseError if has_usage else BudgetExceeded):
                await provider.generate([ChatMessage(role="user", content="review")])
        assert budget.used["model_calls"] == 1
        assert budget.used["total_tokens"] == (3 if has_usage else budget.limits.total_tokens)
    finally:
        current_budget.reset(token)


@pytest.mark.asyncio
async def test_unconfigured_provider_fails_safely() -> None:
    provider = create_llm_provider(Settings(llm_api_key=None, llm_model=None))

    assert provider.configured is False
    with pytest.raises(LLMNotConfiguredError):
        await provider.generate([ChatMessage(role="user", content="hello")])
