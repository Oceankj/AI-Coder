# Author: Pete Chen
"""Deterministic contract checks: declared exports, undeclared calls, DOM harness rules.

missing_exports runs the real Node parser on small projects; nothing is executed.
"""
import asyncio
import shutil

import pytest

from ai_coder.workspaces.contract_checks import harness_violations, missing_exports, undeclared_calls

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


def project_with(tmp_path, files):
    for path, source in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    return tmp_path


def exported(module, *names):
    return [{"module": module, "name": name, "signature": "()"} for name in names]


@needs_node
def test_reports_declared_names_an_es_module_does_not_export(tmp_path):
    project = project_with(tmp_path, {
        "app.js": "export function init(mount) {}\nexport const mixPlaylist = () => [];\n",
    })
    result = asyncio.run(missing_exports(project, exported("app.js", "init", "mixPlaylist", "generatePlaylist")))
    assert result == ["app.js: generatePlaylist"]


@needs_node
def test_follows_local_re_exports_without_running_code(tmp_path):
    project = project_with(tmp_path, {
        "app.js": "export * from './src/mixer.js';\nexport { save as savePlaylist } from './src/store.js';\n"
                  "throw new Error('must not run');\n",
        "src/mixer.js": "import { helper } from './util.js';\nexport function generatePlaylist() { return helper(); }\n",
        "src/util.js": "export const helper = () => [];\n",
        "src/store.js": "document.body.innerHTML = '';\nexport function save() {}\n",
    })
    names = exported("app.js", "generatePlaylist", "savePlaylist")
    assert asyncio.run(missing_exports(project, names)) == []
    assert asyncio.run(missing_exports(project, exported("app.js", "loadPlaylist"))) == ["app.js: loadPlaylist"]


@needs_node
@pytest.mark.parametrize("files", [
    {"add.cjs": "exports.add = (a, b) => a + b;\n"},  # CommonJS by extension
    {"add.js": "module.exports = { add: (a, b) => a + b };\n"},  # CommonJS: empty ES namespace
    {"add.js": "import { JSDOM } from 'jsdom';\nexport const other = 1;\n"},  # npm import cannot be linked
    {"add.js": "export const = ;\n"},  # syntax error
    {},  # file not written yet
])
def test_gives_no_answer_when_the_module_cannot_be_judged(tmp_path, files):
    project = project_with(tmp_path, files)
    module = next(iter(files), "add.js")
    assert asyncio.run(missing_exports(project, exported(module, "add"))) == []


def test_undeclared_calls_come_from_runner_messages():
    log = (
        "SyntaxError: The requested module './app.js' does not provide an export named 'mixSongs'\n"
        "TypeError: loaded.app.buildPlaylist is not a function\n"
        "TypeError: loaded.app.generatePlaylist is not a function\n"
        "TypeError: button.click is not a function\n"
    )
    assert undeclared_calls(log, exported("app.js", "generatePlaylist")) == ["buildPlaylist", "mixSongs"]


def test_harness_violations_list_each_broken_loader_rule():
    source = (
        "import test from 'node:test';\n"
        "const url = import.meta.url;\n"
        "global.Event = class {};\n"
        "global.localStorage.clear();\n"
        "global.navigator = {};\n"
        "closeApp();\n"
    )
    assert len(harness_violations(source)) == 6


def test_a_test_following_the_loader_contract_has_no_violations():
    source = (
        "const test = require('node:test');\n"
        "const assert = require('node:assert/strict');\n"
        "const { loadApp, closeApp } = require('./helpers/loadApp.js');\n"
        "test('mixes', async () => {\n"
        "  const loaded = await loadApp();\n"
        "  try {\n"
        "    loaded.document.querySelector('#mix').dispatchEvent(new loaded.window.Event('click'));\n"
        "    const later = await import('./fixtures.js');\n"
        "  } finally { closeApp(loaded); }\n"
        "});\n"
    )
    assert harness_violations(source) == []
