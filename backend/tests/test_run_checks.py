# Author: Shih-Yun Huang
# Student ID: 20645816
# Author: Ching Kao
# Student ID: 85768427
"""Stage 3, step 3: the runChecks tool.

These tests run the real `node --test` on small generated projects, so they
need Node.js 22.13 or later; they are skipped when node is not installed.
"""
import asyncio
import shutil

import pytest

from ai_coder.mcp.tools.execution import ExecutionTools
from ai_coder.mcp.tools.scope import ToolScope
from ai_coder.models import AgentRole, RunContext
from ai_coder.storage.repository import FileStorage
from ai_coder.workspaces.checks import _parse_tap_counts, check_test_harness_viability, run_checks as run_project_checks
from ai_coder.workspaces.permissions import PermissionDeniedError

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

TEST_HEADER = 'import { test } from "node:test";\nimport assert from "node:assert/strict";\n'


@pytest.fixture
def storage(tmp_path):
    """A FileStorage rooted in the test's temporary folder."""
    return FileStorage(tmp_path / "workspaces")


@pytest.fixture
def context(storage):
    """A run whose project already has package.json and a small module."""
    workspace = storage.create_workspace("Test")
    run = storage.create_run(workspace.id, "Music Playlist Mixer", ["Mix songs"])
    context = RunContext(workspace.id, run.id)
    project = storage.project_dir(context)
    (project / "package.json").write_text('{"type": "module"}\n')
    (project / "playlist.js").write_text("export const add = (a, b) => a + b;\n")
    return context


def write(storage, context, path, text):
    """Write a file into the run's project (as the Coder or Tester would)."""
    target = storage.project_dir(context) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def run_checks(storage, context, role=AgentRole.TESTER, timeout=30.0):
    """Call runChecks the way the MCP server will, and wait for the result."""
    tools = ExecutionTools(ToolScope(storage, context, role), timeout_seconds=timeout)
    return asyncio.run(tools.run_checks())


def test_passing_tests_are_recorded(storage, context):
    """All tests pass: the result and checks.json both say "passed"."""
    write(storage, context, "add.test.js", TEST_HEADER + (
        'import { add } from "./playlist.js";\n'
        'test("adds", () => assert.equal(add(1, 2), 3));\n'
        'test("adds zero", () => assert.equal(add(0, 2), 2));\n'
    ))

    result = run_checks(storage, context)

    assert result["outcome"] == "passed"
    assert (result["passed"], result["failed"], result["exitCode"], result["timedOut"]) == (2, 0, 0, False)
    [execution] = storage.list_check_executions(context)
    assert execution.outcome == "passed" and execution.passed == 2
    assert execution.test_file is None
    assert "one process per test file" in execution.command


def test_suite_runs_top_level_await_tests_in_separate_processes(storage, context):
    for path in ("[a].test.js", "nested/awaited.test.js"):
        write(storage, context, path, TEST_HEADER + (
            "await test('runs to completion', async () => {\n"
            "  assert.equal(globalThis.fixtureValue, undefined);\n"
            "  globalThis.fixtureValue = 'set';\n"
            "});\n"
        ))
    scoped = asyncio.run(run_project_checks(storage, context, test_file="[a].test.js"))
    suite = asyncio.run(run_project_checks(storage, context, timeout_seconds=5))
    assert scoped.outcome == suite.outcome == "passed"
    assert (scoped.passed, suite.passed) == (1, 2)
    assert "[runChecks] [a].test.js" in suite.log
    assert "[runChecks] nested/awaited.test.js" in suite.log


def test_suite_fails_when_one_file_registers_no_passing_test(storage, context):
    write(storage, context, "a.test.js", TEST_HEADER + "test('passes', () => {});")
    write(storage, context, "b.test.js", "// no registered tests")
    result = asyncio.run(run_project_checks(storage, context))
    assert result.outcome == "failed"
    assert (result.passed, result.failed, result.exit_code) == (1, 1, 1)
    assert result.log.startswith("not ok - b.test.js:")


