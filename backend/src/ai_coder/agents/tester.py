"""Generate test files against the locked playlist contract."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_coder.agents.file_tools import complete_with_files, summarize_failure
from ai_coder.agents.planner import Contract
from ai_coder.browser_checks import BROWSER_TEST_SUFFIX
from ai_coder.config import Provider
from ai_coder.llm.gateway import LLMGateway

if TYPE_CHECKING:
    from ai_coder.checks import CheckResult

TESTER_INSTRUCTION = """## Role
You are the Tester. Deliver tests for the public interfaces listed in the contract.

## Input
The user message contains the locked contract, any previous testPaths, and an optional check summary.
Use read_file on previous test paths during repairs. If previousDeliveryError is provided, fix that delivery error.

## Output
Use write_file under tests/*.test.mjs for Node tests and tests/*.browser.test.mjs for browser tests.
Cover every criterion that uses an HTML interface with a browser test. Use browser tests for page interactions,
storage across reloads, and downloads. The backend runs them after Coder.
Browser test files use JavaScript with no imports. Register top-level test('[criterion ID] description', async ({ page }) => { ... }).
Each test starts at index.html in a fresh browser context. The runner supplies these Playwright operations:
- page.reload()
- page.locator(selector).click(), .check(), .fill(value), .selectOption(value), .textContent()
- page.locator(selector).evaluateAll((elements, arg) => ..., arg) to read live DOM data, such as an entire option list.
- page.downloadJSON(selector) clicks and returns { filename, value } from the real download.
In browser files, use the supplied assertEqual(actual, expected) for exact comparisons.
For Node tests, import test from node:test and assert from node:assert/strict. Use top-level test() calls and locate interfaces via filePath.
For public functions, import the named export from that file using a path relative to the test file.
Prefix each test name with its criterion ID, for example "[F1.2] returns only the first matching song".
Use concrete inputs and expected values for the normal and edge cases defined by the contract.
Derive expected results from the contract, including constraints shared across criteria.
When finished, return only a JSON object shaped as {"result": {"files": ["tests/playlist.test.mjs"]}}.
List every test file successfully written in this stage. Deliver the complete suite on each pass.
If an expected result is unresolved, return only {"result": {"criterionId": "...", "input": "...", "decisionNeeded": "..."}}.
Give the concrete input and missing product decision. Do not guess.
If the contract defines the expected result but you cannot write an executable test for it, return only
{"result": {"criterionId": "...", "testingBlocker": "..."}}. Explain what prevents writing the test.
"""
TEST_TITLE = re.compile(r"""^[ \t]*test\(\s*['"`]\[([^\]\r\n]+)\][ \t]+\S""", re.MULTILINE)

PLAYWRIGHT_IMPORT = re.compile(
    r"""\b(?:from\s*|import\s*\(?\s*|require\s*\(\s*)['"](?:@playwright/test|playwright(?:-core)?)(?:/[^'"]*)?['"]"""
)
BROWSER_PAGE_CALLBACK = re.compile(
    r"""^[ \t]*test\(\s*(?:"[^"\n]*"|'[^'\n]*'|\x60[^\x60\n]*\x60)\s*,\s*(?:async\s*)?"""
    r"""\(\s*\{[^{}]*\bpage\s*(?=[:,}])[^{}]*\}\s*\)\s*=>""",
    re.MULTILINE,
)

class TestFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(pattern=r"^tests/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.test\.mjs$")
    content: str = Field(
        min_length=1,
        description=(
            "Complete JavaScript source for a Node or browser test file. "
            "Use top-level test('[criterion ID] description', ...) calls."
        ),
    )

    @property
    def is_browser_test(self) -> bool:
        return self.path.endswith(BROWSER_TEST_SUFFIX)


class TestDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[TestFile] = Field(min_length=1)

    def validate_criteria(self, contract: Contract) -> None:
        if len({file.path for file in self.files}) != len(self.files):
            raise ValueError("Tester returned duplicate test file paths.")
        criteria = {criterion.id for criterion in contract.criteria}
        browser_interfaces = contract.browser_interface_ids
        needs_browser = {criterion.id for criterion in contract.criteria if browser_interfaces.intersection(criterion.uses)}
        tested = set()
        browser_tested = set()
        node_files: dict[str, list[str]] = {}
        for file in self.files:
            criterion_ids = set(TEST_TITLE.findall(file.content))
            tested.update(criterion_ids)
            if PLAYWRIGHT_IMPORT.search(file.content) or (
                not file.is_browser_test and BROWSER_PAGE_CALLBACK.search(file.content)
            ):
                raise ValueError(
                    f"Tester delivered browser code in {file.path}. Use a {BROWSER_TEST_SUFFIX} path and "
                    "the supplied page and assertEqual helpers without Playwright imports."
                )
            if file.is_browser_test:
                browser_tested.update(criterion_ids)
            else:
                for criterion_id in criterion_ids:
                    node_files.setdefault(criterion_id, []).append(file.path)

        if tested - criteria:
            raise ValueError("Tester referenced a criterion outside the locked contract.")
        missing = criteria - tested
        if missing:
            raise ValueError(f"Tester did not deliver tests for: {', '.join(sorted(missing))}.")
        missing_browser = needs_browser - browser_tested
        if missing_browser:
            details = ", ".join(
                f"{criterion_id} ({', '.join(node_files[criterion_id])})" for criterion_id in sorted(missing_browser)
            )
            raise ValueError(
                f"Tester put browser criteria in Node test files: {details}. "
                f"Cover these criteria in files ending in {BROWSER_TEST_SUFFIX} so Playwright runs them."
            )


class UnresolvedCriterion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    criterion_id: str = Field(alias="criterionId", min_length=1)
    input: str = Field(min_length=1, description="The concrete input as text or serialized JSON.")
    decision_needed: str = Field(alias="decisionNeeded", min_length=1)


class TestManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[str] = Field(min_length=1)


class TestAuthoringBlocker(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    criterion_id: str = Field(alias="criterionId", min_length=1)
    testing_blocker: str = Field(alias="testingBlocker", min_length=1)


class TestAuthoringError(ValueError):
    def __init__(self, report: TestAuthoringBlocker) -> None:
        self.report = report
        super().__init__(f"Tester could not write an executable test for {report.criterion_id}: {report.testing_blocker}")


class TesterReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: TestManifest | UnresolvedCriterion | TestAuthoringBlocker


class TesterStageError(ValueError):
    def __init__(self, report: UnresolvedCriterion) -> None:
        self.report = report
        super().__init__(
            f"Tester could not determine the expected result for {report.criterion_id}. "
            f"Input: {report.input}. Decision needed: {report.decision_needed}"
        )


class Tester:
    def __init__(self, gateway: LLMGateway, *, provider: Provider):
        self._gateway = gateway
        self._provider = provider

    async def write_tests(
        self, contract: Contract, *, existing_tests: list[TestFile] | None = None,
        implementation_paths: list[str] | None = None, check_result: CheckResult | None = None,
        previous_delivery_error: str | None = None,
    ) -> TestDelivery:
        paths = [file.path for file in existing_tests or []]
        evidence = {"contract": contract.model_dump(by_alias=True), "testPaths": paths,
                    "implementationPaths": implementation_paths or []}
        if previous_delivery_error is not None:
            evidence["previousDeliveryError"] = previous_delivery_error
        if check_result is not None:
            evidence["checkSummary"] = summarize_failure(check_result, paths)
        reply_source, written = await complete_with_files(
            self._gateway, role="tester", provider=self._provider, instruction=TESTER_INSTRUCTION,
            content=json.dumps(evidence, ensure_ascii=False), write_model=TestFile,
            readable={file.path: file.content for file in existing_tests or []} if existing_tests else None,
        )
        try:
            reply = TesterReply.model_validate_json(reply_source).result
        except ValidationError:
            raise ValueError("Tester returned an invalid test delivery.") from None
        if isinstance(reply, (UnresolvedCriterion, TestAuthoringBlocker)):
            if not any(criterion.id == reply.criterion_id for criterion in contract.criteria):
                raise ValueError("Tester referenced a criterion outside the locked contract.")
            if isinstance(reply, UnresolvedCriterion):
                raise TesterStageError(reply)
            raise TestAuthoringError(reply)
        if set(reply.files) != written.keys():
            raise ValueError("Tester must list every successfully written test file.")
        try:
            delivery = TestDelivery(files=[written[path] for path in reply.files])
        except ValidationError:
            raise ValueError("Tester returned an invalid test delivery.") from None
        delivery.validate_criteria(contract)
        return delivery
