# Author: Ching Kao
# Student ID: 85768427
"""On-demand roles share run identity without sharing invocation state."""

import asyncio
import json
from contextlib import asynccontextmanager
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

import pytest

from ai_coder.agents import runtime as runtime_module
from ai_coder.agents.architect import Architect
from ai_coder.agents.runtime import (
    AgentBudgetExceeded, AgentExecutionError, AgentInterrupted, AgentResponse, AgentRuntime, MAX_AGENT_TOOL_CALLS, TaskRecord,
)
from ai_coder.config import Provider
from ai_coder.models import AgentRole, RunContext
from ai_coder.llm.errors import LLMError
from ai_coder.llm.gateway import LLMGateway
from ai_coder.storage.records import JsonlRecords
from ai_coder.storage.repository import FileStorage


class ScriptedGateway:
    def __init__(self):
        self.calls = []

    async def complete(self, history, **options):
        self.calls.append((history, options))
        return {
            "message": {"content": json.dumps({"reason": "Built-ins suffice", "packages": {}})},
            "usage": {"inputTokens": 2, "outputTokens": 3, "totalTokens": 5},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        }


def create_runtime(storage, settings, gateway, provider):
    workspace = storage.create_workspace(provider.value)
    run = storage.create_run(workspace.id, "Build an adder", [], provider=provider)
    context = RunContext(workspace.id, run.id)
    runtime = AgentRuntime(
        gateway=gateway, provider=provider, settings=settings, context=context,
        storage=storage,
    )
    return runtime, context


def test_concurrent_runs_keep_provider_context_usage_and_budgets_separate(settings, monkeypatch):
    storage = FileStorage(settings.workspaces_root)
    class Adapter:
        model = "fixture"
        timeout_seconds = 10

        def call_metadata(self):
            return {}

        async def complete(self, history, **options):
            return await ScriptedGateway().complete(history, **options)

    gateway = LLMGateway(
        {Provider.GEMINI: Adapter(), Provider.GROQ: Adapter()},
        JsonlRecords(settings.llm_record_path), run_storage=storage,
    )
    first, first_context = create_runtime(storage, settings, gateway, Provider.GEMINI)
    second, second_context = create_runtime(storage, settings, gateway, Provider.GROQ)

    budgets = []
    invoke = runtime_module.invoke

    async def observe(model, *args, **kwargs):
        budgets.append(model.budget)
        assert model.budget.model_calls == 0
        return await invoke(model, *args, **kwargs)

    monkeypatch.setattr(runtime_module, "invoke", observe)

    async def run():
        await asyncio.gather(
            Architect(first).design_environment({"request": "First"}, task_record=TaskRecord()),
            Architect(second).design_environment({"request": "Second"}, task_record=TaskRecord()),
        )
        await Architect(first).design_environment({"request": "First again"}, task_record=TaskRecord())

    asyncio.run(run())
    assert len({id(budget) for budget in budgets}) == 3
    assert all(budget.model_calls == 1 for budget in budgets)
    records = [json.loads(line) for line in settings.llm_record_path.read_text().splitlines()]
    assert {(record["provider"], record["runId"]) for record in records} == {
        (Provider.GEMINI, first_context.run_id), (Provider.GROQ, second_context.run_id),
    }
    assert storage.get_usage(first_context).total_tokens == 10
    assert storage.get_usage(second_context).total_tokens == 5
    assert len(storage.list_tasks(first_context)) == 2
    assert len(storage.list_tasks(second_context)) == 1


def test_runtime_rejects_writer_that_returns_without_writing(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)
    with pytest.raises(AgentExecutionError, match="without writing"):
        asyncio.run(runtime.execute(
            AgentRole.CODER, "Write a file", {}, stage="Coder",
            writable=True, use_file_tools=False, task_record=TaskRecord(),
        ))
    assert storage.list_tasks(context)[0].result.outcome == "failure"


def test_runtime_does_not_infer_recording_metadata_from_model_payload(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)
    asyncio.run(Architect(runtime).design_environment({
        "taskFeature": {"not": "recording metadata"},
        "assessment": {"decision": "implementation_defect"},
        "spec": "Model input only",
    }, task_record=TaskRecord()))
    task = storage.list_tasks(context)[0]
    assert task.feature is None
    assert not task.repair
    assert task.plan is None


