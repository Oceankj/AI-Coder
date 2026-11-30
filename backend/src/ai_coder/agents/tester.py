# Author: Ching Kao
# Student ID: 85768427
"""Black-box test authorship and read-only diagnosis of runner evidence."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ai_coder.agents.tools import FileContent, has_omitted_file_context
from ai_coder.models import AgentRole
from ai_coder.structured_types import NonBlankText


class Decision(StrEnum):
    EXPECTED_FAILURE = "expected_failure"
    ALREADY_PASSING = "already_passing"
    IMPLEMENTATION_DEFECT = "implementation_defect"
    TEST_INVALID = "test_invalid"
    HARNESS_DEFECT = "harness_defect"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: Decision
    reason: NonBlankText


class RedAssessment(Assessment):
    decision: Literal[Decision.EXPECTED_FAILURE, Decision.ALREADY_PASSING,
                      Decision.TEST_INVALID, Decision.HARNESS_DEFECT, Decision.BLOCKED, Decision.UNKNOWN]


class GreenAssessment(Assessment):
    decision: Literal[Decision.IMPLEMENTATION_DEFECT, Decision.TEST_INVALID, Decision.HARNESS_DEFECT, Decision.BLOCKED, Decision.UNKNOWN]


class Tester:
    SYSTEM_PROMPT = (
        "You are the Tester. Write black-box tests and diagnose failures using recorded evidence."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def write_cases(self, task, *, apply_output, task_record=None):
        can_read_omissions = has_omitted_file_context(task)
        browser = (
            " For DOM tests, load the app through test/helpers/loadApp.js "
            "(require it relative to the test file; the workflow provisions it): "
            "it installs the JSDOM document as the global document before importing "
            "the app module, waits for the app to mount, and returns "
            "{dom, window, document, app} plus closeApp to restore globals. "
            "Never import app modules in Node and assert on a separate JSDOM "
            "document — a Node import can never mount UI into that document. "
            "Use jsdom and the planned initializer and selectors. Use an explicit origin "
            "for localStorage. Reset the module between independent tests and restore storage for a reload test. "
            "Register cleanup before assertions to close windows and restore globals. Leave layout and download checks to a real browser."
            if task.get("testPackages", {}).get("jsdom") else ""
        )
        await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task,
            instructions="Tester author. Return the complete content of target.path using node:test and node:assert/strict. "
            "Test the current feature's criteria and preserve valid existing cases. Use feature.publicInterface when provided. "
            "The workflow checks browserChecks separately. Use Node tests for the remaining behavior. "
            "Do not use laterImplementationFiles, including via dynamic import or require. "
            "Register each case in this test file unconditionally. Trigger the behavior under test and "
            "fail if its handler is missing. Use approvedPackages or testPackages for dependencies."
            + browser + (" Use readFile only for essential files marked omitted." if can_read_omissions else ""),
            stage="Tester author", use_file_tools=can_read_omissions,
            schema=FileContent, apply_output=apply_output, task_record=task_record,
        )

    async def assess_execution(self, task, phase, *, task_record=None):
        red = phase == "Red"
        prompt = (
            f"Tester diagnosis ({phase}). Compare runner evidence to this feature's criteria. "
            "Report test_invalid for faulty tests, incomplete setup, or tests that rely on laterImplementationFiles. "
            "Report harness_defect when the failure comes from the test's loading or setup rather than the "
            "implementation — for example, the test imports app code in Node but asserts on a separate JSDOM "
            "document; name the loading mechanism and which realm (Node or JSDOM) runs the import. "
            "Report blocked when the runner cannot support the behavior or the user must clarify. "
            "Report unknown when evidence is insufficient for a diagnosis. "
            + (
                "Report expected_failure for missing current-feature behavior, even when a module or export is absent. "
                "Report already_passing when coverage is adequate and all tests pass."
                if red
                else "Report implementation_defect only when the implementation itself is wrong or incomplete."
            )
        )
        response = await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task, instructions=prompt, stage=f"Tester diagnosis ({phase})",
            schema=RedAssessment if red else GreenAssessment, task_record=task_record,
        )
        return response.output
