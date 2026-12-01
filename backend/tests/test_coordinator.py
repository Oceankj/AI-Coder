# Author: Ching Kao
# Student ID: 85768427
"""Coordinator run tools use actual workspace evidence and retry the selected run."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from ai_coder.agents import runtime as runtime_module
from ai_coder.api.chat import coordinate
from ai_coder.agents.coordinator import Coordinator
from ai_coder.agents.runtime import AgentRuntime
from ai_coder.config import Provider


@pytest.mark.parametrize("provider", list(Provider))
def test_start_run_persists_original_user_messages_for_every_provider(client, monkeypatch, provider):
    """Exercise HTTP → Coordinator → RunService → storage without starting workers."""
    submitted = []
    monkeypatch.setattr(client.app.state.scheduler, "submit", submitted.append)
    workspace_id = client.post("/api/workspaces", json={"name": "Requirements"}).json()["id"]
    requirements = ["Use the selected test runner"]

    async def fake_invoke(model, prompt, messages, tools, timeout):
        assert model.provider == provider
        result = await tools[0].ainvoke({"description": "Build a playlist", "requirements": requirements})
        return {"messages": [AIMessage(content=result, response_metadata={
            "usage": {"apiCalls": 1, "inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        })]}

    monkeypatch.setattr(runtime_module, "invoke", fake_invoke)
    response = client.post("/api/chat", json={
        "workspaceId": workspace_id, "provider": provider,
        "messages": [
            {"role": "user", "content": "Build a playlist using Node tests."},
            {"role": "assistant", "content": "Should I use Jest?"},
            {"role": "user", "content": "Use node --test, not Jest.\nKeep genre filtering."},
        ],
    })
    assert response.status_code == 200, response.text
    run = client.app.state.storage.get_run(workspace_id, response.json()["runId"])
    assert run.provider == provider
    assert run.input.requirements == [
        "Use the selected test runner",
        "Original user messages (latest clarification takes precedence):\n"
        "Build a playlist using Node tests.\n\nUse node --test, not Jest.\nKeep genre filtering.",
    ]
    assert requirements == ["Use the selected test runner"]
    assert len(submitted) == 1 and submitted[0].run_id == run.id


def test_run_tools_report_manifest_and_retry_latest_blocked_run(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text('{"scripts":{"test":"jest"}}')
    run = SimpleNamespace(
        id="run-1", status="blocked", active_role=None, continuation=None, error="npm install failed (exit 1)",
        coordinator_report="Installation failed.", checks=SimpleNamespace(to_json=lambda: {"tests": "not_run"}),
    )
    submitted = []

    def resume(context, clarification):
        submitted.append((context.workspace_id, context.run_id, clarification))
        return SimpleNamespace(id=run.id, status="queued")

    storage = SimpleNamespace(
        list_runs=lambda workspace_id: [run],
        get_run=lambda workspace_id, run_id: run if run_id == run.id else None,
        project_dir=lambda context: project,
    )
    app = SimpleNamespace(
        runs=SimpleNamespace(storage=storage, resume=resume), llm=object(),
        settings=SimpleNamespace(agent_timeout_seconds=10),
    )
    body = SimpleNamespace(
        workspaceId="workspace-1", runId=None, provider=Provider.GEMINI,
        messages=[SimpleNamespace(role="user", content="Try npm install again")],
    )

    async def fake_invoke(model, prompt, messages, tools, timeout):
        assert "Call getRun before explaining a run failure" in prompt
        result = await tools[1].ainvoke({})
        assert result["packageJsonExists"] is True
        assert result["reason"] == "npm install failed (exit 1)"
        assert await tools[2].ainvoke({"clarification": messages[-1][1]}) == "Resumed development run run-1."
        return {"messages": [AIMessage(
            content="Resumed development run run-1.",
            response_metadata={
                "usage": {"apiCalls": 1, "inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "model": "fixture", "resolvedModel": "fixture", "timing": {},
            },
        )]}

    monkeypatch.setattr(runtime_module, "invoke", fake_invoke)
    response = asyncio.run(coordinate(app, body, "request-1"))
    assert response["runId"] == "run-1"
    assert response["status"] == "queued"
    assert submitted == [("workspace-1", "run-1", "Try npm install again")]


def test_chat_without_workspace_uses_runtime_without_reading_a_run(monkeypatch):
    # Neither dependency exposes storage: constructing a chat runtime must not read a run.
    app = SimpleNamespace(llm=object(), runs=object(), settings=SimpleNamespace(agent_timeout_seconds=10))
    body = SimpleNamespace(
        workspaceId=None, runId=None, provider=Provider.GEMINI,
        messages=[SimpleNamespace(role="user", content="Hello")],
    )

    async def fake_invoke(model, prompt, messages, tools, timeout):
        assert model.context is None and not hasattr(model, "recorder")
        assert model.request_id == "chat-request"
        assert not tools
        assert messages == [("user", "Hello")]
        return {"messages": [AIMessage(content="Hello back", response_metadata={
            "usage": {"inputTokens": 1, "outputTokens": 2, "totalTokens": 3},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        })]}

    monkeypatch.setattr(runtime_module, "invoke", fake_invoke)
    response = asyncio.run(coordinate(app, body, "chat-request"))
    assert response["message"]["content"] == "Hello back"
    assert "runId" not in response
    assert response["usage"]["totalTokens"] == 3


def test_chat_reads_only_listed_files_in_selected_workspace(client, monkeypatch):
    storage = client.app.state.storage
    selected = client.post("/api/workspaces", json={"name": "Selected"}).json()["id"]
    other = client.post("/api/workspaces", json={"name": "Other"}).json()["id"]
    selected_project = storage.project_dir(SimpleNamespace(workspace_id=selected))
    other_project = storage.project_dir(SimpleNamespace(workspace_id=other))
    (selected_project / "app.js").write_text("export const name = 'selected';", encoding="utf-8")
    (other_project / "secret.js").write_text("other workspace", encoding="utf-8")
    (selected_project / "binary.dat").write_bytes(b"\xff")
    (selected_project / "large.js").write_text("x" * 30_001, encoding="utf-8")
    (selected_project / "outside.js").symlink_to(other_project / "secret.js")

    async def fake_invoke(model, prompt, messages, tools, timeout):
        by_name = {item.name: item for item in tools}
        assert "use listFiles and readFile" in prompt
        files = await by_name["listFiles"].ainvoke({})
        assert {file["path"] for file in files} == {"app.js", "binary.dat", "large.js"}
        assert await by_name["readFile"].ainvoke({"path": "app.js"}) == "export const name = 'selected';"
        for path in ("../secret.js", "secret.js", "outside.js"):
            assert "not a listed project file" in await by_name["readFile"].ainvoke({"path": path})
        assert "not a UTF-8" in await by_name["readFile"].ainvoke({"path": "binary.dat"})
        assert "chat read limit" in await by_name["readFile"].ainvoke({"path": "large.js"})
        return {"messages": [AIMessage(content="The app exports name.", response_metadata={
            "usage": {"apiCalls": 1, "inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            "model": "fixture", "resolvedModel": "fixture", "timing": {},
        })]}

    monkeypatch.setattr(runtime_module, "invoke", fake_invoke)
    response = client.post("/api/chat", json={
        "workspaceId": selected, "messages": [{"role": "user", "content": "What is in app.js?"}],
    })
    assert response.status_code == 200, response.text
    assert response.json()["message"]["content"] == "The app exports name."


def test_cancelling_coordinator_stops_the_run_started_by_its_tool(monkeypatch):
    async def exercise():
        started = asyncio.Event()
        runs = SimpleNamespace(
            start=lambda *_args, **_kwargs: SimpleNamespace(id="new-run", status="queued"),
            stop=AsyncMock(),
        )
        runtime = AgentRuntime(
            gateway=object(), provider=Provider.GEMINI, settings=SimpleNamespace(agent_timeout_seconds=10),
        )
        agent = Coordinator(runtime=runtime, runs=runs, workspace_id="selected-workspace")

        async def fake_invoke(model, prompt, messages, tools, timeout):
            await tools[0].ainvoke({"description": "Build an adder", "requirements": []})
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(runtime_module, "invoke", fake_invoke)
        task = asyncio.create_task(agent.respond([("user", "Build an adder")]))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        context = runs.stop.call_args.args[0]
        assert (context.workspace_id, context.run_id) == ("selected-workspace", "new-run")
        runs.stop.assert_awaited_once()

    asyncio.run(exercise())
