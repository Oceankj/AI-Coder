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

from ai_coder.storage.repository import FileStorage
from ai_coder.models import CheckExecution, RunContext, format_timestamp
from ai_coder.workspaces.permissions import TEST_FILE_SUFFIX, is_test_file

DEFAULT_TIMEOUT_SECONDS = 60.0

# Keep only the end of the output: the runner prints its summary last, and an
# endless print loop must not fill memory.
MAX_OUTPUT_CHARS = 20_000

# The suite uses Node's test discovery. A single file is a literal entry point:
# node:test emits TAP when it registers tests, and an empty file earns zero passes.
SUITE_ARGS = ["--test", "--test-isolation=none", "--test-reporter=tap", f"**/*{TEST_FILE_SUFFIX}"]


IMPORT_SCOPE_CHECK = "Static test import check"
_FIND_UNAVAILABLE_IMPORT = r"""
const { readFileSync } = require('node:fs');
const { SourceTextModule } = require('node:vm');
const { fileURLToPath, pathToFileURL } = require('node:url');
const [testFile, unavailableFiles] = process.argv.slice(1);
const unavailable = new Set(JSON.parse(unavailableFiles));
const source = readFileSync(testFile, 'utf8');
let parsed;
try {
    parsed = new SourceTextModule(source);
} catch (error) {
    // The normal runner reports invalid JavaScript and supports CommonJS.
    if (error instanceof SyntaxError) process.exit(0);
    throw error;
}
const imports = parsed.moduleRequests?.map(request => request.specifier) ?? parsed.dependencySpecifiers;
for (const specifier of imports) {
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
    args = SUITE_ARGS if test_file is None else ["--test-reporter=tap", f"./{test_file}"]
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
    exit_code, timed_out, output = await _run_command(project, args, timeout_seconds)
    if exit_code not in (0, None) and "SyntaxError" in output:
        if test_file is not None:
            # Node may report the importing test without naming the broken module.
            candidates = {test_file, *implementation_files}
            files = [file for file in files if file.path in candidates or str(project / file.path) in output]
        diagnostic = await _syntax_diagnostic(project, files)
        if diagnostic:
            output = diagnostic + "\n" + output[-(MAX_OUTPUT_CHARS - len(diagnostic) - 1):]
    counts = _parse_tap_counts(output)
    if exit_code not in (0, None) and counts["pass"] == counts["fail"] == 0:
        # A suite can fail during setup before any test is counted by Node or Jest.
        counts["fail"] = 1
    return storage.append_check_execution(
        context,
        command="node --permission --allow-fs-read=<project> " + shlex.join(args),
        test_file=test_file,
        exit_code=exit_code,
        timed_out=timed_out,
        passed=counts["pass"],
        failed=counts["fail"] + counts["cancelled"],
        log=output,
        started_at=started_at,
        finished_at=_now(),
    )


async def _syntax_diagnostic(project: Path, files) -> str:
    """Attribute parser failures to tests or implementation without executing code."""
    try:
        async with asyncio.timeout(10):
            for file in files:
                path = project / file.path
                if path.suffix not in {".js", ".cjs", ".mjs"} or path.is_symlink():
                    continue
                process = await asyncio.create_subprocess_exec(
                    "node", "--permission", f"--allow-fs-read={project}", "--check", str(path),
                    cwd=project, env={"PATH": os.environ.get("PATH", "")},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    tail = OutputTail(2000)
                    await tail.collect(process.stdout)
                    code = await process.wait()
                    if code and "SyntaxError" in tail.text():
                        owner = "test" if is_test_file(file.path) else "implementation"
                        return f"[runChecks] Syntax error in {owner} file: {file.path}\n{tail.text()}"
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
    except (TimeoutError, OSError):
        pass  # Preserve the original runner failure if attribution is unavailable.
    return ""


async def _run_command(project: Path, args: list[str], timeout_seconds: float) -> tuple[int | None, bool, str]:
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
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,  # one combined log
        )
    except FileNotFoundError:
        return None, False, "Node.js ('node') was not found on PATH. Install Node.js 22.13 or later."

    tail = OutputTail(MAX_OUTPUT_CHARS)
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
