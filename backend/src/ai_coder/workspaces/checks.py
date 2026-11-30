# Author: Shih-Yun Huang
# Student ID: 20645816
# Author: Ching Kao
# Student ID: 85768427
"""Run the fixed Node test command with workspace-local permissions."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
from collections.abc import Collection, Sequence
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import BinaryIO

from ai_coder.storage.repository import FileStorage
from ai_coder.models import CheckExecution, RunContext, format_timestamp
from ai_coder.workspaces.browser import TEST_LOADER_PATH
from ai_coder.workspaces.permissions import TEST_FILE_SUFFIX, is_test_file

DEFAULT_TIMEOUT_SECONDS = 60.0

# Keep only the end of the output: the runner prints its summary last, and an
# endless print loop must not fill memory.
MAX_OUTPUT_CHARS = 20_000

TEST_FILE_ARGS = ["--test-reporter=tap"]


IMPORT_SCOPE_CHECK = "Static test import check"
SYNTAX_FAILURE = re.compile(r"^\[runChecks\] Syntax error in (test|implementation) file: ([^\n]+)")
_STATIC_IMPORTS_JS = r"""
const { SourceTextModule } = require('node:vm');
function staticImports(source) {
    try {
        const module = new SourceTextModule(source);
        return module.moduleRequests?.map(request => request.specifier) ?? module.dependencySpecifiers;
    } catch (error) {
        if (error instanceof SyntaxError) return [];
        throw error;
    }
}
"""
_FIND_UNAVAILABLE_IMPORT = _STATIC_IMPORTS_JS + r"""
const { readFileSync } = require('node:fs');
const { fileURLToPath, pathToFileURL } = require('node:url');
const [testFile, unavailableFiles] = process.argv.slice(1);
const unavailable = new Set(JSON.parse(unavailableFiles));
for (const specifier of staticImports(readFileSync(testFile, 'utf8'))) {
    if (!/^(?:\.\.?\/|\/|file:)/.test(specifier)) continue;
    let path;
    try {
        path = fileURLToPath(new URL(specifier, pathToFileURL(testFile)));
    } catch {
        continue;
    }
    if (unavailable.has(path)) {
        console.log(JSON.stringify(path));
        break;
    }
}
"""


async def static_module_references(project: Path, sources: dict[str, str]) -> dict[str, list[str]]:
    """Parse local ESM imports and re-exports in one process without executing modules."""
    if not sources:
        return {}
    script = _STATIC_IMPORTS_JS + """