def test_scoped_role_records_lifecycle_without_explicit_metadata(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)
    asyncio.run(Architect(runtime).design_environment({"request": "Use built-ins"}))
    task = storage.list_tasks(context)[0]
    assert task.role == AgentRole.ARCHITECT
    assert task.result.outcome == "success"
    assert task.feature is None and not task.repair
    assert any(event.type == "role_started" for event in storage.list_events(context))


@pytest.mark.parametrize("provider", [Provider.GEMINI, Provider.GROQ])
def test_partial_writes_are_reported_as_interruption_without_recovery_policy(settings, monkeypatch, provider):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), provider)
    error = LLMError(502, "FIXTURE_ERROR", "Provider interrupted")

    @asynccontextmanager
    async def written_tools(*_args, written_paths, **_kwargs):
        written_paths.append("partial.cjs")
        yield []

    async def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(runtime_module, "file_tools", written_tools)
    monkeypatch.setattr(runtime_module, "invoke", fail)
    with pytest.raises(AgentInterrupted) as caught:
        asyncio.run(runtime.execute(AgentRole.CODER, "Write", {}, stage="Coder", writable=True, task_record=TaskRecord()))
    assert caught.value.error is error
    assert caught.value.written_paths == ["partial.cjs"]
    task = storage.list_tasks(context)[0]
    assert task.result.outcome == "failure"
    assert task.result.artifact_paths == ["partial.cjs"]


@pytest.mark.parametrize("error,event_type", [
    (ValueError("sensitive fixture text"), "agent_failed"),
    (asyncio.CancelledError("sensitive fixture text"), "agent_cancelled"),
])
def test_task_failure_records_safe_reason_and_propagates(settings, monkeypatch, error, event_type):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)

    async def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(runtime_module, "invoke", fail)
    with pytest.raises(type(error)) as caught:
        asyncio.run(runtime.execute(AgentRole.CODER, "Write", {}, stage="Coder"))

    assert caught.value is error
    task, = storage.list_tasks(context)
    assert task.result.outcome == "failure"
    assert "sensitive fixture text" not in task.result.summary
    event = storage.list_events(context)[-1]
    assert event.type == event_type
    assert event.message == task.result.summary


def test_response_metadata_aggregates_calls_and_preserves_unknown_usage():
    response = AgentResponse(output="Queued", messages=[
        AIMessage(content="Checking", response_metadata={
            "usage": {"inputTokens": None, "outputTokens": 2, "totalTokens": None},
            "model": "first", "resolvedModel": "first", "timing": {},
        }),
        AIMessage(content="Starting", response_metadata={
            "usage": {"inputTokens": 4, "outputTokens": 3, "totalTokens": 7},
            "model": "last", "resolvedModel": "last", "timing": {"providerMs": 10},
        }),
        ToolMessage(content="Queued", tool_call_id="start"),
    ])
    assert response.metadata == {
        "usage": {"inputTokens": None, "outputTokens": 5, "totalTokens": None},
        "model": "last", "resolvedModel": "last", "timing": {"providerMs": 10},
    }


def test_injected_chat_tools_use_the_shared_invocation_budget(settings, monkeypatch):
    calls = []

    @tool
    async def query_run() -> str:
        """Query a development run."""
        calls.append(True)
        return "queued"

    async def repeat(model, prompt, messages, tools, timeout):
        for _ in range(MAX_AGENT_TOOL_CALLS + 1):
            await tools[0].ainvoke({})

    monkeypatch.setattr(runtime_module, "invoke", repeat)
    runtime = AgentRuntime(gateway=object(), provider=Provider.GEMINI, settings=settings)
    with pytest.raises(AgentBudgetExceeded, match="tool calls"):
        asyncio.run(runtime.execute("coordinator", "Query", messages=[("user", "Status")], tools=[query_run]))
    assert len(calls) == MAX_AGENT_TOOL_CALLS
