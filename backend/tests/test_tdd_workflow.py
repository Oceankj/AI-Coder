# Author: Ching Kao
# Student ID: 85768427
"""Run the production graph with real stdio MCP and Node, replacing only Google."""

import asyncio
import io
import json
import os
import shutil
from functools import partial
from dataclasses import replace
from types import SimpleNamespace
from zipfile import ZipFile
from unittest.mock import AsyncMock

import pytest
from google.genai import types
from google.genai.models import AsyncModels

from fastapi.testclient import TestClient
from scripted_gemini import structured_gemini, ScriptedGemini, fixture_prompt, planned_feature

from ai_coder.main import create_app
from ai_coder.agents.tester import Assessment, Decision, Tester as RoleTester
from ai_coder.agents.runtime import AgentExecutionError
from ai_coder.orchestration.tdd import TDDRun, planner_feature_input
from pydantic import ValidationError

from ai_coder.agents.planner import Feature, Plan, _validate_plan
from ai_coder.models import RunContext
from ai_coder.workspaces.style_checks import STYLELINT_COMMAND
from ai_coder.workspaces.checks import run_checks
from ai_coder.workspaces.spotify import SPOTIFY_CAPABILITY


def test_spotify_request_supplies_contract_to_planner_and_workers(settings, tmp_path, monkeypatch):
    feature = Plan.model_validate({
        "spec": "Search Spotify in the browser",
        "browserApp": True,
        "features": [{
            "title": "Spotify search", "criteria": ["Find tracks"],
            "implementationFiles": ["app.js"],
            "checks": {"testFiles": ["test/app.test.js"], "stylesheets": []},
        }],
    })
    plan = AsyncMock(return_value=feature)
    monkeypatch.setattr("ai_coder.agents.planner.Planner.specify", plan)
    run = SimpleNamespace(provider="codex", input=SimpleNamespace(
        to_json=lambda: {"description": "Search Spotify for tracks", "requirements": []},
    ))
    storage = SimpleNamespace(get_run=lambda *_: run, list_project_files=lambda _: [],
                              workspace_dir=lambda _: tmp_path)
    workflow = TDDRun(storage, object(), settings, RunContext("workspace", "run"))
    state = asyncio.run(workflow.specify({}))
    contract = plan.await_args.args[0]["spotifyRuntime"]
    assert "/spotify/runtime/search" in contract
    assert "/spotify/runtime/draft" in contract
    assert (tmp_path / SPOTIFY_CAPABILITY).is_file()
    assert workflow.feature_input(state)["spotifyRuntime"] == contract


def test_stored_feature_uses_planner_schema_when_revising():
    stored = planned_feature(tests=["test/genre.test.js"], implementation=["app.js"])
    stored["browserChecks"] = {
        "stylesheets": ["styles.css"],
        "computedStyles": [{"selector": "#genre", "property": "display", "allowedValues": ["block"]}],
    }
    aligned = planner_feature_input(stored)
    assert Feature.model_validate(aligned).to_handoff() == {
        **{key: value for key, value in stored.items() if key != "browserChecks"},
        "cssFiles": ["styles.css"],
    }


def test_old_browser_check_continuation_resumes_with_stylelint(settings):
    feature = planned_feature(implementation=["styles.css"])
    feature.update(testFiles=[], browserChecks={
        "stylesheets": ["styles.css"],
        "computedStyles": [{"selector": "#app", "property": "font-family", "allowedValues": ["system-ui"]}],
    })
    run = SimpleNamespace(provider="groq", continuation={
        "index": 0, "resume_node": "plan", "phase": "Green", "spec": "Repair CSS", "features": [feature],
    })
    storage = SimpleNamespace(get_run=lambda *_: run)
    state = TDDRun(storage, object(), settings, RunContext("workspace", "run")).initial_state()
    assert state["features"][0]["cssFiles"] == ["styles.css"]
    assert "browserChecks" not in state["features"][0]


def test_planner_discards_unknown_context_paths_without_dropping_planned_files():
    plan = Plan.model_validate({
        "spec": "Build a selector page", "browserApp": True,
        "features": [{
            "title": "Selector", "criteria": ["Choose a genre"],
            "checks": {"testFiles": ["test/selector.test.js"], "stylesheets": []},
            "implementationFiles": ["app.js"],
            "relatedFiles": ["src/ui/genreMood.css", "styles.css"],
        }],
    })
    _validate_plan(plan, limit=4, pending_count=None, existing_files=())
    assert plan.features[0].relatedFiles == ["styles.css"]
    assert plan.features[0].implementationFiles == ["app.js"]
    assert plan.features[0].checks.testFiles == ["test/selector.test.js"]


def test_planner_rejects_css_check_without_an_available_file():
    plan = Plan.model_validate({
        "spec": "Style the page", "browserApp": True,
        "features": [{
            "title": "Styles", "criteria": ["Readable text"],
            "checks": {"testFiles": [], "stylesheets": ["missing.css"]},
            "implementationFiles": ["app.js"],
        }],
    })
    with pytest.raises(AgentExecutionError, match="must exist or be created"):
        _validate_plan(plan, limit=4, pending_count=None, existing_files=())


def exports_plan(*features):
    return Plan.model_validate({"spec": "Mix playlists", "features": [
        {"title": f"Feature {number}", "criteria": ["Works"],
         "checks": {"testFiles": [f"test/f{number}.test.js"], "stylesheets": []},
         "implementationFiles": files, "exports": exports}
        for number, (files, exports) in enumerate(features, start=1)
    ]})


def export(module, name="generatePlaylist"):
    return {"module": module, "name": name, "signature": "(songs) -> Song[]"}


def test_planner_exports_may_name_this_earlier_or_existing_modules():
    plan = exports_plan(
        (["src/mixer.js"], [export("src/mixer.js")]),
        (["src/store.js"], [export("src/mixer.js"), export("src/store.js", "savePlaylist"), export("lib/util.js", "helper")]),
    )
    _validate_plan(plan, limit=4, pending_count=None, existing_files=("lib/util.js",))
    handoff = plan.features[1].to_handoff()
    assert handoff["exports"][1] == {"module": "src/store.js", "name": "savePlaylist", "signature": "(songs) -> Song[]"}


@pytest.mark.parametrize(("features", "message"), [
    # A later feature's module does not exist when this feature is tested.
    ([(["src/mixer.js"], [export("src/store.js")]), (["src/store.js"], [])], "must exist or be an implementation file"),
    ([(["src/mixer.js"], [export("src/mixer.js"), export("src/mixer.js")])], "must be unique"),
    ([(["src/mixer.js"], [export("../outside.js")])], "exports.module"),
])
def test_planner_rejects_invalid_exports(features, message):
    with pytest.raises(AgentExecutionError, match=message):
        _validate_plan(exports_plan(*features), limit=4, pending_count=None, existing_files=())


def test_planner_export_names_must_be_identifiers():
    with pytest.raises(ValidationError):
        exports_plan((["src/mixer.js"], [export("src/mixer.js", "generate playlist")]))