const { readFileSync } = require('node:fs');
const sources = JSON.parse(readFileSync(0, 'utf8'));
for (const [path, source] of Object.entries(sources)) {
    const local = staticImports(source).filter(ref => ref.startsWith('./') || ref.startsWith('../'));
    if (local.length) console.log(JSON.stringify([path, local]));
}
"""
    with TemporaryFile() as source:
        source.write(json.dumps(sources).encode())
        source.seek(0)
        code, _, output = await _run_command(
            project, ["--experimental-vm-modules", "--no-warnings", "--eval", script],
            timeout_seconds=10, stdin=source, output_limit=200_000,
        )
    if code != 0:
        return {}
    references = {}
    for line in output.splitlines():
        try:
            path, imports = json.loads(line)
            references[path] = imports
        except (TypeError, ValueError):
            continue  # The output bound may have cut the first line.
    return references


async def _unavailable_test_import(project: Path, test_file: str, unavailable: Collection[str]) -> str | None:
    """Parse static ESM imports without linking or executing workspace code."""
    targets = {str(project / path): path for path in unavailable}
    code, _, output = await _run_command(project, [
        "--experimental-vm-modules", "--no-warnings", "--eval", _FIND_UNAVAILABLE_IMPORT,
        "--", test_file, json.dumps(list(targets)),
    ], timeout_seconds=10)
    if code == 0 and output:
        return targets[json.loads(output)]
    return None


# A DOM test can only observe the implementation when the app module runs
# inside the JSDOM document the test asserts on. Importing app code in Node
# and querying a separate JSDOM document mounts nothing, so the tests fail
# no matter how correct the implementation is. That is a harness defect, not
# an implementation defect, and sending it to Coder wastes repair budget.
_JSDOM_PATTERN = re.compile(r"\bjsdom\b")
_LOADER_IMPORT_PATTERN = re.compile(r"""['"][^'"]*helpers/loadApp(?:\.js)?['"]""")
_GLOBAL_DOCUMENT_PATTERN = re.compile(r"global(?:This)?\.(?:document|window)\s*=")
_WINDOW_EVAL_PATTERN = re.compile(r"\.eval\s*\(")
_RUN_SCRIPTS_PATTERN = re.compile(r"runScripts\s*:\s*['\"]dangerously['\"]")
_REQUIRE_PATTERN = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_IMPORT_SPECIFIER_PATTERN = re.compile(r"""import\s+(?:[^'"]+\s+from\s+)?['"]([^'"]+)['"]""")
_DYNAMIC_IMPORT_PATTERN = re.compile(r"""import\(\s*['"`]([^'"`]+)['"`]""")
_QUERY_SELECTOR_PATTERN = re.compile(r"""querySelector(?:All)?\(\s*['"`]([^'"`]+)['"`]""")
_GET_BY_ID_PATTERN = re.compile(r"""getElementById\(\s*['"`]([^'"`]+)['"`]""")
_ID_IN_SELECTOR_PATTERN = re.compile(r"#([\w-]+)")
_HTML_ID_PATTERN = re.compile(r"""\bid\s*=\s*['"]([^'"]+)['"]""")


def _resolve_project_import(test_path: str, specifier: str, project_files: Collection[str]) -> str | None:
    """Resolve a relative import against the test file to a project path, or None."""
    if not specifier.startswith(("./", "../", "/")):
        return None
    files = set(project_files)
    base = (Path(test_path).parent / specifier).as_posix()
    normalized = os.path.normpath(base)
    for candidate in (normalized, f"{normalized}.js", f"{normalized}.mjs", f"{normalized}.cjs", f"{normalized}/index.js"):
        if candidate in files:
            return candidate
    return None


def check_test_harness_viability(
    source: str, *, test_path: str, project_dir: Path, project_files: Collection[str],
) -> str | None:
    """Flag a DOM test whose loading cannot observe the implementation.

    Returns a reason for Tester to fix the harness, or None when the test
    loading looks viable. Deterministic: it only flags the case it can prove
    — a test that creates a JSDOM document, imports project code in Node
    without bridging, and asserts on element ids no project HTML provides.
    Anything else falls through to model diagnosis.
    """
    if not _JSDOM_PATTERN.search(source):
        return None
    if (
        _LOADER_IMPORT_PATTERN.search(source)
        or _GLOBAL_DOCUMENT_PATTERN.search(source)
        or _WINDOW_EVAL_PATTERN.search(source)
        or (_RUN_SCRIPTS_PATTERN.search(source) and "readFileSync" in source and ".html" in source)
    ):
        return None
    specifiers = (
        _REQUIRE_PATTERN.findall(source)
        + _IMPORT_SPECIFIER_PATTERN.findall(source)
        + _DYNAMIC_IMPORT_PATTERN.findall(source)
    )
    project_imports = [
        specifier for specifier in specifiers
        if (resolved := _resolve_project_import(test_path, specifier, project_files)) is not None
        and not is_test_file(resolved) and resolved != TEST_LOADER_PATH
    ]
    if not project_imports and "import(" not in source:
        return None
    queried_ids = {
        element_id
        for selector in _QUERY_SELECTOR_PATTERN.findall(source)
        for element_id in _ID_IN_SELECTOR_PATTERN.findall(selector)
    } | set(_GET_BY_ID_PATTERN.findall(source))
    if not queried_ids:
        return None
    html_ids = set()
    for path in project_files:
        if not path.lower().endswith((".html", ".htm")):
            continue
        try:
            html_ids |= set(_HTML_ID_PATTERN.findall((project_dir / path).read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    missing = sorted(queried_ids - html_ids)
    if not missing:
        return None
    imported = project_imports[0] if project_imports else "a project module via a dynamic import"
    return (
        f"The test imports {imported} in Node but asserts on #{missing[0]} in a separate "
        "JSDOM document without installing that document as the global document or loading the "
        "app through test/helpers/loadApp.js. A Node import can never mount UI into the JSDOM "
        "document, so these tests cannot pass even with a correct implementation. Load the app "
        "through test/helpers/loadApp.js or set the JSDOM document as the global document before "
        "importing the app module."
    )


async def run_checks(
    storage: FileStorage,
    context: RunContext,
    *,
    test_file: str | None = None,
    implementation_files: Sequence[str] = (),
    unavailable_imports: Collection[str] = (),
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> CheckExecution:
    """Run one existing workspace test file, or the project suite when omitted."""
    files = storage.list_project_files(context)
    test_paths = {file.path for file in files if is_test_file(file.path)}
    if test_file is not None and test_file not in test_paths:
        raise ValueError(f"Unknown project test file: {test_file}")
    if not test_paths:
        raise ValueError(f"No test files (*{TEST_FILE_SUFFIX}) exist yet.")
    project = storage.project_dir(context).resolve()
    started_at = _now()
    if test_file and unavailable_imports:
        target = await _unavailable_test_import(project, test_file, unavailable_imports)
        if target:
            return storage.append_check_execution(
                context, command=IMPORT_SCOPE_CHECK, test_file=test_file,
                exit_code=0, timed_out=False, passed=0, failed=0, started_at=started_at,
                log=f"{test_file} imports {target}, which is assigned to a later feature. "
                    "Keep this test focused on the current feature and its available dependencies.",
            )
    paths = sorted(test_paths) if test_file is None else [test_file]
    deadline = monotonic() + timeout_seconds
    remaining = timeout_seconds
    log = OutputTail(MAX_OUTPUT_CHARS)
    first_failure = ""
    passed = failed = 0
    exit_code, timed_out = 0, False
    for path in paths:
        if remaining <= 0:
            exit_code, timed_out = None, True
            first_failure = f"not ok - {path}: Suite timed out before this file ran."
            break
        code, timed_out, output = await _run_command(project, [*TEST_FILE_ARGS, f"./{path}"], remaining)
        if code not in (0, None) and "SyntaxError" in output:
            candidates = {path, *implementation_files}
            sources = [
                file for file in files if file.path in candidates
                or str(project / file.path) in output or (project / file.path).as_uri() in output
            ]
            lint_budget = 10 if test_file is not None else min(10, deadline - monotonic())
            if lint_budget > 0:
                diagnostic = await _syntax_diagnostic(project, sources, output, lint_budget)
                if diagnostic:
                    output = diagnostic + "\n" + output[-(MAX_OUTPUT_CHARS - len(diagnostic) - 1):]
        counts = _parse_tap_counts(output)
        file_passed = counts["pass"]
        file_failed = counts["fail"] + counts["cancelled"]
        if code not in (0, None) and file_passed == file_failed == 0:
            file_failed = 1
        if test_file is None and code == 0 and file_passed == file_failed == 0:
            code, file_failed = 1, 1
            output += f"\n[runChecks] No test passed in {path}."
        passed += file_passed
        failed += file_failed
        if test_file is None:
            log.add(f"\n[runChecks] {path}\n")
            if timed_out or (not first_failure and (code != 0 or file_failed)):
                first_failure = _suite_file_failure(path, code, timed_out, output)
        log.add(output)
        if code is None:
            exit_code = None
            break
        exit_code = exit_code or code
        remaining = deadline - monotonic()

    args = [*TEST_FILE_ARGS, f"./{test_file or '<test-file>'}"]
    command = "node --permission --allow-fs-read=<project> " + shlex.join(args)
    if test_file is None:
        command += " (one process per test file)"
    output = log.text()
    if first_failure:
        output = first_failure + "\n" + output[-(MAX_OUTPUT_CHARS - len(first_failure) - 1):]
    return storage.append_check_execution(
        context,
        command=command,
        test_file=test_file,
        exit_code=exit_code,
        timed_out=timed_out,
        passed=passed,
        failed=failed,
        log=output,
        started_at=started_at,
        finished_at=_now(),
    )


def _suite_file_failure(path: str, code: int | None, timed_out: bool, output: str) -> str:
    if timed_out:
        reason = "Test execution timed out."
    elif code is None:
        reason = output.strip()
    elif diagnostic := SYNTAX_FAILURE.match(output):
        reason = diagnostic[0]
    else:
        reason = next((line for line in output.splitlines() if line.startswith("not ok ")), "")
        reason = reason or next((line for line in reversed(output.splitlines()) if line.strip()), "Node test failed.")
    return f"not ok - {path}: {reason}"[:500]


async def _syntax_diagnostic(project: Path, files, runner_log: str, timeout_seconds: float) -> str:
    """Attribute parser failures to tests or implementation without executing code."""
    try:
        async with asyncio.timeout(timeout_seconds):
            for file in files:
                path = project / file.path
                if path.suffix not in {".js", ".cjs", ".mjs"} or path.is_symlink():
                    continue
                code, output = await _check_javascript(project, path, runner_log)
                if code and "SyntaxError" in output:
                    owner = "test" if is_test_file(file.path) else "implementation"
                    return f"[runChecks] Syntax error in {owner} file: {file.path}\n{output[-2000:]}"
    except (TimeoutError, OSError):
        pass  # Preserve the original runner failure if attribution is unavailable.
    return ""


async def _check_javascript(project: Path, path: Path, runner_log: str) -> tuple[int | None, str]:
    # Node can load typeless .js as ESM even when its file-based --check misses
    # a syntax error. The scoped runner prints the module's source location.
    reported_module = path.suffix == ".js" and re.search(
        rf"^(?:# )?{re.escape(path.as_uri())}:\d+\b", runner_log, re.MULTILINE,
    )
    if not reported_module:
        code, _, output = await _run_command(project, ["--check", str(path)], 10)
        if code != 0 or path.suffix != ".js" or "compileSourceTextModule" not in runner_log:
            return code, output

    with path.open("rb") as source:
        code, _, output = await _run_command(project, ["--input-type=module", "--check"], 10, stdin=source)
        if code and not reported_module:
            # Some loader diagnostics give a compiler frame without the source.
            # Exclude valid CommonJS files before attributing the ESM error.
            source.seek(0)
            cjs, _, _ = await _run_command(project, ["--input-type=commonjs", "--check"], 10, stdin=source)
            if cjs in (0, None):
                return cjs, ""
    return code, output


async def _run_command(
    project: Path, args: list[str], timeout_seconds: float, *, stdin: BinaryIO | None = None,
    output_limit: int = MAX_OUTPUT_CHARS,
) -> tuple[int | None, bool, str]:
    """Run the fixed Node command in `project`.

    Returns (exit code, timed out, output tail). The exit code is None when
    the timeout killed the process.
    """
    command = [
        "node",
        "--permission",
        f"--allow-fs-read={project}",
    ]
    environment = {"PATH": os.environ.get("PATH", "")}
    command.extend(args)
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=project,
            env=environment,
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,  # one combined log
        )
    except FileNotFoundError:
        return None, False, "Node.js ('node') was not found on PATH. Install Node.js 22.13 or later."

    tail = OutputTail(output_limit)
    timed_out = False
    try:
        async with asyncio.timeout(timeout_seconds):
            await tail.collect(process.stdout)
            exit_code = await process.wait()
    except asyncio.TimeoutError:
        timed_out = True
        exit_code = None
        tail.add(f"\n[runChecks] Stopped: the tests ran longer than {timeout_seconds:g} seconds.\n")
    finally:
        # Also runs when the agent itself is cancelled: never leave node running.
        if process.returncode is None:
            process.kill()
            await process.wait()
    return exit_code, timed_out, tail.text()


class OutputTail:
    """Keeps the last `limit` characters of a process's output."""

    def __init__(self, limit: int) -> None:
        """Start with an empty buffer that holds at most `limit` characters."""
        self.limit = limit
        self._text = ""

    def add(self, chunk: str) -> None:
        """Append `chunk`, dropping the oldest text beyond the limit."""
        self._text = (self._text + chunk)[-self.limit :]

    async def collect(self, stream: asyncio.StreamReader) -> None:
        """Read `stream` until it closes. What was read stays available on timeout."""
        while chunk := await stream.read(4096):
            self.add(chunk.decode("utf-8", errors="replace"))

    def text(self) -> str:
        """The collected output."""
        return self._text


_SUMMARY_LINE = re.compile(r"^# (pass|fail|cancelled) (\d+)\s*$", re.MULTILINE)


def _parse_tap_counts(output: str) -> dict[str, int]:
    """Read the "# pass/fail/cancelled N" summary lines of TAP output.

    Counts that are missing (for example, the process was killed before the
    summary) are 0; the exit code and timeout still mark such a run as failed.
    """
    counts = {"pass": 0, "fail": 0, "cancelled": 0}
    for name, value in _SUMMARY_LINE.findall(output):
        counts[name] = int(value)  # the last summary wins
    return counts


def _now() -> str:
    """The current time in the timestamp format used by the run files."""
    return format_timestamp(datetime.now(timezone.utc))