def test_suite_shares_timeout_across_files(storage, context, monkeypatch):
    for path in ("a.test.js", "b.test.js", "c.test.js"):
        write(storage, context, path, "// tested via the runner stub")
    clock = iter([0, 4])
    monkeypatch.setattr("ai_coder.workspaces.checks.monotonic", lambda: next(clock))
    calls = []

    async def execute(_project, args, seconds):
        calls.append((args[-1], seconds))
        if args[-1] == "./a.test.js":
            return 0, False, "# pass 1\n"
        return None, True, ""

    monkeypatch.setattr("ai_coder.workspaces.checks._run_command", execute)
    result = asyncio.run(run_project_checks(storage, context, timeout_seconds=5))
    assert calls == [("./a.test.js", 5), ("./b.test.js", 1)]
    assert result.timed_out and result.passed == 1
    assert result.log.startswith("not ok - b.test.js: Test execution timed out.")


def test_failing_test_is_recorded_with_its_output(storage, context):
    """One failing test makes the run fail, and the log shows which one."""
    write(storage, context, "add.test.js", TEST_HEADER + (
        'import { add } from "./playlist.js";\n'
        'test("adds", () => assert.equal(add(1, 2), 3));\n'
        'test("wrong", () => assert.equal(add(1, 2), 4));\n'
    ))

    result = run_checks(storage, context)

    assert result["outcome"] == "failed"
    assert (result["passed"], result["failed"]) == (1, 1)
    assert "not ok 2 - wrong" in result["log"]
    assert storage.list_check_executions(context)[0].outcome == "failed"


def test_runner_failure_before_tap_counts_is_recorded_as_failure(storage, context, monkeypatch):
    async def failed_runner(*_args, **_kwargs):
        return 1, False, "The test suite failed during setup."

    monkeypatch.setattr("ai_coder.workspaces.checks._run_command", failed_runner)
    write(storage, context, "setup.test.js", TEST_HEADER + 'test("setup", () => {});\n')
    result = asyncio.run(run_project_checks(storage, context, timeout_seconds=30))

    assert result.outcome == "failed"
    assert (result.passed, result.failed) == (0, 1)


@pytest.mark.parametrize("filename,owner", [("playlist.js", "implementation"), ("syntax.test.js", "test")])
@pytest.mark.parametrize("package_type", ["module", "typeless"])
def test_parser_failure_identifies_the_file_owner(storage, context, filename, owner, package_type):
    if package_type == "typeless":
        write(storage, context, "package.json", "{}\n")
        write(storage, context, "a-legacy.js", "return;\n")
    write(storage, context, "syntax.test.js", TEST_HEADER + "import { add } from './playlist.js';\ntest('add', () => assert.equal(add(1,2),3));")
    write(storage, context, filename, TEST_HEADER + "for (const value of ['0', 0, '-2', -2) {}\n")
    result = asyncio.run(run_project_checks(storage, context, timeout_seconds=30))
    assert result.outcome == "failed"
    assert f"[runChecks] Syntax error in {owner} file: {filename}" in result.log


def test_only_test_js_files_run(storage, context):
    """Files node would also treat as tests (test/x.js, x-test.js) are ignored."""
    write(storage, context, "real.test.js", TEST_HEADER + 'test("real", () => {});\n')
    write(storage, context, "test/sneaky.js", TEST_HEADER + 'test("sneaky", () => {});\n')
    write(storage, context, "also-test.js", TEST_HEADER + 'test("also", () => {});\n')

    result = run_checks(storage, context)

    assert result["passed"] == 1
    assert "sneaky" not in result["log"] and "also" not in result["log"]


def test_tests_cannot_touch_files_outside_the_project(storage, context, tmp_path):
    """Node's permission model blocks reads and writes outside project/."""
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    escaped = tmp_path / "escaped.txt"
    write(storage, context, "escape.test.js", TEST_HEADER + (
        'import fs from "node:fs";\n'
        f'test("read outside", () => fs.readFileSync({str(secret)!r}));\n'
        f'test("write outside", () => fs.writeFileSync({str(escaped)!r}, "x"));\n'
    ))

    result = run_checks(storage, context)

    assert result["failed"] == 2
    assert "ERR_ACCESS_DENIED" in result["log"]
    assert "top secret" not in result["log"]
    assert not escaped.exists()


def test_tests_cannot_read_secrets_from_the_environment(storage, context, monkeypatch):
    """Only PATH is passed on, so an API key in the backend's environment stays hidden."""
    monkeypatch.setenv("GEMINI_API_KEY", "should-not-leak")
    write(storage, context, "env.test.js", TEST_HEADER + (
        'test("no key", () => assert.equal(process.env.GEMINI_API_KEY, undefined));\n'
    ))

    result = run_checks(storage, context)

    assert result["outcome"] == "passed"