@pytest.mark.parametrize("plans_entry_page", [False, True])
def test_planner_wires_each_new_browser_feature_through_starter_entry(plans_entry_page):
    plan = Plan.model_validate({
        "spec": "Build a selector page", "browserApp": True,
        "features": [
            {"title": title, "criteria": ["Works in the page"],
             "checks": {"testFiles": [f"test/{name}.test.js"], "stylesheets": []},
             "implementationFiles": [source]}
            for title, name, source in [
                ("Selector", "selector", "src/ui/selector.js"),
                ("Integration", "integration", "src/app.js"),
            ]
        ],
    })
    if plans_entry_page:
        plan.features[-1].implementationFiles.append("index.html")
    _validate_plan(plan, limit=4, pending_count=None, existing_files=())
    assert [feature.implementationFiles for feature in plan.features] == [
        ["src/ui/selector.js", "app.js"],
        ["src/app.js", "index.html"] if plans_entry_page else ["src/app.js", "app.js"],
    ]


def test_green_missing_implementation_returns_to_coder():
    state = {"execution": {"id": 2, "outcome": "failed", "failed": 2, "timedOut": False}}
    assessment = Assessment(
        decision=Decision.IMPLEMENTATION_DEFECT,
        reason="src/todo.js is missing after Coder wrote index.html.",
    )
    route, corrected = TDDRun.route_assessment(assessment, state, "Green")
    assert route == "code"
    assert corrected.decision == Decision.IMPLEMENTATION_DEFECT


@pytest.mark.parametrize("phase", ["Red", "Green"])
def test_harness_defect_returns_to_tester(phase):
    """A harness defect is the Tester's to fix, in either phase."""
    state = {"execution": {"id": 2, "outcome": "failed", "failed": 1, "timedOut": False}}
    assessment = Assessment(
        decision=Decision.HARNESS_DEFECT,
        reason="The test imports app.js in Node but asserts on a separate JSDOM document.",
    )
    route, corrected = TDDRun.route_assessment(assessment, state, phase)
    assert route == "tests"
    assert corrected.decision == Decision.HARNESS_DEFECT


@pytest.mark.parametrize("phase", ["Red", "Green"])
def test_loader_contract_failure_routes_to_tester_without_coder_budget(settings, monkeypatch, phase):
    from ai_coder.workspaces.browser import TEST_HARNESS_CONTRACT_MARKER

    class Storage:
        run = SimpleNamespace(provider="groq", repair_count=0)

        def get_run(self, *_):
            return self.run

        def append_event(self, *_args, **_kwargs):
            pass

        def update_run(self, _context, **changes):
            raise AssertionError(f"Harness correction spent Coder budget: {changes}")

    async def no_model(*_args, **_kwargs):
        raise AssertionError("A known loader contract error should not need model diagnosis")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", no_model)
    storage = Storage()
    runner = TDDRun(storage, None, settings, RunContext("ws", "run"))
    state = {
        "spec": "Save playlists", "index": 0,
        "features": [{"title": "Save", "criteria": ["Save playlists"], "implementationFiles": ["app.js"]}],
        "execution": {
            "id": 1, "testFile": "test/save.test.js", "command": "node --test test/save.test.js",
            "outcome": "failed", "exitCode": 1, "failed": 1, "timedOut": False,
            "log": f"TypeError: {TEST_HARNESS_CONTRACT_MARKER}: ES module exports cannot be replaced",
        },
    }
    for attempt in range(3):
        result = asyncio.run(runner.assess(state, phase))
        assert result["assessment"]["decision"] == ("test_invalid" if attempt < 2 else "blocked")
        assert result["route"] == ("tests" if attempt < 2 else "pause")
        assert storage.run.repair_count == 0
        state["viability_repairs"] = result.get("viability_repairs", state.get("viability_repairs"))


def test_truncated_implementation_repairs_code_without_reauthoring_tests(settings, monkeypatch):
    provider = ScriptedGemini()
    provider.spec["features"] = [planned_feature(implementation=["add.cjs", "README.md"])]
    test_steps = 0
    diagnoses = 0
    coder_targets = []

    def generate(**kwargs):
        nonlocal test_steps, diagnoses
        response = provider(**kwargs)
        prompt = fixture_prompt(**kwargs)
        part = response.candidates[0].content.parts[0]
        if prompt.startswith("Tester author.") and part.text:
            test_steps += 1
        if prompt.startswith("Tester diagnosis"):
            diagnoses += 1
        if prompt.startswith("Coder.") and part.text:
            target = json.loads(kwargs["contents"][0].parts[0].text)["target"]["path"]
            coder_targets.append(target)
            if target == "README.md":
                part.text = json.dumps({"content": "Addition example."})
            elif len(coder_targets) == 1:
                part.text = json.dumps({"content": "exports.add = function ("})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Source syntax attribution"}).json()["id"]
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        checks = app.state.storage.list_check_executions(RunContext(ws, run.id))
        assert [c.outcome for c in checks] == ["failed", "failed", "passed", "passed"]
        assert [c.test_file for c in checks] == ["add.test.js"] * 3 + [None]
        assert "Syntax error in implementation file: add.cjs" in checks[1].log
        assert coder_targets == ["add.cjs", "README.md", "add.cjs"]
        assert test_steps == 1
        assert diagnoses == 0


def test_typeless_test_syntax_failure_returns_to_tester_without_diagnosis(settings, monkeypatch):
    provider = ScriptedGemini()
    phase_calls = []

    def generate(**kwargs):
        response = provider(**kwargs)
        prompt = fixture_prompt(**kwargs)
        part = response.candidates[0].content.parts[0]
        if prompt.startswith("Tester author."):
            if not phase_calls:
                part.text = json.dumps({"content": (
                    "import test from 'node:test';\n"
                    "for (const value of ['0', 0, '-2', -2) {}\n"
                )})
            phase_calls.append("tester")
        if prompt.startswith("Tester diagnosis"):
            phase_calls.append("diagnosis")
        if prompt.startswith("Coder."):
            phase_calls.append("coder")
            part.text = json.dumps({"content": "exports.add = (a, b) => a + b;"})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Typeless test syntax repair"}).json()["id"]
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        assert result.repair_count == 1
        checks = app.state.storage.list_check_executions(RunContext(ws, run.id))
        assert "Syntax error in test file: add.test.js" in checks[0].log
        assert phase_calls == ["tester", "tester", "coder"]


