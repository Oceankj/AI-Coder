# Author: Ching Kao
# Student ID: 85768427
"""Exercise the real gateway, agent graph and MCP through Groq's HTTP contract."""
import json
import io
from dataclasses import replace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from scripted_gemini import task_instructions, planned_feature, planner_wire

from ai_coder.main import create_app
from ai_coder.agents.runtime import MAX_AGENT_MODEL_CALLS
from ai_coder.config import Provider
from ai_coder.models import RunContext


def reply(content=None, *, tool=None, arguments=None):
    message = {"role": "assistant", "content": content}
    if tool:
        message["tool_calls"] = [{
            "type": "function", "id": f"call-{tool}",
            "function": {"name": tool, "arguments": json.dumps(arguments)},
        }]
    return httpx.Response(200, json={
        "model": "resolved-groq-model", "choices": [{"message": message}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
    })


def structured_reply(content, *, with_tools=False):
    arguments = json.loads(content)
    if "features" in arguments:
        arguments = planner_wire(arguments)
    return reply(json.dumps({"reply": {"content": arguments}} if with_tools else arguments))


@pytest.mark.parametrize("stage,node", [("Tester author.", "tests"), ("Coder.", "code")])
def test_rate_limit_resumes_exact_step_after_restart(settings, monkeypatch, stage, node):
    monkeypatch.setattr("ai_coder.llm.gateway.GATEWAY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    calls = []
    failures = 0

    async def provider(_client, _url, **kwargs):
        nonlocal failures
        messages = kwargs["json"]["messages"]
        prompt = task_instructions(messages[1]["content"])
        calls.append(prompt.split(".")[0])
        # Fail every gateway attempt (3) so the turn really interrupts; a
        # single transient 429 is retried transparently and never blocks.
        if prompt.startswith(stage) and failures < 3:
            failures += 1
            return httpx.Response(429, json={"error": {"message": "fixture quota"}})
        if prompt.startswith("Planner."):
            return structured_reply(json.dumps({"spec": "Export add from add.cjs.", "features": [
                planned_feature()]}))
        if prompt.startswith("Coordinator report."):
            return reply("Completed addition.")
        if messages[-1]["role"] == "tool":
            return reply("File written.")
        if prompt.startswith("Tester author."):
            return structured_reply(json.dumps({"content":
                "const test = require('node:test'); const assert = require('node:assert/strict');\n"
                "test('adds', () => assert.equal(require('./add.cjs').add(1,2), 3));"}))
        if prompt.startswith("Coder."):
            return structured_reply(json.dumps({"content": "exports.add = (a,b) => a+b;"}))
        raise AssertionError(prompt[:100])

    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    config = replace(settings, groq_api_key="fixture")
    app = create_app(config)
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Resume exact step"}).json()["id"]
        run = client.portal.call(lambda: app.state.runs.start(ws, "Build addition", [], provider=Provider.GROQ))
        ctx = RunContext(ws, run.id)
        client.portal.call(app.state.scheduler.wait_idle)
        blocked = app.state.storage.get_run(ws, run.id)
        assert blocked.status == "blocked"
        assert blocked.continuation["resume_node"] == node
        if node == "code":
            assert blocked.continuation["assessment"]["decision"] == "expected_failure"
        before = list(calls)

    # Restart with another model while keeping the same run, provider and files.
    app = create_app(replace(config, groq_model="openai/gpt-oss-20b"))
    with TestClient(app) as client:
        client.portal.call(app.state.runs.resume, ctx, "Retry with the available model.")
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        assert result.provider == Provider.GROQ
        assert calls[len(before)] == stage.rstrip(".")
        assert calls.count("Planner") == 1
        if node != "tests":
            assert calls.count("Tester author") == 1
        assert len(app.state.storage.list_runs(ws)) == 1


@pytest.mark.parametrize(("post_write_error", "expected_code"), [
    (httpx.Response(429, json={"error": {"message": "quota"}}), "GROQ_RATE_LIMIT"),
    (httpx.ReadTimeout("fixture timeout"), "GROQ_TIMEOUT"),
])
def test_workspace_chat_runs_red_green_via_groq(settings, monkeypatch, browser_test_install, post_write_error, expected_code):
    monkeypatch.setattr("ai_coder.llm.gateway.GATEWAY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    source = "const test = require('node:test');\nconst assert = require('node:assert/strict');\ntest('adds', () => assert.equal(require('./add.cjs').add(1,2), 3));"
    transport = AsyncMock(side_effect=[
        reply(tool="startRun", arguments={"description": "Build an adder", "requirements": []}),
        structured_reply(json.dumps({"spec": "Export add.", "features": [planned_feature(implementation=["add.cjs", "index.html"])]})),
        structured_reply(json.dumps({"content": source})),
        structured_reply(json.dumps({"content": "exports.add = (a,b) => a+b;"})),
        # Fail every gateway attempt (3); a single transient error is
        # retried transparently and never blocks the run.
        post_write_error, post_write_error, post_write_error,
        structured_reply(json.dumps({"content": "<title>Addition</title>"})),
        reply("The addition test passed."),
    ])
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, gemini_api_key="other-fixture"))
    with TestClient(app) as client:
        config = client.get("/api/chat/config?provider=groq").json()
        assert config == {"provider": "groq", "configured": False, "model": settings.groq_model}
        assert client.get("/api/chat/config?provider=gemini").json()["configured"]
        credentials = {"provider": "groq", "apiKey": "groq-fixture"}
        assert client.post("/api/chat/config", json=credentials).json()["configured"]
        ws = client.post("/api/workspaces", json={"name": "Groq integration"}).json()["id"]
        response = client.post("/api/chat", json={
            "provider": "groq", "workspaceId": ws, "messages": [{"role": "user", "content": "Build an adder"}],
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["usage"] == {"apiCalls": 1, "inputTokens": 8, "outputTokens": 4, "totalTokens": 12}
        base = f"/api/workspaces/{ws}/runs/{body['runId']}"
        client.portal.call(app.state.scheduler.wait_idle)
        detail = client.get(base).json()
        assert app.state.storage.get_run(ws, body["runId"]).provider == "groq"
        assert client.get("/api/chat/config").json()["provider"] == "gemini"
        assert detail["status"] == "blocked", detail
        context = RunContext(ws, body["runId"])
        assert app.state.storage.get_run(ws, body["runId"]).continuation["file_index"] == 1
        assert "import { init } from './app.js'" in (app.state.storage.project_dir(context) / "index.html").read_text()
        client.portal.call(app.state.runs.resume, context, "Retry the remaining file.")
        client.portal.call(app.state.scheduler.wait_idle)
        detail = client.get(base).json()
        assert detail["status"] == "completed", detail
        assert detail["checks"]["tests"] == "passed"
        events = client.get(base + "/events").json()["events"]
        assert len([event for event in events if event["type"] == "tool_result"
                    and event["message"] == "coder → writeFile: completed"]) == 2
        assert any(event["type"] == "agent_failed" and expected_code in event["message"]
                   for event in events)
        with ZipFile(io.BytesIO(client.get(base + "/download").content)) as archive:
            assert {"add.test.js", "add.cjs", "index.html"} <= set(archive.namelist())
        assert detail["coordinatorReport"] == "The addition test passed."

    for call in transport.await_args_list:
        assert call.args == ("https://api.groq.com/openai/v1/chat/completions",)
        assert call.kwargs["headers"]["Authorization"] == "Bearer groq-fixture"
        payload = call.kwargs["json"]
        assert payload["model"] == settings.groq_model
        assert payload["reasoning_effort"] == "low"
        assert payload["max_completion_tokens"] == 4096
        assert payload["messages"][0]["role"] == "system"
        instructions = task_instructions(payload["messages"][1]["content"])
        if instructions.startswith(("Planner.", "Tester author.", "Coder.")):
            format = payload["response_format"]
            assert format["type"] == "json_schema"
            assert format["json_schema"]["strict"] is True
            expected = {"spec", "features", "browserApp"} if instructions.startswith("Planner.") else {"content"}
            assert format["json_schema"]["schema"]["properties"].keys() == expected
            assert "tools" not in payload
        for definition in payload.get("tools", []):
            assert definition["type"] == "function" and "parameters" in definition["function"]
    records = [json.loads(row) for row in settings.llm_record_path.read_text().splitlines()]
    completed = [record for record in records if record["event"] == "completed"]
    # Three failed gateway attempts, not one: each produces a FAILED record.
    assert len(completed) == transport.await_count - 3
    assert any(record["event"] == "failed" and record.get("errorCode") == expected_code for record in records)
    assert all(record["provider"] == "groq" and record["resolvedModel"] == "resolved-groq-model" for record in completed)
    assert {r.get("role") for r in completed} == {None, "coordinator", "planner", "tester", "coder"}


def test_groq_quota_error_is_recorded_without_raw_provider_body(settings, monkeypatch):
    transport = AsyncMock(return_value=httpx.Response(429, text="sensitive provider details"))
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    with TestClient(app) as client:
        response = client.post("/api/chat", json={"provider": "groq", "messages": [{"role": "user", "content": "hello"}]})
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "GROQ_RATE_LIMIT"
    records = settings.llm_record_path.read_text()
    assert "sensitive provider details" not in records + response.text
    failure = json.loads(records.splitlines()[-1])
    assert (failure["event"], failure["provider"], failure["providerStatus"]) == ("failed", "groq", 429)


def test_groq_rate_limit_dimension_and_numbers_are_safe_metadata(settings, monkeypatch):
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=httpx.Response(429, json={"error": {
        "message": "Private account xyz: tokens per minute (TPM): Limit 1000, Used 0, Requested 1428."
    }})))
    with TestClient(create_app(replace(settings, groq_api_key="fixture"))) as client:
        assert client.post("/api/chat", json={"provider": "groq", "messages": [{"role": "user", "content": "hello"}]}).status_code == 429
    record = json.loads(settings.llm_record_path.read_text().splitlines()[-1])
    assert record["providerErrorType"] == "tokens_per_minute"
    assert (record["rateLimitLimit"], record["rateLimitUsed"], record["rateLimitRequested"]) == (1000, 0, 1428)
    assert "Private account" not in settings.llm_record_path.read_text()


def test_groq_model_setting_drives_chat_and_rejects_unknown_models(settings, monkeypatch):
    transport = AsyncMock(return_value=reply("20b ready"))
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    with TestClient(app) as client:
        assert client.post("/api/chat/model", json={"model": "unknown/model"}).status_code == 400
        assert client.get("/api/chat/config?provider=groq").json()["model"] == "openai/gpt-oss-120b"
        changed = client.post("/api/chat/model", json={"model": "openai/gpt-oss-20b"})
        assert changed.status_code == 200
        assert changed.json() == {"provider": "groq", "configured": True, "model": "openai/gpt-oss-20b"}
        chat = client.post("/api/chat", json={"provider": "groq", "messages": [{"role": "user", "content": "Hello"}]})
        assert chat.status_code == 200
        assert chat.json()["model"] == "openai/gpt-oss-20b"
        assert transport.await_args.kwargs["json"]["model"] == "openai/gpt-oss-20b"
        assert client.get("/api/chat/config?provider=gemini").json()["model"] == settings.gemini_model


def test_tester_repeated_read_errors_stop_before_quota_is_drained(settings, monkeypatch, browser_test_install):
    from ai_coder.orchestration.tdd import MAX_FILE_CONTEXT_CHARS

    transport = AsyncMock(side_effect=[
        reply(tool="startRun", arguments={"description": "Build a todo app", "requirements": []}),
        structured_reply(json.dumps({"spec": "Create index.html and todo tests.", "features": [
            planned_feature("Todo", ["Adding an item displays it."], tests=["todo.test.js"], implementation=["index.html"]),
        ]}), with_tools=True),
        *(reply(json.dumps({"reply": {"requests": [{"name": "readFile", "arguments": {"path": "index.html"}}]}})) for _ in range(3)),
    ])
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture", groq_model="openai/gpt-oss-20b"))
    with TestClient(app) as client:
        workspace = client.post("/api/workspaces", json={"name": "Read limit"}).json()["id"]
        project = settings.workspaces_root / workspace / "project"
        (project / "todo.test.js").write_text("a" * (MAX_FILE_CONTEXT_CHARS + 1))
        started = client.post("/api/chat", json={
            "provider": "groq", "workspaceId": workspace,
            "messages": [{"role": "user", "content": "Build a todo app"}],
        })
        assert started.status_code == 200
        client.portal.call(app.state.scheduler.wait_idle)
        run = client.get(f"/api/workspaces/{workspace}/runs/{started.json()['runId']}").json()
        assert run["status"] == "blocked"
        assert "Tool calls failed 3 times" in run["error"]
        assert run["checks"]["tests"] == "not_run"
        assert transport.await_count == 5
    retry_payload = transport.await_args_list[3].kwargs["json"]
    assert "tools" not in retry_payload
    assert json.loads(retry_payload["messages"][-1]["content"])["tool_result"]["name"] == "readFile"


def test_groq_rate_limit_before_any_test_file_keeps_run_resumable(settings, monkeypatch, browser_test_install):
    monkeypatch.setattr("ai_coder.llm.gateway.GATEWAY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    transport = AsyncMock(side_effect=[
        reply(tool="startRun", arguments={"description": "Build a todo app", "requirements": []}),
        structured_reply(json.dumps({"spec": "Create a todo app.", "features": [
            planned_feature("Todo", ["Adding an item displays it."], tests=["todo.test.js"], implementation=["index.html"]),
        ]})),
        # Fail every gateway attempt (3); a single transient 429 is retried
        # transparently and never blocks the run.
        httpx.Response(429, json={"error": {"message": "quota"}}),
        httpx.Response(429, json={"error": {"message": "quota"}}),
        httpx.Response(429, json={"error": {"message": "quota"}}),
    ])
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    with TestClient(app) as client:
        workspace = client.post("/api/workspaces", json={"name": "Rate limit"}).json()["id"]
        started = client.post("/api/chat", json={
            "provider": "groq", "workspaceId": workspace,
            "messages": [{"role": "user", "content": "Build a todo app"}],
        })
        assert started.status_code == 200
        client.portal.call(app.state.scheduler.wait_idle)
        run_id = started.json()["runId"]
        detail = client.get(f"/api/workspaces/{workspace}/runs/{run_id}").json()
        assert detail["status"] == "blocked"
        assert detail["error"] == "Groq's quota or rate limit was reached."
        assert app.state.storage.get_run(workspace, run_id).continuation is not None
        assert transport.await_count == 5


