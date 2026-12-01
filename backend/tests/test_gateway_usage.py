# Author: Ching Kao
# Student ID: 85768427
"""The gateway owns usage accounting, including callers without agent recorders."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coder.agents.runtime import AgentRuntime
from ai_coder.config import Provider
from ai_coder.llm.errors import LLMError
from ai_coder.llm.gateway import LLMGateway
from ai_coder.models import AgentRole, RunContext
from ai_coder.storage.records import JsonlRecords
from ai_coder.storage.repository import FileStorage


@pytest.fixture
def usage_gateway(settings):
    storage = FileStorage(settings.workspaces_root)
    workspace = storage.create_workspace("Gateway usage")
    run = storage.create_run(workspace.id, "Build", [])
    context = RunContext(workspace.id, run.id)
    adapter = SimpleNamespace(
        model="fixture", timeout_seconds=10, call_metadata=lambda: {},
        complete=AsyncMock(return_value={
            "message": {"content": "Done"},
            "usage": {"inputTokens": 2, "outputTokens": 3, "totalTokens": 11},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        }),
    )
    gateway = LLMGateway(
        {Provider.GEMINI: adapter}, JsonlRecords(settings.llm_record_path), run_storage=storage,
    )
    return storage, gateway, adapter, context


def test_direct_calls_and_chat_keep_run_totals_separate(usage_gateway):
    storage, gateway, adapter, first = usage_gateway
    run = storage.create_run(first.workspace_id, "Another task", [])
    second = RunContext(first.workspace_id, run.id)

    async def call():
        for context in (first, first, second):
            await gateway.complete([], system_instruction="Task", context=context, role=AgentRole.CODER)
        await gateway.complete([], system_instruction="Chat")

    asyncio.run(call())
    assert adapter.complete.await_count == 4
    assert storage.get_usage(first).api_calls == 2
    assert storage.get_usage(first).total_tokens == 22  # Preserve provider total, including thinking.
    assert storage.get_usage(second).api_calls == 1
    assert storage.get_usage(second).total_tokens == 11


def test_langchain_call_without_recorder_is_counted_exactly_once(settings, usage_gateway):
    storage, gateway, adapter, context = usage_gateway
    runtime = AgentRuntime(gateway=gateway, provider=Provider.GEMINI, settings=settings, context=context)
    result = asyncio.run(runtime.execute(AgentRole.CODER, "Inspect", {}))
    assert result.output == "Done"
    assert adapter.complete.await_count == 1
    usage = storage.get_usage(context)
    assert (usage.api_calls, usage.input_tokens, usage.output_tokens, usage.total_tokens) == (1, 2, 3, 11)


@pytest.mark.parametrize("outcome", ["failure", "timeout", "cancelled"])
def test_unsuccessful_calls_do_not_add_unreported_usage(usage_gateway, outcome):
    storage, gateway, adapter, context = usage_gateway

    async def exercise():
        entered = asyncio.Event()

        async def wait(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        if outcome == "failure":
            adapter.complete.side_effect = LLMError(429, "FIXTURE_RATE_LIMIT", "Try later")
        else:
            adapter.complete.side_effect = wait
        if outcome == "timeout":
            adapter.timeout_seconds = 0.01
        task = asyncio.create_task(gateway.complete(
            [], system_instruction="Task", context=context, role=AgentRole.CODER,
        ))
        if outcome == "cancelled":
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(LLMError):
                await task

    asyncio.run(exercise())
    usage = storage.get_usage(context)
    assert usage.api_calls == 0 and usage.total_tokens == 0


def test_unconfigured_run_accounting_is_rejected_before_provider_call(settings, usage_gateway):
    _storage, _gateway, adapter, context = usage_gateway
    gateway = LLMGateway({Provider.GEMINI: adapter}, JsonlRecords(settings.llm_record_path))
    with pytest.raises(ValueError, match="gateway run storage"):
        asyncio.run(gateway.complete([], system_instruction="Task", context=context, role=AgentRole.CODER))
    adapter.complete.assert_not_awaited()


def test_transient_provider_errors_retry_then_succeed(usage_gateway, monkeypatch):
    """A rate limit followed by a timeout still completes the same call."""
    import ai_coder.llm.gateway as gateway_module

    monkeypatch.setattr(gateway_module, "GATEWAY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    _storage, gateway, adapter, context = usage_gateway
    adapter.complete.side_effect = [
        LLMError(429, "FIXTURE_RATE_LIMIT", "Try later"),
        LLMError(504, "FIXTURE_TIMEOUT", "Too slow"),
        {
            "message": {"content": "Done"},
            "usage": {"inputTokens": 2, "outputTokens": 3, "totalTokens": 11},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        },
    ]
    result = asyncio.run(gateway.complete(
        [], system_instruction="Task", context=context, role=AgentRole.CODER,
    ))
    assert result["message"]["content"] == "Done"
    assert adapter.complete.await_count == 3
    usage = _storage.get_usage(context)
    assert (usage.api_calls, usage.total_tokens) == (1, 11)


def test_non_transient_provider_errors_do_not_retry(usage_gateway):
    """An invalid reply fails on the first attempt; retrying would fail the same way."""
    _storage, gateway, adapter, context = usage_gateway
    adapter.complete.side_effect = LLMError(502, "FIXTURE_INVALID_REPLY", "Bad reply")
    with pytest.raises(LLMError) as excinfo:
        asyncio.run(gateway.complete(
            [], system_instruction="Task", context=context, role=AgentRole.CODER,
        ))
    assert excinfo.value.code == "FIXTURE_INVALID_REPLY"
    assert adapter.complete.await_count == 1
    assert _storage.get_usage(context).api_calls == 0


def test_transient_provider_errors_fail_after_three_attempts(usage_gateway, monkeypatch):
    """Exhausted retries surface the last provider error without adding usage."""
    import ai_coder.llm.gateway as gateway_module

    monkeypatch.setattr(gateway_module, "GATEWAY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    _storage, gateway, adapter, context = usage_gateway
    adapter.complete.side_effect = LLMError(429, "FIXTURE_RATE_LIMIT", "Try later")
    with pytest.raises(LLMError) as excinfo:
        asyncio.run(gateway.complete(
            [], system_instruction="Task", context=context, role=AgentRole.CODER,
        ))
    assert excinfo.value.code == "FIXTURE_RATE_LIMIT"
    assert adapter.complete.await_count == 3
    assert _storage.get_usage(context).api_calls == 0


def test_transient_error_classification():
    assert LLMError(429, "GROQ_RATE_LIMIT", "slow").is_transient
    assert LLMError(504, "GROQ_TIMEOUT", "slow").is_transient
    assert LLMError(502, "GROQ_UNAVAILABLE", "down").is_transient
    assert LLMError(502, "LLM_UNAVAILABLE", "down").is_transient
    assert not LLMError(502, "GROQ_INVALID_REPLY", "bad").is_transient
    assert not LLMError(400, "GROQ_BAD_REQUEST", "bad").is_transient
    # Local prerequisite failures are not transient: retrying a missing
    # Codex CLI binary cannot succeed.
    assert not LLMError(503, "CODEX_CLI_UNAVAILABLE", "no cli").is_transient
    assert not LLMError(502, "CODEX_UNAVAILABLE", "cli failed").is_transient