def test_css_only_feature_uses_stylelint_and_routes_invalid_css_to_coder(settings, monkeypatch):
    provider = ScriptedGemini()
    feature = planned_feature(implementation=["styles.css"])
    feature.update(testFiles=[], cssFiles=["styles.css"])
    provider.spec["features"] = [feature]
    author_calls = []

    async def fake_install(*_args, **_kwargs):
        return "Stylelint available in this routing test."

    async def fake_stylelint(project, _args, _timeout, *, stdin=None):
        stored = (project / "styles.css").read_text()
        if stdin is not None:
            assert stored == "/* starter */", "a candidate must not replace the served stylesheet before validation"
        content = stdin.read().decode() if stdin is not None else stored
        return (1, False, "styles.css:1:1 Unknown word") if content.startswith("export ") else (0, False, "CSS passed Stylelint.")

    monkeypatch.setattr("ai_coder.orchestration.tdd.install_approved_packages", fake_install)
    monkeypatch.setattr("ai_coder.workspaces.style_checks._run_command", fake_stylelint)

    def generate(**kwargs):
        response = provider(**kwargs)
        prompt = fixture_prompt(**kwargs)
        if prompt.startswith("Planner."):
            task = json.loads(kwargs["contents"][0].parts[0].text)
            css = next(item for item in task["files"] if item["path"] == "styles.css")
            assert css["referencedBy"] == ["index.html"]
        elif prompt.startswith("Tester"):
            author_calls.append("tester")
        elif prompt.startswith("Coder."):
            task = json.loads(kwargs["contents"][0].parts[0].text)
            assert task["target"]["path"] == "styles.css"
            assert task["tests"] == []
            assert task["feature"]["cssFiles"] == ["styles.css"]
            assert task["target"]["content"] == "/* starter */"
            author_calls.append("coder")
            if len(author_calls) == 2:
                assert "Unknown word" in task["execution"]["log"]
            content = "export const bad = true;" if author_calls == ["coder"] else "form { display: flex; }"
            response.candidates[0].content.parts[0].text = json.dumps({"content": content})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = storage.create_workspace("Browser-only CSS")
        project = storage.workspace_dir(ws.id) / "project"
        (project / "index.html").write_text('<link rel="stylesheet" href="./styles.css"><form></form>')
        (project / "styles.css").write_text("/* starter */")
        run = client.portal.call(app.state.runs.start, ws.id, "Style the form", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws.id, run.id)
        checks = storage.list_check_executions(RunContext(ws.id, run.id))
        assert result.status == "completed", result.error
        assert result.repair_count == 1
        assert [c.command for c in checks] == [STYLELINT_COMMAND] * 5
        assert [(c.passed, c.failed) for c in checks] == [(1, 0), (0, 1), (1, 0), (1, 0), (1, 0)]
        assert "Unknown word" in checks[1].log
        assert author_calls == ["coder", "coder"]
        assert (project / "styles.css").read_text() == "form { display: flex; }"
        assert not (project / "package.json").exists()


@pytest.mark.parametrize(("execution", "expected"), [
    ({"command": "Node check", "testFile": "test/playlist.test.js", "outcome": "failed"}, ["app.js"]),
    ({"command": STYLELINT_COMMAND, "stylesheet": "theme.css", "outcome": "failed"}, ["theme.css"]),
])
def test_green_repair_scopes_code_and_stylesheet_failures(execution, expected):
    run = object.__new__(TDDRun)
    run.runtime = None
    run.prepare_test_environment = AsyncMock()
    run.generate_files = AsyncMock()
    state = {"index": 0, "phase": "Green", "execution": execution, "features": [
        {"implementationFiles": ["app.js", "styles.css", "theme.css"]},
    ]}

    asyncio.run(run.implement(state))

    assert run.generate_files.await_args.args[3] == expected


def test_red_node_esm_missing_implementation_routes_to_coder(settings, monkeypatch, tmp_path):
    class Storage:
        run = SimpleNamespace(provider="groq", repair_count=0)

        def get_run(self, *_):
            return self.run

        def project_dir(self, _context):
            return tmp_path

        def list_project_files(self, _context):
            return []

        def update_run(self, _context, **changes):
            for key, value in changes.items():
                setattr(self.run, key, value)

        def append_event(self, *_args, **_kwargs):
            pass

    async def invalid(*_args, **_kwargs):
        return Assessment(decision=Decision.TEST_INVALID, reason="The import failed before assertions.")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", invalid)
    runner = TDDRun(Storage(), None, settings, RunContext("ws", "run"))
    state = {
        "spec": "Build a todo app with a JavaScript module.", "index": 0,
        "features": [{"title": "Todo", "criteria": ["Add a task"]}],
        "execution": {
            "id": 1, "outcome": "failed", "failed": 1, "timedOut": False,
            "log": f"Cannot find module '{tmp_path / 'todo.js'}' imported from {tmp_path / 'todo.test.js'}",
        },
    }
    result = asyncio.run(runner.assess(state, "Red"))
    assert result["route"] == "code"
    assert result["assessment"]["decision"] == "expected_failure"
    assert runner.run_record().repair_count == 0


def test_tester_uses_fixed_node_runner_under_one_role_prompt():
    prompts = []
    systems = []

    async def capture(_role, system_prompt, _task, *, instructions, **_options):
        systems.append(system_prompt)
        prompts.append(instructions)
        return SimpleNamespace(output=Assessment(decision=Decision.EXPECTED_FAILURE, reason="Red."))

    tester = RoleTester(SimpleNamespace(execute=capture))
    asyncio.run(tester.write_cases({"target": {"path": "old.test.js", "content": None}}, apply_output=None))
    asyncio.run(tester.write_cases({"target": {"path": "new.test.js", "content": None}}, apply_output=None))
    asyncio.run(tester.assess_execution({"execution": {}}, "Red"))
    assert systems == [RoleTester.SYSTEM_PROMPT] * 3
    assert "Tester diagnosis (Red)" in prompts[2]
    assert "node:test and node:assert/strict" in prompts[0]
    assert prompts[0] == prompts[1]
    assert "Register each case in this test file unconditionally" in prompts[1]
    assert "fail if its handler is missing" in prompts[1]


@pytest.mark.parametrize(("missing_path", "expected_route"), [
    ("./add.cjs", "code"), ("./typo.cjs", "tests"),
])
def test_red_missing_specified_module_routes_to_coder(settings, monkeypatch, tmp_path,
                                                       missing_path, expected_route):
    class Storage:
        run = SimpleNamespace(provider="groq", repair_count=0)

        def get_run(self, *_):
            return self.run

        def project_dir(self, _context):
            return tmp_path

        def list_project_files(self, _context):
            return []

        def update_run(self, _context, **changes):
            for key, value in changes.items():
                setattr(self.run, key, value)

        def append_event(self, *_args, **_kwargs):
            pass

    async def invalid(*_args, **_kwargs):
        return Assessment(decision=Decision.TEST_INVALID, reason="The module could not be imported.")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", invalid)
    runner = TDDRun(Storage(), None, settings, RunContext("ws", "run"))
    state = {
        "spec": "Create add.cjs exporting add.", "index": 0,
        "features": [{"title": "Addition", "criteria": ["add(1,2) is 3"]}],
        "execution": {"id": 1, "outcome": "failed", "failed": 1,
                      "timedOut": False, "log": f"Error: Cannot find module '{missing_path}'"},
    }
    result = asyncio.run(runner.assess(state, "Red"))
    assert result["route"] == expected_route
    assert runner.run_record().repair_count == (0 if expected_route == "code" else 1)


