"""Run the locked tests against a delivered implementation."""

import asyncio
import re
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ai_coder.agents.coder import ImplementationFile
from ai_coder.agents.tester import TestFile
from ai_coder.browser_checks import BrowserCheckResult, run_browser_tests

MAX_OUTPUT_BYTES = 20_000
SUMMARY_LINE = re.compile(r"^# (pass|fail|cancelled) (\d+)\s*$", re.MULTILINE)
ERROR_CODE = re.compile(r"^[ \t]+code: ['\"]([A-Z][A-Z_0-9]+)['\"]\s*$", re.MULTILINE)


class CheckResult(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: str = Field(default_factory=lambda: uuid4().hex)
    outcome: Literal["passed", "failed", "not_run"]
    command: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    timed_out: bool = False
    passed: int | None = None
    failed: int | None = None
    cancelled: int | None = None
    failure_codes: list[str] = Field(default_factory=list)
    reason: str | None = None
    log: str = ""
    browser_checks: list[BrowserCheckResult] = Field(default_factory=list, exclude_if=lambda results: not results)


async def check(
    tests: list[TestFile], implementation: list[ImplementationFile], *, timeout_seconds: float = 60.0,
) -> CheckResult:
    if not tests:
        return CheckResult(outcome="not_run", reason="Tester delivered no tests.")
    browser_tests = [file for file in tests if file.is_browser_test]
    node_tests = [file for file in tests if not file.is_browser_test]
    node = which("node") if node_tests else None
    if node_tests and node is None:
        return CheckResult(outcome="not_run", reason="Node.js ('node') was not found on PATH.")

    with TemporaryDirectory(prefix="ai-coder-check-") as directory:
        project = Path(directory).resolve() / "project"
        try:
            for file in [*node_tests, *implementation]:
                path = project / file.path
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(file.content)
        except OSError as error:
            return CheckResult(outcome="not_run", reason=f"Could not stage project files: {error.strerror}.")

        result = None
        if node:
            command = [
                node,
                "--permission", f"--allow-fs-read={project}",
                "--test", "--experimental-test-isolation=none", "--test-reporter=tap",
                *(file.path for file in node_tests),
            ]
            result = await _run_node(command, project, timeout_seconds)
        if browser_tests:
            # The preview serves implementation files only.
            for file in node_tests:
                (project / file.path).unlink()
            browser = await run_browser_tests(project, browser_tests, timeout_seconds)
            return _with_browser_results(result, browser)
        assert result is not None
        return result


def _with_browser_results(node: CheckResult | None, browser: list[BrowserCheckResult]) -> CheckResult:
    result = node or CheckResult(outcome="passed")
    outcome = result.outcome
    reason = result.reason
    unavailable = next((test for test in browser if test.outcome == "not_run"), None)
    failed = [test.criterion_id or test.path for test in browser if test.outcome == "failed"]
    if unavailable:
        outcome, reason = "not_run", unavailable.reason
    elif failed and outcome == "passed":
        outcome, reason = "failed", f"Browser tests failed: {', '.join(failed)}."
    return result.model_copy(update={
        "outcome": outcome, "reason": reason, "browser_checks": browser,
        "passed": (result.passed or 0) + sum(test.outcome == "passed" for test in browser),
        "failed": (result.failed or 0) + len(failed),
    })


async def _run_node(command: list[str], project: Path, timeout_seconds: float) -> CheckResult:
    try:
        process = await asyncio.create_subprocess_exec(
            *command, cwd=project, env={}, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as error:
        return CheckResult(outcome="not_run", command=command, reason=f"Could not start Node.js: {error.strerror}.")

    tail = bytearray()
    timed_out = False
    exit_code = None
    try:
        async with asyncio.timeout(timeout_seconds):
            while chunk := await process.stdout.read(4096):
                tail.extend(chunk)
                del tail[:-MAX_OUTPUT_BYTES]
            exit_code = await process.wait()
    except TimeoutError:
        timed_out = True
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()

    log = tail.decode("utf-8", errors="replace")
    counts = {name: int(value) for name, value in SUMMARY_LINE.findall(log)}
    codes = sorted(set(ERROR_CODE.findall(log)))
    reason = None
    if timed_out:
        reason = f"Tests exceeded the {timeout_seconds:g}-second timeout."
    elif exit_code != 0:
        reason = ", ".join(codes) or f"Node exited with code {exit_code}; see the test log."
    elif not counts.get("pass"):
        reason = "Node did not report any passing tests."
    return CheckResult(
        outcome="passed" if reason is None else "failed",
        command=command, exit_code=exit_code, timed_out=timed_out,
        passed=counts.get("pass"), failed=counts.get("fail"), cancelled=counts.get("cancelled"),
        failure_codes=codes, reason=reason, log=log,
    )
