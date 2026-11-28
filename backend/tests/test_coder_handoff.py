# Author: Ching Kao
# Student ID: 85768427
"""Coder receives actual tests without duplicating task-record metadata."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from google.genai.models import AsyncModels

from scripted_gemini import ScriptedGemini
from ai_coder.main import create_app
from ai_coder.models import AgentRole, RunContext
from ai_coder.orchestration.tdd import MAX_CODER_TEST_CHARS, TDDRun, WorkflowBlock
from ai_coder.storage.repository import FileStorage


@pytest.fixture
def coder_run(settings):
    storage = FileStorage(settings.workspaces_root)
    workspace = storage.create_workspace("Coder handoff")
    run = storage.create_run(workspace.id, "Build an adder", [])
    return TDDRun(storage, None, settings, RunContext(workspace.id, run.id))


def test_coder_input_contains_current_disk_tests_and_latest_evidence(coder_run):
    project = coder_run.storage.project_dir(coder_run.ctx)
    test_path = project / "add.test.js"
    test_path.write_text("// Original test", encoding="utf-8")
    # A revised test must replace the old content, including on continuation.
    test_path.write_text("// Revised test", encoding="utf-8")
    state = {
        "spec": "Export add from add.cjs.", "index": 0,
        "features": [{"title": "Addition", "criteria": ["add(1,2) returns 3"]}],
        "test_runner": "node:test",
        "execution": {"id": 2, "command": "node --test", "outcome": "failed", "log": "Expected 3, got 0"},
        "assessment": {"decision": "implementation_defect", "reason": "Expected 3, got 0"},
        "environment": {"packages": {}},
        "clarification": "Integers only", "review_feedback": "Preserve other features",
    }
    payload = coder_run.coder_input(state)
    assert payload == {
        "spec": state["spec"], "feature": state["features"][0], "testRunner": "node:test",
        "tests": [{"path": "add.test.js", "content": "// Revised test"}],
        "execution": {"command": "node --test", "outcome": "failed", "log": "Expected 3, got 0"},
        "clarification": "Integers only", "reviewFeedback": "Preserve other features",
    }


def test_test_content_budget_keeps_whole_files_and_marks_omissions(coder_run):
    project = coder_run.storage.project_dir(coder_run.ctx)
    (project / "a.test.js").write_text("a" * (MAX_CODER_TEST_CHARS - 1), encoding="utf-8")
    (project / "b.test.js").write_text("bb", encoding="utf-8")
    (project / "c.test.js").write_text("c", encoding="utf-8")
    tests = coder_run.coder_tests()
    assert len(tests[0]["content"]) == MAX_CODER_TEST_CHARS - 1
    assert tests[1]["path"] == "b.test.js"
    assert "readFile" in tests[1]["omitted"]
    assert "content" not in tests[1]
    assert tests[2]["content"] == "c"


def test_test_read_failure_blocks_instead_of_hiding_missing_evidence(coder_run, monkeypatch):
    monkeypatch.setattr(coder_run.storage, "list_project_files", lambda _: [SimpleNamespace(path="gone.test.js")])
    with pytest.raises(WorkflowBlock, match="Cannot read test file gone.test.js"):
        coder_run.coder_tests()


def test_coder_receives_tests_through_gateway_and_keeps_repair_records(settings, monkeypatch):
    provider = ScriptedGemini()
    inputs = []

    def generate(**kwargs):
        if kwargs["config"].system_instruction.startswith("Coder."):
            first_message = kwargs["contents"][0].parts[0]
            if first_message.text:
                payload = json.loads(first_message.text)
                assert payload["tests"][0]["path"] == "add.test.js"
                assert "assert.equal" in payload["tests"][0]["content"]
                assert not {"taskFeature", "assessment", "environment", "existingTestFiles"} & payload.keys()
                inputs.append(payload)
        return provider(**kwargs)

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=generate))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        workspace = app.state.storage.create_workspace("Gateway handoff")
        # Real scheduler, MCP writes and Node checks; only provider replies are scripted.
        run = client.portal.call(app.state.runs.start, workspace.id, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        context = RunContext(workspace.id, run.id)
        result = app.state.storage.get_run(workspace.id, run.id)
        assert result.status == "completed", result.error
        tasks = [task for task in app.state.storage.list_tasks(context) if task.role == AgentRole.CODER]
        assert [task.repair for task in tasks] == [False, True]
        assert all(task.feature.number == 1 and task.feature.total == 1 for task in tasks)
        assert tasks[1].previous_failure
        assert provider.implementations == 2
        assert inputs[-1]["execution"]["outcome"] == "failed"