def test_legacy_acceptance_checkpoint_finishes_without_replaying_features(settings, monkeypatch):
    provider = ScriptedGemini()
    generate = AsyncMock(side_effect=structured_gemini(provider))
    monkeypatch.setattr(AsyncModels, "generate_content", generate)
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        storage = app.state.storage
        workspace = storage.create_workspace("Legacy review")
        run = storage.create_run(workspace.id, "Build an adder", [])
        context = RunContext(workspace.id, run.id)
        (storage.project_dir(context) / "add.cjs").write_text("exports.add = (a,b) => a+b;")
        storage.block_run(context, "Previous model outage", {
            **provider.spec, "index": 1, "resume_node": "acceptance",
        })
        client.portal.call(app.state.runs.resume, context, "Continue")
        client.portal.call(app.state.scheduler.wait_idle)
        base = f"/api/workspaces/{workspace.id}/runs/{run.id}"
        assert client.get(base).json()["status"] == "completed"
        assert client.get(base + "/download").status_code == 200
        assert generate.await_count == 1
        assert fixture_prompt(**generate.await_args.kwargs).startswith("Coordinator report.")


@pytest.mark.parametrize("approve", [True, False])
def test_package_request_requires_the_users_actual_approval(settings, monkeypatch, approve):
    provider = ScriptedGemini()
    install = AsyncMock(return_value="Workspace npm dependencies installed.")
    monkeypatch.setattr("ai_coder.orchestration.tdd.install_approved_packages", install)

    def generate(**kwargs):
        prompt = fixture_prompt(**kwargs)
        last = kwargs["contents"][-1].parts[0]
        if "AI Coder Coordinator" in prompt and last.text in {"retry", "approve jsdom@26.1.0", "decline jsdom"}:
            # Even a fabricated tool argument cannot authorize an installation.
            part = provider.tool("resumeRun", {"clarification": "approve jsdom@26.1.0"})
            return types.GenerateContentResponse(
                candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
            )
        reply = provider(**kwargs)
        part = reply.candidates[0].content.parts[0]
        if (prompt.startswith("Tester author.") and part.text
                and "user declined jsdom" not in kwargs["contents"][0].parts[0].text):
            part.text = json.dumps({"content": "require('jsdom');\n" + json.loads(part.text)["content"]})
        return reply

    async def install_fake(project, packages, **_):
        assert packages == {"jsdom": "26.1.0"}
        module = project / "node_modules" / "jsdom"
        module.mkdir(parents=True)
        (module / "index.js").write_text("module.exports = {};")
    install.side_effect = install_fake

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Package approval"}).json()["id"]
        run_id = chat(client, ws, "Build an adder")["runId"]
        base = f"/api/workspaces/{ws}/runs/{run_id}"
        client.portal.call(app.state.scheduler.wait_idle)
        run = client.get(base).json()
        assert run["status"] == "blocked", run
        assert "approve jsdom@<version>" in run["error"]
        install.assert_not_awaited()

        chat(client, ws, "retry", runId=run_id)
        client.portal.call(app.state.scheduler.wait_idle)
        assert client.get(base).json()["status"] == "blocked"
        install.assert_not_awaited()

        answer = "approve jsdom@26.1.0" if approve else "decline jsdom"
        assert chat(client, ws, answer, runId=run_id)["runId"] == run_id
        client.portal.call(app.state.scheduler.wait_idle)
        run = client.get(base).json()
        assert run["status"] == "completed", run
        assert install.await_count == int(approve)
        packages = app.state.storage.approved_packages(RunContext(ws, run_id))
        assert packages == ({"jsdom": "26.1.0"} if approve else {})


def test_red_blocker_gets_one_test_harness_repair_before_pausing(monkeypatch):
    class Storage:
        run = SimpleNamespace(provider="groq", repair_count=0)
        events = []

        def get_run(self, *_):
            return self.run

        def update_run(self, _context, **changes):
            for key, value in changes.items():
                setattr(self.run, key, value)

        def append_event(self, _context, kind, message, **_kwargs):
            self.events.append((kind, message))

        def list_project_files(self, _context):
            return []

    async def blocked(*_args, **_kwargs):
        return Assessment(decision=Decision.BLOCKED, reason="document.addEventListener is not a function")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", blocked)
    storage = Storage()
    runner = TDDRun(storage, None, SimpleNamespace(max_repairs=3, max_repairs_per_feature=2), RunContext("ws", "run"))
    state = {
        "spec": "Persist tasks", "index": 0,
        "features": [{"title": "Load tasks", "criteria": ["Show saved tasks"]}],
        "execution": {"id": 1, "outcome": "failed", "failed": 2,
                      "timedOut": False, "log": "failureType: 'hookFailed'"},
    }
    first = asyncio.run(runner.assess(state, "Red"))
    assert first["route"] == "tests"
    assert storage.run.repair_count == 1
    second = asyncio.run(runner.assess(state, "Red"))
    assert second["route"] == "pause"
    storage.run.repair_count = 0
    state["execution"]["log"] = "failureType: 'testCodeFailure'"
    genuine_block = asyncio.run(runner.assess(state, "Red"))
    assert genuine_block["route"] == "pause"


def chat(client, workspace, text, **context):
    response = client.post(
        "/api/chat",
        json={"workspaceId": workspace, **context, "messages": [{"role": "user", "content": text}]},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_chat_to_verified_download(settings, monkeypatch):
    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(ScriptedGemini(block=True))))
    app = create_app(replace(settings, gemini_api_key="integration-fixture"))
    with TestClient(app) as client:
        workspace = client.post("/api/workspaces", json={"name": "TDD integration"}).json()["id"]
        run = chat(client, workspace, "Build an adder")["runId"]
        base = f"/api/workspaces/{workspace}/runs/{run}"
        client.portal.call(app.state.scheduler.wait_idle)
        detail = client.get(base).json()
        assert detail["status"] == "blocked", detail
        assert "numeric types" in detail["error"]
    # Restart between clarification turns to prove the checkpoint is durable.
    app = create_app(replace(settings, gemini_api_key="integration-fixture"))
    with TestClient(app) as client:
        assert chat(client, workspace, "Use integers", runId=run)["runId"] == run
        client.portal.call(app.state.scheduler.wait_idle)
        detail = client.get(base).json()
        assert detail["status"] == "completed", detail
        assert detail["checks"]["tests"] == "passed"
        assert "completed" in chat(client, workspace, "progress", runId=run)["message"]["content"]
        assert len(client.get(f"/api/workspaces/{workspace}/runs").json()) == 1
        directory = settings.workspaces_root / workspace / "runs" / run
        assert (directory / "artifacts" / f"{run}.zip").is_file()
        checks = json.loads((directory / "checks.json").read_text())["executions"]
        assert [c["outcome"] for c in checks] == ["failed", "failed", "failed", "passed", "passed"]
        assert [c["passed"] for c in checks] == [0, 0, 0, 1, 1]
        assert "MODULE_NOT_FOUND" in checks[0]["log"]
        assert "0 !== 3" in checks[2]["log"]
        calls = [json.loads(line) for line in settings.llm_record_path.read_text().splitlines()]
        run_calls = [c for c in calls if c.get("runId") == run and c["event"] == "completed"]
        assert {c["role"] for c in run_calls} == {"planner", "tester", "coder", "coordinator"}
        assert detail["usage"]["apiCalls"] == len(run_calls)
        assert detail["coordinatorReport"] and "All required tests passed" in detail["coordinatorReport"]
        events = client.get(base + "/events").json()["events"]
        assert {e["role"] for e in events if e["type"] == "role_started"} == {"planner", "tester", "coder"}
        assert not any(e["type"].startswith("environment_") for e in events)
        assert not any(e["type"] == "acceptance" for e in events)
        assert not any(e["type"] == "tool_call" for e in events)
        writes = [e for e in events if e["type"] == "tool_result"]
        assert writes and all(
            e["role"] in {"tester", "coder"} and e["message"].endswith("→ writeFile: completed")
            for e in writes
        )
        assert all("role" not in e for e in events if e["type"] == "checks")
        assert any(e["type"] == "diagnosis" and "expected_failure" in e["message"] for e in events)
        with ZipFile(io.BytesIO(client.get(base + "/download").content)) as archive:
            assert {"add.cjs", "add.test.js"} <= set(archive.namelist())