def test_coordinator_repeated_successful_tool_calls_hit_step_limit(settings, monkeypatch):
    transport = AsyncMock(return_value=reply(tool="getRun", arguments={}))
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    with TestClient(app) as client:
        workspace = client.post("/api/workspaces", json={"name": "Loop guard"}).json()["id"]
        response = client.post("/api/chat", json={
            "provider": "groq", "workspaceId": workspace,
            "messages": [{"role": "user", "content": "Progress?"}],
        })
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "AGENT_STEP_LIMIT"
        assert transport.await_count == MAX_AGENT_MODEL_CALLS


def test_groq_invalid_tool_call_is_distinguished_from_bad_request(settings, monkeypatch):
    transport = AsyncMock(return_value=httpx.Response(400, json={"error": {
        "message": "private generated arguments",
        "failed_generation": {"attempted_arguments": "private prompt content"},
    }}))
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    with TestClient(app) as client:
        response = client.post("/api/chat", json={
            "provider": "groq", "messages": [{"role": "user", "content": "hello"}],
        })
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "GROQ_TOOL_CALL_INVALID"
        record = client.get("/api/llm/records").json()[0]
        assert record["providerStatus"] == 400
        assert record["providerErrorType"] == "tool_use_failed"
        assert "private" not in response.text + settings.llm_record_path.read_text()

        transport.return_value = httpx.Response(400, json={"error": {
            "message": "private invalid request",
        }})
        second = client.post("/api/chat", json={
            "provider": "groq", "messages": [{"role": "user", "content": "again"}],
        })
        assert second.json()["error"]["code"] == "GROQ_BAD_REQUEST"

        transport.return_value = httpx.Response(400, json={"error": {
            "message": "invalid JSON schema for response_format: private provider detail",
        }})
        third = client.post("/api/chat", json={
            "provider": "groq", "messages": [{"role": "user", "content": "again"}],
        })
        assert third.json()["error"]["code"] == "GROQ_INVALID_SCHEMA"
        assert "private" not in third.text + settings.llm_record_path.read_text()