def test_endless_test_is_stopped_by_the_timeout(storage, context):
    """A stuck test is killed; the execution is recorded as timed out and failed."""
    write(storage, context, "loop.test.js", TEST_HEADER + 'test("forever", () => { while (true) {} });\n')

    result = run_checks(storage, context, timeout=2)

    assert result["timedOut"] is True
    assert result["exitCode"] is None
    assert result["outcome"] == "failed"
    assert "ran longer than 2 seconds" in result["log"]
    assert storage.list_check_executions(context)[0].timed_out is True


def test_no_test_files_is_refused_and_not_recorded(storage, context):
    """Running nothing must not count as a pass."""
    with pytest.raises(ValueError, match="No test files"):
        run_checks(storage, context)
    assert storage.list_check_executions(context) == []


@pytest.mark.parametrize("role", [AgentRole.PLANNER, AgentRole.CODER])
def test_only_the_tester_runs_checks(storage, context, role):
    """The orchestrator reads the check the Tester recorded; others may not add one."""
    write(storage, context, "a.test.js", TEST_HEADER + 'test("a", () => {});\n')
    with pytest.raises(PermissionDeniedError, match="Only the Tester runs checks"):
        run_checks(storage, context, role=role)


def test_missing_node_gives_a_readable_error(storage, context, monkeypatch, tmp_path):
    """Without node on PATH the tool explains what to install."""
    write(storage, context, "a.test.js", TEST_HEADER + 'test("a", () => {});\n')
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    with pytest.raises(RuntimeError, match="Node.js \\('node'\\) was not found"):
        run_checks(storage, context)


def test_parse_tap_counts():
    """The summary lines are read; missing ones count as 0."""
    output = "ok 1 - a\nnot ok 2 - b\n# tests 2\n# pass 1\n# fail 1\n# cancelled 0\n# duration_ms 3.2\n"
    assert _parse_tap_counts(output) == {"pass": 1, "fail": 1, "cancelled": 0}
    assert _parse_tap_counts("killed before the summary") == {"pass": 0, "fail": 0, "cancelled": 0}


def test_manifest_cannot_switch_the_runner(storage, context):
    project = storage.project_dir(context)
    (project / "package.json").write_text('{"scripts":{"test":"jest"}}')
    write(storage, context, "sample.test.js", TEST_HEADER + 'test("fixed runner", () => assert.ok(true));')
    result = asyncio.run(run_project_checks(storage, context))
    assert result.passed == 1
    assert "node --permission" in result.command


def test_generated_tests_cannot_rewrite_dependency_manifest(storage, context):
    write(storage, context, "sample.test.js", TEST_HEADER + (
        'import fs from "node:fs";\n'
        'test("manifest is read-only", () => assert.throws('
        '() => fs.writeFileSync("package.json", "{}"), {code: "ERR_ACCESS_DENIED"}));'
    ))
    assert asyncio.run(run_project_checks(storage, context)).passed == 1
    assert (storage.project_dir(context) / "package.json").read_text() == '{"type": "module"}\n'


def test_runner_returns_distinct_persisted_red_and_green_results(storage, context):
    write(storage, context, "feature.test.js", TEST_HEADER + (
        'import { enabled } from "./feature.js";\n'
        'test("feature is enabled", () => assert.equal(enabled(), true));\n'
    ))
    write(storage, context, "feature.js", "export const enabled = () => false;")
    red = asyncio.run(run_project_checks(storage, context))
    write(storage, context, "feature.js", "export const enabled = () => true;")
    green = asyncio.run(run_project_checks(storage, context))

    assert red.outcome == "failed" and green.outcome == "passed"
    assert red.id != green.id
    assert storage.list_check_executions(context) == [red, green]


def test_single_file_is_literal_and_requires_a_registered_test(storage, context):
    path = "[a].test.js"
    write(storage, context, "a.test.js", TEST_HEADER + 'test("other", () => {});')
    write(storage, context, path, "// no registered tests")
    result = asyncio.run(run_project_checks(storage, context, test_file=path))
    assert result.test_file == path and result.passed == 0 and result.outcome == "failed"
    for invalid in ("missing.test.js", "../a.test.js", "*.test.js", "playlist.js", ""):
        with pytest.raises(ValueError, match="Unknown project test file"):
            asyncio.run(run_project_checks(storage, context, test_file=invalid))


