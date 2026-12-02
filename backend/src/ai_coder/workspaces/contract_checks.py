# Author: Pete Chen
"""Deterministic checks of tests and implementation against the feature contract.

Planner declares the functions each feature exposes in `exports`
([{module, name, signature}]). When a Red or Green check fails, the workflow
uses these checks before asking the Tester for a model diagnosis:

- `missing_exports`: a declared module parses as an ES module but does not
  export a declared name -> the implementation must change (Coder).
- `undeclared_calls`: the runner says a test called a name through the app
  or an ES module import that is not declared -> the test must change (Tester).
- `harness_violations`: a DOM test breaks the fixed loader rules from the
  Tester prompt -> the test must change (Tester).

Each check answers only when the evidence is unambiguous. Anything else
returns nothing and the failure goes to the normal Tester diagnosis.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

from ai_coder.workspaces.checks import _run_command

# Reads export names from the module graph without evaluating any module:
# `link()` resolves local imports and re-exports, and Reflect.ownKeys lists the
# namespace's names without reading their (still uninitialized) values.
_EXPORT_NAMES_JS = r"""
const { SourceTextModule } = require('node:vm');
const { readFileSync, existsSync } = require('node:fs');
const { fileURLToPath, pathToFileURL } = require('node:url');
const modules = new Map();
function load(path) {
    if (!modules.has(path)) {
        modules.set(path, new SourceTextModule(readFileSync(path, 'utf8'), { identifier: pathToFileURL(path).href }));
    }
    return modules.get(path);
}
async function linker(specifier, referencing) {
    if (/^(?:\.\.?\/|\/|file:)/.test(specifier)) {
        const path = fileURLToPath(new URL(specifier, referencing.identifier));
        if (existsSync(path)) return load(path);
    }
    throw new Error('unresolved import');
}
(async () => {
    for (const path of JSON.parse(process.argv[1])) {
        try {
            const module = load(path);
            await module.link(linker);
            console.log(JSON.stringify([path, Reflect.ownKeys(module.namespace).filter(key => typeof key === 'string')]));
        } catch {
            console.log(JSON.stringify([path, null]));
        }
    }
})();
"""

_IDENTIFIER = r"[A-Za-z_$][\w$]*"
# Runner messages that name what a test tried to call:
# - ESM: "The requested module './app.js' does not provide an export named 'x'"
# - loadApp convention: "loaded.app.x is not a function"
_CALLED_NAME = re.compile(
    rf"does not provide an export named '({_IDENTIFIER})'|\bapp\.({_IDENTIFIER}) is not a function"
)

# Rules the Tester prompt states for DOM tests that use test/helpers/loadApp.js.
_HARNESS_RULES = (
    (re.compile(r"\bimport\.meta\b"), "uses import.meta"),
    (re.compile(r"^\s*import\s+(?![\s(])", re.M),
     "uses a static import; require node:test, node:assert/strict and ./helpers/loadApp.js"),
    (re.compile(r"\bglobal(?:This)?\.Event\b"), "uses global.Event instead of loaded.window.Event"),
    (re.compile(r"\bglobal(?:This)?\.localStorage\b"),
     "uses global.localStorage instead of loaded.window.localStorage"),
    (re.compile(r"\bglobal(?:This)?\.navigator\s*="), "assigns global.navigator"),
    (re.compile(r"\bcloseApp\(\s*\)"), "calls closeApp() without the loaded object"),
)


async def missing_exports(project: Path, exports: Iterable[dict]) -> list[str]:
    """Return "module: name" for each declared export its existing ES module lacks.

    Skipped (no answer) for missing files, .cjs files, modules that cannot be
    linked from project files, and modules with no exports at all, since
    CommonJS code also parses as a module with an empty namespace.
    """
    wanted: dict[str, list[str]] = {}
    for item in exports:
        path = item["module"]
        if not path.endswith(".cjs") and (project / path).is_file():
            wanted.setdefault(path, []).append(item["name"])
    if not wanted:
        return []
    absolute = {str((project / path).resolve()): path for path in wanted}
    code, _, output = await _run_command(project, [
        "--experimental-vm-modules", "--no-warnings", "--eval", _EXPORT_NAMES_JS, "--",
        json.dumps(list(absolute)),
    ], timeout_seconds=10)
    if code != 0:
        return []
    missing = []
    for line in output.splitlines():
        try:
            path, names = json.loads(line)
        except (TypeError, ValueError):
            continue
        if path not in absolute or not names:
            continue
        module = absolute[path]
        missing.extend(f"{module}: {name}" for name in wanted[module] if name not in names)
    return missing


def undeclared_calls(log: str, exports: Iterable[dict]) -> list[str]:
    """Names the runner says a test called that the feature does not declare."""
    declared = {item["name"] for item in exports}
    called = {first or second for first, second in _CALLED_NAME.findall(log)}
    return sorted(called - declared)


def harness_violations(source: str) -> list[str]:
    """Loader rules a DOM test file breaks, in rule order."""
    return [message for pattern, message in _HARNESS_RULES if pattern.search(source)]