@pytest.mark.parametrize(
    "max_repairs, second_feature, expected_status", [(0, False, "blocked"), (3, True, "completed")]
)
def test_repair_limit_and_feature_routing(
    settings, monkeypatch, max_repairs, second_feature, expected_status
):
    provider = ScriptedGemini(second_feature=second_feature)
    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(provider)))
    app = create_app(replace(settings, max_repairs=max_repairs, gemini_api_key="integration-fixture"))
    with TestClient(app) as client:
        workspace = client.post("/api/workspaces", json={"name": "TDD routing"}).json()["id"]
        run = chat(client, workspace, "Build an adder")["runId"]
        base = f"/api/workspaces/{workspace}/runs/{run}"
        client.portal.call(app.state.scheduler.wait_idle)
        detail = client.get(base).json()
        assert detail["status"] == expected_status, detail
        events = client.get(base + "/events").json()["events"]
        if expected_status == "blocked":
            assert "Repair budget exhausted" in detail["error"]
            assert provider.implementations == 1
            assert client.get(base + "/download").status_code == 409
        else:
            directory = settings.workspaces_root / workspace / "runs" / run
            tasks = json.loads((directory / "tasks.json").read_text())["tasks"]
            assert sum(t["role"] == "planner" for t in tasks) == 1
            assert all(t["status"] == "submitted" for t in tasks)
            coder_tasks = [t for t in tasks if t["role"] == "coder"]
            assert [t["feature"]["number"] for t in coder_tasks] == [1, 1]
            assert all(t["plan"] == provider.spec["spec"] for t in coder_tasks)
            assert "0 !== 3" in coder_tasks[-1]["previousFailure"]
            diagnoses = [e["message"] for e in events if e["type"] == "diagnosis"]
            assert any("test_invalid" in d for d in diagnoses)
            assert any("already_passing" in d for d in diagnoses)
            assert [e["message"] for e in events if e["type"] == "feature_completed"] == [
                "Addition",
                "Adding zero",
            ]
            assert "2 passed, 0 failed" in [e["message"] for e in events if e["type"] == "checks"][-1]
            assert provider.implementations == 2


@pytest.mark.parametrize(("titles", "test_path", "expected_error"), [
    ([], "add.test.js", "Plan.features"),
    (["   "], "add.test.js", "Plan.features"),
    (["A", "B"], "add.test.js", "at most 1 features"),
    (["Addition"], "add.test.cjs", "testFiles must end in .test.js"),
    (["Addition"], "add.TEST.JS", "testFiles must end in .test.js"),
])
def test_invalid_plan_stops_before_implementation(settings, monkeypatch, titles, test_path, expected_error):
    provider = ScriptedGemini()
    provider.spec["features"] = [planned_feature(title, ["Returns 3"], tests=[test_path]) for title in titles]
    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(provider)))
    app = create_app(replace(settings, gemini_api_key="fixture", max_features=1))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Planning"}).json()["id"]
        base = f"/api/workspaces/{ws}/runs"
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", []).id
        client.portal.call(app.state.scheduler.wait_idle)
        result = client.get(f"{base}/{run}").json()
        assert result["status"] == "blocked" and expected_error in result["error"]
        assert result["activeRole"] is None and result["checks"]["tests"] == "not_run"
        assert provider.implementations == 0
        tasks = app.state.storage.list_tasks(RunContext(ws, run))
        assert len(tasks) == 1
        assert tasks[0].result.outcome == "failure"


def test_planner_timeout_releases_workspace_and_shutdown_cancels_next_run(settings, monkeypatch):
    async def exercise():
        started = asyncio.Queue()
        cancelled = []
        async def stalled(**kwargs):
            call = len(cancelled) + 1
            started.put_nowait(call)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(call)

        monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=stalled))
        app = create_app(replace(settings, agent_timeout_seconds=0.5, gemini_api_key="fixture"))
        storage, runs, scheduler = app.state.storage, app.state.runs, app.state.scheduler
        ws = storage.create_workspace("Scheduling").id
        first = runs.start(ws, "First", [])
        assert await asyncio.wait_for(started.get(), 10) == 1
        second = runs.start(ws, "Second", [])
        assert storage.get_run(ws, first.id).active_role.value == "planner"
        assert storage.get_run(ws, second.id).status == "queued"
        assert await asyncio.wait_for(started.get(), 10) == 2
        assert storage.get_run(ws, first.id).status == "failed"
        assert storage.get_run(ws, second.id).status == "running"
        await scheduler.shutdown()
        interrupted = storage.get_run(ws, second.id)
        assert interrupted.status == "failed" and interrupted.active_role is None
        assert cancelled == [1, 2]

    asyncio.run(exercise())


