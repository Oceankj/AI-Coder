# Author: Ching Kao
# Student ID: 85768427
"""Coder receives actual tests without duplicating task-record metadata."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient
from google.genai.models import AsyncModels

from scripted_gemini import structured_gemini, ScriptedGemini, fixture_prompt, planned_feature
from ai_coder.agents.planning_context import MAX_SAMPLE_CHARS, _snippets
from ai_coder.agents.tester import Assessment, Decision, Tester as RoleTester
from ai_coder.main import create_app
from ai_coder.models import AgentRole, RunContext
from ai_coder.agents.runtime import AgentExecutionError
from ai_coder.agents.tools import FileContent
from ai_coder.mcp.client import AgentMCPClient, MCPServerError
from ai_coder.mcp.tools.files import FileTools
from ai_coder.mcp.tools.scope import ToolScope
from ai_coder.orchestration.tdd import MAX_FILE_CONTEXT_CHARS, TDDRun, WorkflowBlock
from ai_coder.storage.repository import FileStorage
from ai_coder.workspaces.checks import IMPORT_SCOPE_CHECK
from ai_coder.workspaces.environment import BROWSER_TEST_PACKAGES
from ai_coder.workspaces.style_checks import STYLELINT_VERSION

# The browser starter creates styles.css, so Stylelint joins the DOM test packages.
STARTER_TEST_PACKAGES = {**BROWSER_TEST_PACKAGES, "stylelint": STYLELINT_VERSION}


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
        "features": [planned_feature()],
        "test_runner": "node:test",
        "execution": {"id": 2, "command": "node --test", "outcome": "failed", "log": "Expected 3, got 0"},
        "assessment": {"decision": "implementation_defect", "reason": "Expected 3, got 0"},
        "environment": {"packages": {}},
        "clarification": "Integers only",
    }
    payload = handoff(coder_run, state)
    assert payload == {
        "spec": state["spec"], "feature": state["features"][0],
        "tests": [{"path": "add.test.js", "content": "// Revised test"}],
        "target": {"path": "add.cjs", "content": None}, "relatedFiles": [],
        "execution": {"command": "node --test", "outcome": "failed", "log": "Expected 3, got 0"},
        "clarification": "Integers only", "assessment": state["assessment"],
    }


def test_test_content_budget_keeps_whole_files_and_marks_omissions(coder_run):
    project = coder_run.storage.project_dir(coder_run.ctx)
    (project / "a.test.js").write_text("a" * (MAX_FILE_CONTEXT_CHARS - 1), encoding="utf-8")
    (project / "b.test.js").write_text("bb", encoding="utf-8")
    (project / "c.test.js").write_text("c", encoding="utf-8")
    state = {"spec": "Add", "index": 0, "features": [planned_feature(tests=["a.test.js", "b.test.js", "c.test.js"])]}
    tests = handoff(coder_run, state)["tests"]
    assert len(tests[0]["content"]) == MAX_FILE_CONTEXT_CHARS - 1
    assert tests[1]["path"] == "b.test.js"
    assert "readFile" in tests[1]["omitted"]
    assert "content" not in tests[1]
    assert tests[2]["content"] == "c"


def handoff(run, state):
    files = FileTools(ToolScope(run.storage, run.ctx, AgentRole.CODER))
    feature = state["features"][state["index"]]
    return run.file_input(state, files, feature, feature["implementationFiles"][0])


def test_test_read_failure_blocks_instead_of_hiding_evidence(coder_run):
    project = coder_run.storage.project_dir(coder_run.ctx)
    (project / "add.test.js").write_bytes(b"\xff")
    state = {"spec": "Add", "index": 0, "features": [planned_feature()]}
    with pytest.raises(WorkflowBlock, match="Cannot read planned file add.test.js"):
        handoff(coder_run, state)


def test_invalid_file_content_does_not_write_the_target(coder_run):
    files = FileTools(ToolScope(coder_run.storage, coder_run.ctx, AgentRole.CODER))
    with pytest.raises(ValidationError, match="pattern"):
        coder_run.write_output(None, "add.cjs", FileContent(content=" "), [])
    assert not (files.scope.project_dir / "add.cjs").exists()


def test_workflow_writes_go_through_the_role_mcp_server(coder_run):
    # Real MCP stdio subprocess for the Coder role: an allowed target is
    # written, and a test file is refused by the server's role permissions.
    project = coder_run.storage.project_dir(coder_run.ctx)
    state = {"index": 0}

    async def write_both():
        async with AgentMCPClient(coder_run.settings.workspaces_root, coder_run.ctx, AgentRole.CODER) as mcp:
            written = []
            await coder_run.write_output(mcp, "add.cjs", state, FileContent(content="module.exports = 1;"), written)
            assert written == ["add.cjs"]
            with pytest.raises(WorkflowBlock, match="Could not write planned file add.test.js: .*test"):
                await coder_run.write_output(mcp, "add.test.js", state, FileContent(content="changed"), [])

    original_test = (project / "add.test.js").read_text() if (project / "add.test.js").exists() else None
    asyncio.run(write_both())
    assert (project / "add.cjs").read_text() == "module.exports = 1;"
    current_test = (project / "add.test.js").read_text() if (project / "add.test.js").exists() else None
    assert current_test == original_test
    events = coder_run.storage.list_events(coder_run.ctx)
    assert [e.message for e in events if e.type == "tool_result"] == ["coder → writeFile: completed"]


def test_unavailable_mcp_server_blocks_the_authoring_step(coder_run, monkeypatch):
    async def fail(client):
        raise MCPServerError("server did not start")

    async def never(*args, **kwargs):
        raise AssertionError("No agent should run without its MCP server.")

    monkeypatch.setattr(AgentMCPClient, "__aenter__", fail)
    state = {"spec": "Add", "index": 0, "features": [planned_feature()]}
    with pytest.raises(WorkflowBlock, match="coder MCP server is unavailable"):
        asyncio.run(coder_run.generate_files(state, "code", AgentRole.CODER, ["add.cjs"], never))


@pytest.mark.parametrize(
    ("app_source", "availability"),
    [(None, "later"), ("export {};", "later"), ("export function initApp() {}", "later"),
     ("export function initApp() {}", "completed"), ("export function initApp() {}", "existing")],
)
def test_static_import_from_later_feature_returns_to_tester(
    coder_run, monkeypatch, app_source, availability,
):
    project = coder_run.storage.project_dir(coder_run.ctx)
    (project / "pattern.js").write_text("export const generatePattern = () => '*';\n")
    if app_source is not None:
        (project / "app.js").write_text(app_source)
    test_file = "test/pattern.test.js"
    (project / "test").mkdir()
    (project / test_file).write_text(
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import { generatePattern } from '../pattern.js';\n"
        "import {\n  initApp,\n} from '../app.js?test';\n"
        "test('generate a pattern', () => assert.equal(generatePattern(1), '*'));\n"
    )
    state = {
        "spec": "Implement pattern generation, then the browser UI.",
        "index": 0,
        "features": [
            planned_feature("Pattern logic", tests=[test_file], implementation=["pattern.js"]),
            planned_feature("Browser UI", tests=["test/app.test.js"], implementation=["app.js"]),
        ],
    }
    if availability == "completed":
        state["features"].insert(0, planned_feature("Existing app", implementation=["app.js"]))
        state["index"] = 1
    elif availability == "existing":
        state["existing_files"] = ["app.js"]
    feature = state["features"][state["index"]]
    files = FileTools(ToolScope(coder_run.storage, coder_run.ctx, AgentRole.TESTER))
    task = coder_run.file_input(state, files, feature, test_file)
    assert task.get("laterImplementationFiles", []) == (["app.js"] if availability == "later" else [])
    diagnose = AsyncMock()
    monkeypatch.setattr(RoleTester, "assess_execution", diagnose)
    result = asyncio.run(coder_run.check(state, "Green"))
    if availability != "later":
        assert result["execution"]["outcome"] == "passed"
        assert result["execution"]["passed"] == 1
        return

    assert result["execution"]["outcome"] == "failed"
    assert result["execution"]["command"] == IMPORT_SCOPE_CHECK
    assert result["execution"]["passed"] == result["execution"]["failed"] == 0

    result = asyncio.run(coder_run.assess({**state, **result}, "Green"))

    assert result["route"] == "tests"
    assert result["assessment"]["decision"] == "test_invalid"
    assert f"{test_file} imports app.js, which is assigned to a later feature" in result["assessment"]["reason"]
    assert coder_run.run_record().repair_count == 1
    diagnose.assert_not_awaited()


def contract_state(test_file, exports):
    feature = planned_feature("Mixer", tests=[test_file], implementation=["app.js"])
    feature["exports"] = exports
    return {"spec": "Mix playlists.", "index": 0, "features": [feature]}


def write_project(coder_run, files):
    project = coder_run.storage.project_dir(coder_run.ctx)
    for path, source in {"package.json": '{"type": "module"}\n', **files}.items():
        (project / path).write_text(source)


ESM_TEST = (
    "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
    "import {{ {name} }} from './app.js';\n"
    "test('mixes', () => assert.deepEqual({name}([]), []));\n"
)
GENERATE = [{"module": "app.js", "name": "generatePlaylist", "signature": "(songs) -> Song[]"}]


@pytest.mark.parametrize(("phase", "app", "called", "route", "decision", "reason"), [
    # Coder did not export the declared name: implementation must change.
    ("Green", "export const mixPlaylist = s => s;\n", "generatePlaylist",
     "code", "implementation_defect", "Declared exports are missing: app.js: generatePlaylist"),
    # The implementation follows the contract; the test calls an undeclared name.
    ("Green", "export const generatePlaylist = s => s;\n", "mixSongs",
     "tests", "test_invalid", "calls mixSongs, which feature.exports does not declare"),
    # Before implementation, a call to an undeclared name already shows the test is wrong.
    ("Red", "export const init = () => {};\n", "mixSongs",
     "tests", "test_invalid", "calls mixSongs, which feature.exports does not declare"),
])
def test_contract_routes_failures_without_model_diagnosis(
    coder_run, monkeypatch, phase, app, called, route, decision, reason,
):
    test_file = "mixer.test.js"
    write_project(coder_run, {"app.js": app, test_file: ESM_TEST.format(name=called)})
    state = contract_state(test_file, GENERATE)
    diagnose = AsyncMock()
    monkeypatch.setattr(RoleTester, "assess_execution", diagnose)

    result = asyncio.run(coder_run.check(state, phase))
    assert result["execution"]["outcome"] == "failed"
    result = asyncio.run(coder_run.assess({**state, **result}, phase))

    assert (result["route"], result["assessment"]["decision"]) == (route, decision)
    assert reason in result["assessment"]["reason"]
    diagnose.assert_not_awaited()


def test_failure_matching_the_contract_still_gets_a_diagnosis(coder_run, monkeypatch):
    # The declared name exists and the test calls it; only a model can judge the wrong value.
    test_file = "mixer.test.js"
    write_project(coder_run, {
        "app.js": "export const generatePlaylist = s => [1];\n",
        test_file: ESM_TEST.format(name="generatePlaylist"),
    })
    state = contract_state(test_file, GENERATE)
    diagnose = AsyncMock(return_value=Assessment(decision=Decision.IMPLEMENTATION_DEFECT, reason="Wrong value."))
    monkeypatch.setattr(RoleTester, "assess_execution", diagnose)
    result = asyncio.run(coder_run.check(state, "Green"))
    result = asyncio.run(coder_run.assess({**state, **result}, "Green"))
    diagnose.assert_awaited_once()
    assert (result["route"], result["assessment"]["reason"]) == ("code", "Wrong value.")


def test_dom_test_breaking_loader_rules_returns_to_tester_outside_repair_budget(coder_run, monkeypatch):
    test_file = "ui.test.js"
    write_project(coder_run, {"app.js": "export function init(mount) {}\n", test_file: (
        "const test = require('node:test');\nconst assert = require('node:assert/strict');\n"
        "global.Event = class {};\n"
        "test('clicks', () => assert.equal(1, 2));\n"
    )})
    (coder_run.storage.project_dir(coder_run.ctx) / "package.json").write_text("{}\n")
    coder_run.test_packages = dict(BROWSER_TEST_PACKAGES)
    state = contract_state(test_file, [])
    diagnose = AsyncMock()
    monkeypatch.setattr(RoleTester, "assess_execution", diagnose)

    result = asyncio.run(coder_run.check(state, "Red"))
    result = asyncio.run(coder_run.assess({**state, **result}, "Red"))

    assert result["route"] == "tests"
    assert "uses global.Event instead of loaded.window.Event" in result["assessment"]["reason"]
    assert result["viability_repairs"] == {0: 1}
    assert coder_run.run_record().repair_count == 0
    diagnose.assert_not_awaited()


def test_planner_snippet_keeps_relevant_line_after_a_long_preceding_line():
    selector = 'const output = document.querySelector("#output");\n'
    source = '// heading\n' + ('x' * MAX_SAMPLE_CHARS) + '\n' + selector

    snippets = _snippets(source, {"output"})

    assert {"startLine": 3, "content": selector} in snippets
    assert sum(len(item["content"]) for item in snippets) <= MAX_SAMPLE_CHARS


def test_existing_project_handoff_reuses_source_tests_and_public_interface(settings, monkeypatch):
    provider = ScriptedGemini()
    source_path, view_path, dependency_path = "src/triangle.mjs", "src/view.mjs", "src/formatter.mjs"
    test_path = "test/triangle.test.js"
    public_interface = "triangle(n) returns rows, and render(n) joins them into the same public string."
    provider.spec = {"spec": public_interface, "features": [{
        **planned_feature("Extend triangle", ["render(2) returns two rows"], tests=[test_path],
                          implementation=[source_path, view_path]),
        "relatedFiles": [dependency_path], "publicInterface": public_interface,
    }]}
    original_code = "export const triangle = () => '*';"
    original_view = "import { triangle } from './triangle.mjs';\nexport const render = n => triangle(n);"
    updated_code = "export const triangle = n => Array.from({length: n}, (_, i) => '*'.repeat(i + 1));"
    formatter = "export const format = rows => rows.join('\\n');"
    original_test = (
        "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
        "import { render } from '../src/view.mjs';\n"
        "test('keeps original behavior', () => assert.equal(render(1), '*'));\n"
    )
    authored_test = original_test + "test('adds a row', () => assert.equal(render(2), '*\\n**'));\n"
    calls = []

    def generate(**kwargs):
        prompt = fixture_prompt(**kwargs)
        response = provider(**kwargs)
        task = json.loads(kwargs["contents"][0].parts[0].text)
        if prompt.startswith("Planner."):
            calls.append("planner")
            inventory = {item["path"]: item for item in task["files"]}
            assert inventory[source_path]["referencedBy"] == [view_path]
            assert inventory[view_path]["referencedBy"] == [test_path]
            assert inventory[source_path]["snippets"] == [{"startLine": 1, "content": original_code}]
            assert inventory[view_path]["snippets"] == [{"startLine": 1, "content": original_view}]
            assert inventory["private/.env.json"] == {"path": "private/.env.json"}
            assert "readFile" in kwargs["config"].system_instruction
        elif prompt.startswith("Tester author."):
            calls.append("tester")
            assert task["target"] == {"path": test_path, "content": original_test}
            assert task["feature"]["publicInterface"] == public_interface
            assert task["relatedFiles"] == []
            response.candidates[0].content.parts[0].text = json.dumps({"content": authored_test})
        elif prompt.startswith("Coder."):
            path = task["target"]["path"]
            calls.append(path)
            assert task["tests"] == [{"path": test_path, "content": authored_test}]
            related = {item["path"]: item["content"] for item in task["relatedFiles"]}
            assert related[dependency_path] == formatter
            if path == source_path:
                assert task["target"]["content"] == original_code
                content = updated_code
            else:
                assert task["target"]["content"] == original_view
                assert related[source_path] == updated_code
                content = ("import { triangle } from './triangle.mjs';\n"
                           "import { format } from './formatter.mjs';\n"
                           "export const render = n => format(triangle(n));")
            response.candidates[0].content.parts[0].text = json.dumps({"content": content})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = storage.create_workspace("Existing triangle")
        project = storage.workspace_dir(ws.id) / "project"
        for path, source in (
            (source_path, original_code), (view_path, original_view),
            (dependency_path, formatter), (test_path, original_test),
            ("private/.env.json", '{"token": "fixture-secret"}'),
        ):
            file = project / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
        run = client.portal.call(app.state.runs.start, ws.id, "Extend triangle using the formatter", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws.id, run.id)
        assert result.status == "completed", result.error
        assert calls == ["planner", "tester", source_path, view_path]
        assert (project / dependency_path).read_text() == formatter


def test_coder_receives_tests_through_gateway_and_keeps_repair_records(settings, monkeypatch):
    provider = ScriptedGemini()
    inputs = []
    tester_calls = []

    def generate(**kwargs):
        task_prompt = fixture_prompt(**kwargs)
        if task_prompt.startswith(("Tester author.", "Tester diagnosis")):
            config = kwargs["config"]
            task = json.loads(kwargs["contents"][0].parts[0].text)
            assert config.system_instruction.startswith(RoleTester.SYSTEM_PROMPT)
            diagnosing = task_prompt.startswith("Tester diagnosis")
            assert config.tools is None
            assert config.response_mime_type == "application/json"
            properties = config.response_json_schema["properties"]
            if diagnosing:
                assert {"decision", "reason"} == properties.keys()
            else:
                assert {"content"} == properties.keys()
                assert "readFile" not in config.system_instruction
            assert "outputFormat" not in task
            if diagnosing:
                assert task["test"]["path"] == task["execution"]["testFile"]
                assert "assert.equal" in task["test"]["content"]
            tester_calls.append(task_prompt.split(". ", 1)[0])
        if task_prompt.startswith("Coder."):
            first_message = kwargs["contents"][0].parts[0]
            if first_message.text:
                payload = json.loads(first_message.text)
                assert payload["tests"][0]["path"] == "add.test.js"
                assert "assert.equal" in payload["tests"][0]["content"]
                assert payload["execution"]["testFile"] == "add.test.js"
                assert payload["assessment"]["reason"]
                assert not {"taskFeature", "environment", "existingTestFiles"} & payload.keys()
                assert payload["target"]["path"] == "add.cjs"
                assert kwargs["config"].tools is None
                assert kwargs["config"].response_json_schema["properties"].keys() == {"content"}
                assert "writeFile" not in kwargs["config"].system_instruction
                inputs.append(payload)
        return provider(**kwargs)

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        workspace = app.state.storage.create_workspace("Gateway handoff")
        # Real scheduler, scoped file writes and Node checks; only provider replies are scripted.
        run = client.portal.call(app.state.runs.start, workspace.id, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        context = RunContext(workspace.id, run.id)
        result = app.state.storage.get_run(workspace.id, run.id)
        assert result.status == "completed", result.error
        tasks = [task for task in app.state.storage.list_tasks(context) if task.role == AgentRole.CODER]
        assert [task.repair for task in tasks] == [False, True]
        assert all(task.feature.number == 1 and task.feature.total == 1 for task in tasks)
        assert tasks[1].previous_failure
        assert any(call.startswith("Tester author") for call in tester_calls)
        assert any(call.startswith("Tester diagnosis (Green)") for call in tester_calls)
        assert provider.implementations == 2
        assert inputs[0]["target"]["content"] is None
        assert "=> 0" in inputs[-1]["target"]["content"]
        assert inputs[-1]["execution"]["outcome"] == "failed"


def test_multiple_implementation_files_get_one_call_each(settings, monkeypatch, browser_test_install):
    provider = ScriptedGemini()
    provider.spec["features"] = [
        planned_feature(implementation=["add.cjs", "index.html"])
    ]
    payloads = []

    def generate(**kwargs):
        prompt = fixture_prompt(**kwargs)
        if prompt.startswith("Tester author."):
            browser_test_install.assert_awaited_once()
            task = json.loads(kwargs["contents"][0].parts[0].text)
            assert task["testPackages"] == STARTER_TEST_PACKAGES
            assert task["browserStarter"]["mount"] == "#app"
        if prompt.startswith("Coder."):
            task = json.loads(kwargs["contents"][0].parts[0].text)
            payloads.append(task)
            assert "targets" not in task
            assert "assert.equal" in task["tests"][0]["content"]
            reply = provider(**kwargs)
            if task["target"]["path"] == "add.cjs":
                assert task["target"]["content"] is None
                content = "exports.add = (a, b) => a + b;"
            else:
                assert "import { init } from './app.js'" in task["target"]["content"]
                related = {file["path"]: file["content"] for file in task["relatedFiles"]}
                assert related["add.cjs"] == "exports.add = (a, b) => a + b;"
                content = "<title>Addition</title>"
            reply.candidates[0].content.parts[0].text = json.dumps({"content": content})
            return reply
        return provider(**kwargs)

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        storage = app.state.storage
        workspace = storage.create_workspace("Coordinated targets")
        run = client.portal.call(app.state.runs.start, workspace.id, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        context = RunContext(workspace.id, run.id)
        result = storage.get_run(workspace.id, run.id)
        assert result.status == "completed", result.error
        browser_test_install.assert_awaited_once_with(
            storage.project_dir(context), {}, test_packages=STARTER_TEST_PACKAGES,
            timeout_seconds=settings.setup_timeout_seconds,
        )
        assert storage.approved_packages(context) == {}
        assert [task["target"]["path"] for task in payloads] == ["add.cjs", "index.html"]
        assert (storage.project_dir(context) / "index.html").read_text() == "<title>Addition</title>"
        tasks = [task for task in storage.list_tasks(context) if task.role == AgentRole.CODER]
        assert [task.result.artifact_paths for task in tasks] == [["add.cjs"], ["index.html"]]


@pytest.mark.parametrize("scenario", ["new_browser", "existing_browser", "missing_entry", "module"])
def test_browser_starter_follows_the_plan_and_preserves_workspace_files(
    settings, monkeypatch, browser_test_install, scenario,
):
    browser = scenario != "module"
    provider = ScriptedGemini()
    provider.spec = {
        "browserApp": browser,
        "spec": "Export add(a,b) from the planned JavaScript file.",
        "features": [planned_feature(implementation=["app.js" if scenario == "new_browser" else "add.cjs"])],
    }
    tester_inputs = []
    coder_inputs = []
    expected_html = "<main id='existing'>Existing project</main>"

    def generate(**kwargs):
        prompt = fixture_prompt(**kwargs)
        task = json.loads(kwargs["contents"][0].parts[0].text)
        response = provider(**kwargs)
        part = response.candidates[0].content.parts[0]
        if prompt.startswith("Tester author."):
            tester_inputs.append(task)
            if scenario == "new_browser":
                part.text = json.dumps({"content":
                    "const test = require('node:test'); const assert = require('node:assert/strict');\n"
                    "test('adds', async () => assert.equal((await import('./app.js')).add(1, 2), 3));"
                })
        elif prompt.startswith("Tester diagnosis (Red)") and scenario == "new_browser":
            part.text = json.dumps({"decision": "expected_failure", "reason": "The starter lacks add."})
        elif prompt.startswith("Coder."):
            coder_inputs.append(task)
            source = ("export function init(mount) {}\nexport const add = (a, b) => a + b;"
                      if scenario == "new_browser" else
                      "export function init(mount) {}" if task["target"]["path"] == "app.js" else
                      "exports.add = (a, b) => a + b;")
            part.text = json.dumps({"content": source})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture", max_repairs=0))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = storage.create_workspace("Browser starter")
        project = storage.workspace_dir(ws.id) / "project"
        if scenario == "existing_browser":
            (project / "index.html").write_text(expected_html)
        if scenario == "new_browser":
            (project / "styles.css").write_text("body { margin: 0; }")
        run = client.portal.call(app.state.runs.start, ws.id, "Build the project", [])
        client.portal.call(app.state.scheduler.wait_idle)
        context = RunContext(ws.id, run.id)
        result = storage.get_run(ws.id, run.id)
        assert result.status == "completed", result.error
        starter_events = [event for event in storage.list_events(context) if event.type == "starter_created"]
        if scenario == "new_browser":
            assert list(tester_inputs[0]["browserStarter"]["files"]) == ["styles.css", "app.js", "index.html"]
            assert tester_inputs[0]["testPackages"] == STARTER_TEST_PACKAGES
            assert "import { init } from './app.js'" in (project / "index.html").read_text()
            assert (project / "styles.css").read_text() == "body { margin: 0; }"
            assert any(file["path"] == "index.html" for file in coder_inputs[0]["relatedFiles"])
            assert len(starter_events) == 1
            assert result.repair_count == 0
            assert any(event.type == "diagnosis" and "expected_failure" in event.message
                       for event in storage.list_events(context))
        elif scenario == "missing_entry":
            assert [task["target"]["path"] for task in coder_inputs] == ["add.cjs", "app.js"]
            assert "export function init" in (project / "app.js").read_text()
            assert len(starter_events) == 1
        else:
            assert "browserStarter" not in tester_inputs[0] and not starter_events
            assert not (project / "styles.css").exists()
            assert not (project / "app.js").exists()
            if scenario == "existing_browser":
                assert (project / "index.html").read_text() == expected_html
            else:
                assert not (project / "index.html").exists()
                browser_test_install.assert_not_awaited()