def test_tool_call_format_retry_is_counted(settings, monkeypatch):
    bad = httpx.Response(400, json={"error": {
        "code": "tool_use_failed", "failed_generation": "bad fixture", "message": "transport diagnostic",
    }})
    transport = AsyncMock(side_effect=[bad, reply("Done")])
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    app = create_app(replace(settings, groq_api_key="fixture"))
    result = app.state.llm
    import asyncio
    from ai_coder.config import Provider
    response = asyncio.run(result.complete(
        [{"role": "user", "content": "Do it"}],
        system_instruction="Test", provider=Provider.GROQ,
        tools=[{"name": "listFiles", "description": "List files", "parameters": {"type": "object", "properties": {}}}],
    ))
    assert response["usage"]["apiCalls"] == 2
    assert transport.await_count == 2
    assert transport.await_args_list[0].kwargs["json"]["temperature"] == 0.2
    assert transport.await_args_list[1].kwargs["json"]["temperature"] == 0.1
    completed = json.loads(settings.llm_record_path.read_text().splitlines()[-1])
    assert completed["apiCalls"] == 2
    saved = [json.loads(line) for line in settings.llm_response_path.read_text().splitlines()]
    assert [entry["attempt"] for entry in saved] == [1, 2]
    assert all(entry["callId"] == completed["callId"] for entry in saved)
    assert [entry["response"] for entry in saved] == [
        {"status": 400, "failedGeneration": "bad [redacted]"},
        {"status": 200, "choices": [{"content": "Done"}]},
    ]