@pytest.mark.parametrize("case", ["no_test_file", "false_pass", "shared_budget"])
def test_unverified_feature_cannot_complete(settings, monkeypatch, case):
    provider = ScriptedGemini(second_feature=case == "shared_budget")

    def generate(**kwargs):
        reply = provider(**kwargs)
        part = reply.candidates[0].content.parts[0]
        phase = fixture_prompt(**kwargs)
        if case == "no_test_file" and phase.startswith("Tester author."):
            part.function_call = None
            part.text = "All tests are ready."
        elif case == "false_pass" and phase.startswith("Tester diagnosis (Red)"):
            part.text = json.dumps({"decision": "already_passing", "reason": "Looks correct."})
        elif case == "shared_budget" and phase.startswith("Coder.") and part.text:
            # The first feature passes after repair. The zero case still fails.
            part.text = json.dumps({"content": json.loads(part.text)["content"].replace(
                "a + b", "(b === 0 ? -1 : a + b)"
            )})
        return reply

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture", max_repairs=2))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Evidence"}).json()["id"]
        if case == "false_pass":
            # Exercise conflicting diagnosis on a failing assertion, not an
            # absent module now handled deterministically before diagnosis.
            project = settings.workspaces_root / ws / "project"
            project.mkdir(exist_ok=True)
            (project / "add.cjs").write_text("exports.add = () => 0;")
        run = chat(client, ws, "Build an adder")["runId"]
        client.portal.call(app.state.scheduler.wait_idle)
        base = f"/api/workspaces/{ws}/runs/{run}"
        detail = client.get(base).json()
        assert detail["status"] == "blocked"
        assert detail["checks"]["tests"] == ("not_run" if case == "no_test_file" else "failed")
        assert client.get(base + "/download").status_code == 409
        if case == "shared_budget":
            assert "Repair budget exhausted" in detail["error"]
            events = client.get(base + "/events").json()["events"]
            assert [e["message"] for e in events if e["type"] == "feature_completed"] == ["Addition"]
        else:
            assert provider.implementations == 0


def test_skipped_target_repairs_only_that_file_and_never_advances(settings, monkeypatch):
    provider = ScriptedGemini()
    provider.spec["features"][0]["testFiles"] = ["existing.test.js", "skipped.test.js"]
    authored = []

    def generate(**kwargs):
        response = provider(**kwargs)
        if fixture_prompt(**kwargs).startswith("Tester author."):
            task = json.loads(kwargs["contents"][0].parts[0].text)
            path = task["target"]["path"]
            authored.append(path)
            source = "require('node:test')('existing', () => {});" if path == "existing.test.js" else (
                "require('node:test').skip('new behavior', () => {});"
            )
            response.candidates[0].content.parts[0].text = json.dumps({"content": source})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture", max_repairs=1))
    with TestClient(app) as client:
        ws = app.state.storage.create_workspace("Independent file verdicts").id
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "blocked" and "skipped.test.js" in result.error
        assert authored == ["existing.test.js", "skipped.test.js", "skipped.test.js"]
        assert provider.implementations == 0
        checks = app.state.storage.list_check_executions(RunContext(ws, run.id))
        assert [(c.test_file, c.outcome) for c in checks] == [
            ("existing.test.js", "passed"), ("skipped.test.js", "failed"),
        ] * 2


@pytest.mark.parametrize(("entry", "edit"), [
    ("green", None), ("red_review", "empty"), ("red_review", "missing_module"),
])
def test_project_regression_blocks_without_feature_repair_and_rechecks_on_resume(settings, monkeypatch, entry, edit):
    provider = ScriptedGemini()

    def generate(**kwargs):
        reply = provider(**kwargs)
        if fixture_prompt(**kwargs).startswith("Coder."):
            reply.candidates[0].content.parts[0].text = json.dumps(
                {"content": "exports.add = (a, b) => a + b;"}
            )
        return reply

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="fixture", max_repairs=0))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = storage.create_workspace("Regression gate").id
        run = storage.create_run(ws, "Verify addition", [])
        context = RunContext(ws, run.id)
        project = storage.project_dir(context)
        target, unrelated = project / "add.test.js", project / "older.test.js"
        passing = "require('node:test')('works', () => {});"
        target.write_text(passing)
        unrelated.write_text("require('node:test')('older behavior', () => {throw Error('regression')});")
        storage.block_run(context, "Previous interruption", {
            **provider.spec, "index": 0, "resume_node": entry,
            "execution": {"id": 1, "outcome": "passed", "passed": 1},  # legacy suite-only evidence
        })
        client.portal.call(app.state.runs.resume, context, "Continue")
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws, run.id)
        assert result.status == "blocked" and "older behavior" in result.error
        assert result.continuation["resume_node"] == "regression" and result.repair_count == 0
        assert result.continuation["phase"] == ("Green" if entry == "green" else "Red")
        checks = storage.list_check_executions(context)
        assert [(c.test_file, c.outcome) for c in checks] == [("add.test.js", "passed"), (None, "failed")]

        unrelated.write_text(passing)
        # Workspace edits during a pause can invalidate an earlier feature verdict.
        if edit == "empty":
            target.write_text("// no registered tests")
        elif edit == "missing_module":
            target.write_text(
                "require('node:test')('adds', () => "
                "require('node:assert/strict').equal(require('./add.cjs').add(1, 2), 3));"
            )
        client.portal.call(app.state.runs.resume, context, "Recheck")
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws, run.id)
        if entry == "green":
            assert result.status == "completed"
            assert [(c.test_file, c.outcome) for c in storage.list_check_executions(context)[2:]] == [
                ("add.test.js", "passed"), (None, "passed")
            ]
        elif edit == "empty":
            assert result.status == "blocked" and "No test passed in add.test.js" in result.error
        else:
            assert result.status == "completed", result.error
            assert result.repair_count == 0
            assert any(
                e.type == "checks" and "Red" in e.message and "(failed)" in e.message
                for e in storage.list_events(context)
            )
        assert provider.implementations == int(edit == "missing_module")


def test_prior_feature_regression_routes_to_coder_with_failed_test(settings, monkeypatch):
    from ai_coder.models import AgentRole
    from ai_coder.mcp.tools.files import FileTools
    from ai_coder.mcp.tools.scope import ToolScope

    storage = create_app(settings).state.storage
    ws = storage.create_workspace("Regression repair")
    run = storage.create_run(ws.id, "Preserve addition while adding multiplication", [])
    ctx = RunContext(ws.id, run.id)
    project = storage.project_dir(ctx)
    (project / "math.cjs").write_text("exports.add = () => 0; exports.multiply = (a, b) => a * b;")
    (project / "prior.test.js").write_text(
        "const test = require('node:test'); const assert = require('node:assert/strict'); "
        "test('addition survives', () => assert.equal(require('./math.cjs').add(1, 2), 3));"
    )
    (project / "current.test.js").write_text(
        "const test = require('node:test'); const assert = require('node:assert/strict'); "
        "test('multiplication works', () => assert.equal(require('./math.cjs').multiply(2, 3), 6));"
    )
    features = [
        planned_feature("Addition", ["Add numbers"], tests=["prior.test.js"], implementation=["math.cjs"]),
        planned_feature("Multiplication", ["Multiply numbers"], tests=["current.test.js"], implementation=["math.cjs"]),
    ]
    seen = []

    async def diagnose(_self, task, phase, **_kwargs):
        seen.append((task, phase))
        return Assessment(decision=Decision.IMPLEMENTATION_DEFECT, reason="Current code broke addition.")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", diagnose)
    workflow = TDDRun(storage, None, settings, ctx)
    state = {"spec": "Preserve addition and add multiplication", "features": features,
             "index": 1, "phase": "Green", "resume_node": ""}
    command = asyncio.run(workflow.verify(state))
    assert command.goto == "code"
    assert command.update["execution"]["testFile"] == "prior.test.js"
    assert command.update["execution"]["regression"] is True
    assert seen[0][1] == "Green" and seen[0][0]["test"]["path"] == "prior.test.js"
    assert storage.get_run(ws.id, run.id).repair_count == 1
    coder_state = {**state, **command.update}
    files = FileTools(ToolScope(storage, ctx, AgentRole.CODER))
    handoff = workflow.file_input(coder_state, files, features[1], "math.cjs")
    assert [test["path"] for test in handoff["tests"]] == ["current.test.js", "prior.test.js"]
    assert handoff["execution"]["regression"] is True
    assert TDDRun.resume_at({"resume_node": "regression_diagnose"}) == "verify"


