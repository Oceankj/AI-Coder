# Author: Ching Kao
# Student ID: 85768427
"""On-demand roles share run identity without sharing invocation state."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

import pytest

from scripted_gemini import planned_feature, planner_wire
from ai_coder.agents import runtime as runtime_module
from ai_coder.agents.planner import Planner
from ai_coder.agents.runtime import (
    AgentBudgetExceeded, AgentResponse, AgentRuntime, MAX_AGENT_TOOL_CALLS, TaskRecord,
)
from ai_coder.config import Provider
from ai_coder.models import AgentRole, RunContext
from ai_coder.llm.gateway import LLMGateway
from ai_coder.storage.records import JsonlRecords
from ai_coder.storage.repository import FileStorage


class ScriptedGateway:
    def __init__(self):
        self.calls = []

    async def complete(self, history, **options):
        self.calls.append((history, options))
        return {
            "message": {"content": json.dumps(planner_wire({"spec": "Add integers", "features": [planned_feature()]}))},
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
            Planner(first).specify({"request": "First"}, limit=1, task_record=TaskRecord()),
            Planner(second).specify({"request": "Second"}, limit=1, task_record=TaskRecord()),
        )
        await Planner(first).specify({"request": "First again"}, limit=1, task_record=TaskRecord())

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


def test_runtime_does_not_infer_recording_metadata_from_model_payload(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)
    asyncio.run(Planner(runtime).specify({
        "taskFeature": {"not": "recording metadata"},
        "assessment": {"decision": "implementation_defect"},
        "spec": "Model input only",
    }, limit=1, task_record=TaskRecord()))
    task = storage.list_tasks(context)[0]
    assert task.feature is None
    assert not task.repair
    assert task.plan is None


def test_scoped_role_records_lifecycle_without_explicit_metadata(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)
    asyncio.run(Planner(runtime).specify({"request": "Use built-ins"}, limit=1))
    task = storage.list_tasks(context)[0]
    assert task.role == AgentRole.PLANNER
    assert task.result.outcome == "success"
    assert task.feature is None and not task.repair
    assert any(event.type == "role_started" for event in storage.list_events(context))


@pytest.mark.parametrize("api_key", ["", "test-youtube-key"])
def test_planner_offers_youtube_search_only_when_configured(settings, monkeypatch, api_key):
    execute = AsyncMock(return_value=AgentResponse(output=None, messages=[]))
    planner = Planner(SimpleNamespace(execute=execute, settings=replace(settings, youtube_api_key=api_key)))
    request = {"request": {"description": "Create a music playlist mixer", "requirements": []}}
    upstream = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "get", upstream)

    asyncio.run(planner.specify(request, limit=1))
    tools = execute.await_args.kwargs["tools"]
    upstream.assert_not_called()
    if not api_key:
        assert tools is None
        return

    [search] = tools
    assert search.name == "searchMusicVideos"
    url = "https://www.googleapis.com/youtube/v3/search"
    upstream.return_value = httpx.Response(200, request=httpx.Request("GET", url), json={
        "items": [{"id": {"videoId": "test-video1"}, "snippet": {"title": "Jazz &amp; Soul"}}],
    })
    result = asyncio.run(search.ainvoke({"query": "jazz", "limit": 1}))

    assert upstream.await_args.args == (url,)
    assert upstream.await_args.kwargs["headers"] == {"X-Goog-Api-Key": api_key}
    params = upstream.await_args.kwargs["params"]
    assert (params["type"], params["q"], params["maxResults"]) == ("video", "jazz", 1)
    assert "key" not in params
    assert result == {"videos": [{
        "videoId": "test-video1", "title": "Jazz & Soul", "url": "https://www.youtube.com/watch?v=test-video1",
    }]}

    upstream.return_value = httpx.Response(403, request=httpx.Request("GET", url), text=api_key)
    assert asyncio.run(search.ainvoke({"query": "jazz"})) == {
        "videos": [], "error": "YouTube search unavailable (HTTP 403).",
    }


def test_file_apply_failure_keeps_written_paths(settings):
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, ScriptedGateway(), Provider.GEMINI)

    def apply(_output, paths):
        paths.append("partial.cjs")
        raise OSError("Sensitive filesystem error")

    with pytest.raises(OSError):
        asyncio.run(runtime.execute(AgentRole.CODER, "Write", {}, stage="Coder", apply_output=apply))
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


def test_agent_read_file_tool_goes_through_the_role_mcp_server(settings, monkeypatch):
    # Real MCP stdio subprocess: the agent's readFile is answered by the
    # Tester's server, which enforces the Tester's read permissions.
    storage = FileStorage(settings.workspaces_root)
    runtime, context = create_runtime(storage, settings, object(), Provider.GEMINI)
    project = storage.project_dir(context)
    project.mkdir(parents=True, exist_ok=True)
    (project / "add.test.js").write_text("test('adds', () => {});\n")
    (project / "add.js").write_text("module.exports = (a, b) => a + b;\n")

    opened = []
    enter = runtime_module.AgentMCPClient.__aenter__

    async def record_enter(client):
        opened.append(client.role)
        return await enter(client)

    monkeypatch.setattr(runtime_module.AgentMCPClient, "__aenter__", record_enter)
    results = {}

    async def read_through_tool(model, prompt, messages, tools, timeout):
        read_file = next(tool for tool in tools if tool.name == "readFile")
        results["test"] = await read_file.ainvoke({"path": "add.test.js"})
        results["source"] = await read_file.ainvoke({"path": "add.js"})
        return {"messages": [AIMessage(content="done")]}

    monkeypatch.setattr(runtime_module, "invoke", read_through_tool)
    response = asyncio.run(runtime.execute(
        AgentRole.TESTER, "Read", {"task": "read"}, use_file_tools=True,
    ))

    assert response.output == "done"
    assert opened == [AgentRole.TESTER]
    assert results["test"] == "test('adds', () => {});\n"
    assert results["source"].startswith("Tool error:")
    assert "add.js" in results["source"]


def test_runtime_without_file_tools_starts_no_mcp_server(settings, monkeypatch):
    storage = FileStorage(settings.workspaces_root)
    runtime, _ = create_runtime(storage, settings, object(), Provider.GEMINI)

    async def refuse(client):
        raise AssertionError("No MCP server should start without file tools.")

    async def answer(model, prompt, messages, tools, timeout):
        assert [tool.name for tool in tools] == []
        return {"messages": [AIMessage(content="done")]}

    monkeypatch.setattr(runtime_module.AgentMCPClient, "__aenter__", refuse)
    monkeypatch.setattr(runtime_module, "invoke", answer)
    assert asyncio.run(runtime.execute(AgentRole.CODER, "Answer", {"task": "x"})).output == "done"