def test_native_schema_rejection_retries_once_with_final_schema(monkeypatch):
    from ai_coder.agents.tools import FileContent
    from ai_coder.llm.groq import GroqAdapter
    import asyncio

    rejected = httpx.Response(400, json={"error": {
        "code": "json_validate_failed", "failed_generation": "private model output",
    }})
    transport = AsyncMock(side_effect=[rejected, reply(json.dumps({"content": "export const ready = true;"}))])
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    adapter = GroqAdapter(api_key="fixture", model="openai/gpt-oss-120b", timeout_seconds=5)
    tools = [{"name": "readFile", "description": "Read a file", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
    }}]
    result = asyncio.run(adapter.complete(
        [{"role": "user", "content": "Write one file"}], system_instruction="Author",
        tools=tools, response_schema=FileContent.model_json_schema(),
    ))
    first, second = [call.kwargs["json"] for call in transport.await_args_list]
    assert first["response_format"]["json_schema"]["schema"]["properties"].keys() == {"reply"}
    assert second["response_format"]["json_schema"]["schema"]["properties"].keys() == {"content"}
    assert all("tools" not in payload for payload in (first, second))
    assert result["usage"]["apiCalls"] == 2
    assert FileContent.model_validate_json(result["message"]["content"]).content.startswith("export")


def test_missing_plan_spec_gets_one_strict_retry(monkeypatch):
    import asyncio
    from ai_coder.agents.planner import Plan
    from ai_coder.llm.errors import LLMError
    from ai_coder.llm.groq import GroqAdapter

    rejected = httpx.Response(400, json={"error": {
        "code": "json_validate_failed", "failed_generation": '{"browserApp":true,"features":[]}',
    }})
    transport = AsyncMock(return_value=rejected)
    monkeypatch.setattr(httpx.AsyncClient, "post", transport)
    adapter = GroqAdapter(api_key="fixture", model="openai/gpt-oss-20b", timeout_seconds=5)
    with pytest.raises(LLMError) as error:
        asyncio.run(adapter.complete([], system_instruction="Plan", response_schema=Plan.model_json_schema()))
    first, retry = [call.kwargs["json"] for call in transport.await_args_list]
    assert first["response_format"] == retry["response_format"]
    assert retry["response_format"]["json_schema"]["strict"] is True
    assert "Missing required fields: spec." in retry["messages"][-1]["content"]
    assert error.value.code == "GROQ_SCHEMA_REJECTED"