def test_existing_baseline_test_regression_routes_to_coder(settings, monkeypatch):
    storage = create_app(settings).state.storage
    ws = storage.create_workspace("Existing test regression")
    run = storage.create_run(ws.id, "Keep existing addition", [])
    ctx = RunContext(ws.id, run.id)
    project = storage.project_dir(ctx)
    source = project / "math.cjs"
    source.write_text("exports.add = (a, b) => a + b; exports.multiply = (a, b) => a * b;")
    (project / "existing.test.js").write_text(
        "const test = require('node:test'); const assert = require('node:assert/strict'); "
        "test('existing addition', () => assert.equal(require('./math.cjs').add(1, 2), 3));"
    )
    assert asyncio.run(run_checks(storage, ctx)).outcome == "passed"
    (project / "current.test.js").write_text(
        "const test = require('node:test'); const assert = require('node:assert/strict'); "
        "test('multiplication', () => assert.equal(require('./math.cjs').multiply(2, 3), 6));"
    )
    source.write_text("exports.add = () => 0; exports.multiply = (a, b) => a * b;")
    feature = planned_feature(tests=["current.test.js"], implementation=["math.cjs"])

    async def diagnose(_self, task, phase, **_kwargs):
        assert phase == "Green" and task["test"]["path"] == "existing.test.js"
        return Assessment(decision=Decision.IMPLEMENTATION_DEFECT, reason="Current code broke existing addition.")

    monkeypatch.setattr("ai_coder.agents.tester.Tester.assess_execution", diagnose)
    workflow = TDDRun(storage, None, settings, ctx)
    state = {"spec": "Preserve existing addition", "features": [feature], "index": 0,
             "phase": "Green", "resume_node": "", "existing_files": ["existing.test.js", "math.cjs"]}
    command = asyncio.run(workflow.verify(state))
    assert command.goto == "code"
    assert command.update["execution"]["testFile"] == "existing.test.js"
    assert command.update["execution"]["regression"] is True
    assert storage.get_run(ws.id, run.id).repair_count == 1


def test_node_exit_timeout_releases_next_run_in_workspace(settings, tmp_path, monkeypatch):
    real_node = shutil.which("node")
    if not real_node:
        pytest.skip("Node.js is not installed")
    wrapper = tmp_path / "node"
    # Only the first runner invocation closes its output and stays alive.
    wrapper.write_text(
        '#!/bin/sh\nif mkdir "$0.once" 2>/dev/null; then\n'
        '  exec 1>&- 2>&-\n  exec /bin/sleep 10\nfi\n'
        f'exec "{real_node}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr("ai_coder.orchestration.tdd.run_checks", partial(run_checks, timeout_seconds=1))
    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(ScriptedGemini())))
    app = create_app(replace(settings, gemini_api_key="fixture"))
    storage, runs, scheduler = app.state.storage, app.state.runs, app.state.scheduler

    async def exercise():
        ws = storage.create_workspace("Queue after timeout").id
        first = runs.start(ws, "Build addition", [])
        second = runs.start(ws, "Build addition", [])
        await asyncio.wait_for(scheduler.wait_idle(), 8)
        assert storage.get_run(ws, first.id).status == "blocked"
        assert storage.list_check_executions(RunContext(ws, first.id))[0].timed_out
        assert storage.get_run(ws, second.id).status == "completed"

    asyncio.run(exercise())


def test_missing_module_uses_importer_and_current_feature_targets(settings):
    storage = create_app(settings).state.storage
    workspace = storage.create_workspace("Nested test")
    run = storage.create_run(workspace.id, "Implement addition", [])
    context = RunContext(workspace.id, run.id)
    root = storage.project_dir(context)
    workflow = TDDRun(storage, None, settings, context)
    state = {
        "index": 0, "features": [planned_feature(tests=["tests/add.test.js"], implementation=["src/add.cjs"])],
        "spec": "This project has src/add.cjs and src/other.cjs.",
        "execution": {"testFile": "tests/add.test.js"},
    }
    for module, expected in [("add.cjs", "src/add.cjs"), ("other.cjs", None)]:
        state["execution"]["log"] = f"Cannot find module './{module}'\nRequire stack:\n- {root}/src/shared.cjs"
        assert workflow.missing_implementation(state) == expected


# --- Harness defects, viability checks, and per-feature repair budgets --------

BAD_DOM_TEST = (
    "const test = require('node:test');\n"
    "const assert = require('node:assert/strict');\n"
    "const { JSDOM } = require('jsdom');\n"
    "const path = require('node:path');\n"
    "test('genre select exists', async () => {\n"
    "  const dom = new JSDOM('<!doctype html><body><main id=\"app\"></main></body>', { url: 'http://localhost/' });\n"
    "  const appPath = path.join(__dirname, '..', 'app.js');\n"
    "  await import(`file://${appPath}`);\n"
    "  const select = dom.window.document.querySelector('#genre-select');\n"
    "  assert.ok(select, '#genre-select element should exist');\n"
    "});\n"
)

LOADER_DOM_TEST = (
    "const test = require('node:test');\n"
    "const assert = require('node:assert/strict');\n"
    "const { loadApp, closeApp } = require('./helpers/loadApp.js');\n"
    "test('genre select exists', async () => {\n"
    "  const loaded = await loadApp({ module: 'app.js' });\n"
    "  try {\n"
    "    assert.ok(loaded.document.querySelector('#genre-select'), '#genre-select element should exist');\n"
    "  } finally {\n"
    "    closeApp(loaded);\n"
    "  }\n"
    "  const reloaded = await loadApp({ module: 'app.js' });\n"
    "  try { assert.ok(reloaded.document.querySelector('#genre-select')); }\n"
    "  finally { closeApp(reloaded); }\n"
    "});\n"
)

GENRE_APP_JS = (
    "function init(root) {\n"
    "  const select = document.createElement('select');\n"
    "  select.id = 'genre-select';\n"
    "  const option = document.createElement('option');\n"
    "  option.value = 'rock';\n"
    "  option.textContent = 'Rock';\n"
    "  select.append(option);\n"
    "  root.append(select);\n"
    "}\n"
    "if (typeof document !== 'undefined' && document.getElementById('app')) {\n"
    "  init(document.getElementById('app'));\n"
    "}\n"
)


