# Author: Ching Kao
# Student ID: 85768427
"""Black-box test authorship and read-only diagnosis of runner evidence."""

from enum import StrEnum

from pydantic import BaseModel, Field

from ai_coder.agents.tools import FileContent, request_package
from ai_coder.models import AgentRole


class Decision(StrEnum):
    EXPECTED_FAILURE = "expected_failure"
    ALREADY_PASSING = "already_passing"
    IMPLEMENTATION_DEFECT = "implementation_defect"
    TEST_INVALID = "test_invalid"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class Assessment(BaseModel):
    decision: Decision
    reason: str = Field(min_length=1)


class Tester:
    SYSTEM_PROMPT = (
        "You are the Tester. Verify observable behavior against the spec and acceptance criteria. "
        "Own black-box tests and evidence-based diagnosis. Leave implementation changes to the Coder. "
        "Follow the task instructions and return the requested output format."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def write_cases(self, task, *, apply_output, task_record=None):
        await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task,
            instructions="Tester author. Return the complete content of the designated black-box test file. "
            "Preserve existing cases that still match the spec. Use the supplied related tests and public interfaces. "
            "A target with null content is a new file. Generate it directly. "
            "Use readFile only if essential test context is missing or marked omitted. "
            "Register each case in this test file unconditionally. Do not guard test registration "
            "on an import or variable initialized inside another test; imports may fail in Red, but all "
            "intended tests must still be registered and run in Green. "
            "Make each test trigger the behavior it asserts. Never conditionally skip a click or event "
            "because a handler is absent; assert the handler exists or dispatch the event and fail if it does not work. "
            "Do not invent DOM selectors or storage keys absent from the spec; define a consistent public "
            "interface in the tests that Coder can implement, and avoid module cache leaking between tests. "
            "For independent DOM tests import a fresh module instance or explicitly reset its state. "
            "A reload test must preserve storage from the first page, restore it into the new page at the "
            "same origin, and load a fresh module; do not clear the data being tested. "
            "Register cleanup with t.after or afterEach before assertions so failed tests also restore globals. "
            "Use node:test and node:assert/strict. Node has no browser DOM by default. "
            "Use Node built-ins or approved packages "
            "declared in the workspace package.json. Use planned implementation paths and public interfaces. "
            "For browser behavior, use an approved installed DOM package when available or provide "
            "every DOM API the code calls in your test setup. "
            "Restore any globals you replace. Use requestPackage if an essential capability requires an extra npm dependency. "
            "Correct a test only for an identified defect or revised spec.",
            stage="Tester author",
            tools=[request_package], use_file_tools=True, schema=FileContent, apply_output=apply_output, task_record=task_record,
        )

    async def assess_execution(self, task, phase, *, task_record=None):
        red = phase == "Red"
        prompt = (
            f"Tester diagnosis ({phase}). Compare this exact execution against the feature criteria. "
            "Report test_invalid for faulty or inadequate tests, including incomplete DOM mocks or "
            "test setup that fails before assertions. Report blocked only when the runner cannot "
            "support the required behavior or requirements need user input. "
            + (
                "Report expected_failure when the required implementation is not written yet, "
                "including MODULE_NOT_FOUND for the implementation path named in the spec, even if import fails before assertions; "
                "already_passing only when covered and all tests pass."
                if red
                else "Report implementation_defect when required implementation files are missing, "
                     "incomplete, or produce incorrect behavior. Missing implementation is not blocked."
            )
        )
        response = await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task, instructions=prompt, stage=f"Tester diagnosis ({phase})",
            schema=Assessment, task_record=task_record,
        )
        return response.output