def test_node_timeout_includes_wait_after_output_closes(storage, context, tmp_path, monkeypatch):
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\nexec 1>&- 2>&-\nexec /bin/sleep 5\n")
    node.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    write(storage, context, "test.test.js", "// test")
    result = asyncio.run(asyncio.wait_for(run_project_checks(storage, context, timeout_seconds=.1), 2))
    assert result.timed_out and result.exit_code is None


# --- DOM test harness viability (orchestration/tdd.py assess) -----------------
# A test that imports app code in Node and asserts on a separate JSDOM
# document can never observe the mounted UI. The check flags only the case it
# can prove, so anything else falls through to model diagnosis.

BAD_PATTERN_TEST = """\
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const path = require('node:path');
test('genre select exists', async () => {
  const dom = new JSDOM('<!doctype html><body><main id="app"></main></body>', { url: 'http://localhost/' });
  const appPath = path.join(__dirname, '..', 'app.js');
  await import(`file://${appPath}`);
  const select = dom.window.document.querySelector('#genre-select');
  assert.ok(select, '#genre-select element should exist');
});
"""

LOADER_TEST = """\
const test = require('node:test');
const assert = require('node:assert/strict');
const { loadApp, closeApp } = require('./helpers/loadApp.js');
test('genre select exists', async () => {
  const loaded = await loadApp({ module: 'app.js' });
  try {
    assert.ok(loaded.document.querySelector('#genre-select'));
  } finally {
    closeApp(loaded);
  }
});
"""


@pytest.fixture
def dom_project(tmp_path):
    """A browser project whose HTML mounts only #app."""
    (tmp_path / "index.html").write_text(
        '<!doctype html><html><body><main id="app"></main>'
        '<script type="module" src="./app.js"></script></body></html>', encoding="utf-8",
    )
    (tmp_path / "app.js").write_text("export {};\n", encoding="utf-8")
    return tmp_path


def test_harness_viability_flags_node_import_with_separate_jsdom(dom_project):
    reason = check_test_harness_viability(
        BAD_PATTERN_TEST, test_path="test/genre.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/genre.test.js"],
    )
    assert reason is not None
    assert "#genre-select" in reason
    assert "test/helpers/loadApp.js" in reason


def test_harness_viability_accepts_loader_based_test(dom_project):
    assert check_test_harness_viability(
        LOADER_TEST, test_path="test/genre.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/genre.test.js", "test/helpers/loadApp.js"],
    ) is None


def test_harness_viability_accepts_global_document_bridging(dom_project):
    source = BAD_PATTERN_TEST.replace(
        "await import(`file://${appPath}`);",
        "globalThis.document = dom.window.document;\n  await import(`file://${appPath}`);",
    )
    assert check_test_harness_viability(
        source, test_path="test/genre.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/genre.test.js"],
    ) is None


def test_harness_viability_accepts_pure_function_test_with_static_dom(dom_project):
    source = """\
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { add } = require('../utils.js');
test('adds', () => {
  assert.equal(add(1, 2), 3);
  const dom = new JSDOM('<main id="app"></main>');
  assert.ok(dom.window.document.querySelector('#app'));
});
"""
    (dom_project / "utils.js").write_text("exports.add = (a, b) => a + b;\n", encoding="utf-8")
    assert check_test_harness_viability(
        source, test_path="test/utils.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/utils.test.js", "utils.js"],
    ) is None


def test_harness_viability_flags_static_import_and_get_element_by_id(dom_project):
    source = """\
import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import '../app.js';
test('genre select exists', () => {
  const dom = new JSDOM('<main id="app"></main>', { url: 'http://localhost/' });
  assert.ok(dom.window.document.getElementById('genre-select'));
});
"""
    reason = check_test_harness_viability(
        source, test_path="test/genre.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/genre.test.js"],
    )
    assert reason is not None
    assert "#genre-select" in reason


def test_harness_viability_ignores_tests_without_jsdom(dom_project):
    assert check_test_harness_viability(
        "const test = require('node:test');\ntest('x', () => {});\n",
        test_path="test/plain.test.js",
        project_dir=dom_project,
        project_files=["index.html", "app.js", "test/plain.test.js"],
    ) is None