def test_dom_test_harness_viability_routes_to_tester_without_budget(settings, monkeypatch, browser_test_install):
    """The exact failure from the 2026-11-29 run: a Node import plus a
    separate JSDOM document. The viability check sends it back to Tester
    after diagnosis without spending repair budget; the
    rewritten loader-based test then drives the feature to completion.

    The npm install is stubbed (as in other graph tests) and jsdom is
    installed into the project up front, so the Node tests still execute
    against the real jsdom package."""
    import subprocess

    from ai_coder.workspaces.browser import TEST_LOADER_CONTENT

    provider = ScriptedGemini()
    provider.spec["features"] = [planned_feature(
        "Genre and Mood Selection UI", ["Selecting a genre shows matching moods"],
        tests=["test/genre.test.js"], implementation=["app.js"],
    )]
    provider.spec["spec"] = "Build a genre and mood selector page."
    author_tasks = []
    diagnoses = []

    def generate(**kwargs):
        response = provider(**kwargs)
        prompt = fixture_prompt(**kwargs)
        part = response.candidates[0].content.parts[0]
        if prompt.startswith("Tester author."):
            task = json.loads(kwargs["contents"][0].parts[0].text)
            author_tasks.append(task)
            assert task.get("testLoader") == "test/helpers/loadApp.js"
            assert "test/helpers/loadApp.js" in prompt
            assert "reloadApp(loaded)" in prompt
            assert "ES module namespace exports cannot be monkey-patched" in prompt
            assert "init(mount) renders the page and returns no public API" in prompt
            assert "Do not test behavior assigned to a later feature" in prompt
            part.text = json.dumps({"content": BAD_DOM_TEST if len(author_tasks) == 1 else LOADER_DOM_TEST})
        elif prompt.startswith("Tester diagnosis"):
            diagnoses.append(prompt)
            if len(diagnoses) == 1:
                part.text = json.dumps({"decision": "harness_defect", "reason": "The import never receives the JSDOM document."})
        elif prompt.startswith("Coder."):
            part.text = json.dumps({"content": GENRE_APP_JS})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="<redacted>"))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = storage.create_workspace("DOM harness viability").id
        project = storage.workspace_dir(ws) / "project"
        (project / "index.html").write_text(
            '<!doctype html><html><body><main id="app"></main>'
            '<script type="module" src="./app.js"></script></body></html>', encoding="utf-8",
        )
        (project / "app.js").write_text("// Application entry point.\nexport {};\n", encoding="utf-8")
        subprocess.run(
            ["npm", "install", "--no-save", "--ignore-scripts", "--no-audit", "--no-fund", "jsdom@27.4.0"],
            cwd=project, check=True, capture_output=True, timeout=120,
        )
        run = client.portal.call(app.state.runs.start, ws, "Build a genre selector", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        assert result.repair_count == 0
        assert len(author_tasks) == 2
        assert len(diagnoses) == 2
        checks = storage.list_check_executions(RunContext(ws, run.id))
        assert [c.outcome for c in checks] == ["failed", "failed", "passed", "passed"]
        assert [c.test_file for c in checks] == ["test/genre.test.js"] * 3 + [None]
        assert (project / "test/helpers/loadApp.js").read_text(encoding="utf-8") == TEST_LOADER_CONTENT


def test_model_harness_defect_routes_to_tester(settings, monkeypatch):
    """A model diagnosis of harness_defect at Green goes back to Tester,
    and the rewrite task carries that decision."""
    provider = ScriptedGemini()
    author_tasks = []
    diagnoses = 0

    def generate(**kwargs):
        nonlocal diagnoses
        response = provider(**kwargs)
        prompt = fixture_prompt(**kwargs)
        if prompt.startswith("Tester author."):
            author_tasks.append(json.loads(kwargs["contents"][0].parts[0].text))
        elif prompt.startswith("Tester diagnosis"):
            diagnoses += 1
            if diagnoses == 1:
                response.candidates[0].content.parts[0].text = json.dumps({
                    "decision": "harness_defect",
                    "reason": "The test imports add.cjs in Node but asserts on a separate JSDOM document.",
                })
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="<redacted>"))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Harness defect routing"}).json()["id"]
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        assert result.repair_count == 1
        assert len(author_tasks) == 2
        assert author_tasks[1]["assessment"]["decision"] == "harness_defect"


def test_per_feature_repair_budget_blocks_before_global_cap(settings, monkeypatch):
    """One bad feature stops at its own budget (4) while the global budget
    (6) still has room, so later features are not starved."""
    provider = ScriptedGemini()

    def generate(**kwargs):
        response = provider(**kwargs)
        if fixture_prompt(**kwargs).startswith("Coder."):
            response.candidates[0].content.parts[0].text = json.dumps(
                {"content": "exports.add = (a, b) => 0;\n"})
        return response

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="<redacted>"))
    with TestClient(app) as client:
        ws = client.post("/api/workspaces", json={"name": "Per-feature budget"}).json()["id"]
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = app.state.storage.get_run(ws, run.id)
        assert result.status == "blocked"
        assert "Repair budget exhausted" in result.error
        assert result.repair_count == 4
        assert result.feature_repair_counts == {0: 4}


def test_provider_timeout_during_coder_turn_does_not_consume_repair_budget(settings, monkeypatch):
    """A provider timeout interrupts the Coder turn; the run pauses with the
    Coder as the resume node and no repair spent. Resuming retries the same
    turn and completes without ever charging the budget."""
    from ai_coder.llm.errors import LLMError

    provider = ScriptedGemini()
    fail_coder = True

    def generate(**kwargs):
        if fixture_prompt(**kwargs).startswith("Coder."):
            if fail_coder:
                raise LLMError(504, "GEMINI_TIMEOUT", "Gemini took too long to respond.")
            response = provider(**kwargs)
            response.candidates[0].content.parts[0].text = json.dumps(
                {"content": "exports.add = (a, b) => a + b;\n"})
            return response
        return provider(**kwargs)

    monkeypatch.setattr(AsyncModels, "generate_content", AsyncMock(side_effect=structured_gemini(generate)))
    app = create_app(replace(settings, gemini_api_key="<redacted>"))
    with TestClient(app) as client:
        storage = app.state.storage
        ws = client.post("/api/workspaces", json={"name": "Provider timeout resume"}).json()["id"]
        run = client.portal.call(app.state.runs.start, ws, "Build an adder", [])
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws, run.id)
        assert result.status == "blocked"
        assert result.continuation["resume_node"] == "code"
        assert result.repair_count == 0
        assert result.feature_repair_counts == {}

        fail_coder = False
        client.portal.call(app.state.runs.resume, RunContext(ws, run.id), "Continue")
        client.portal.call(app.state.scheduler.wait_idle)
        result = storage.get_run(ws, run.id)
        assert result.status == "completed", result.error
        assert result.repair_count == 0
