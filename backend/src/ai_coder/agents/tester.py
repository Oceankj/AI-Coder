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
            " For DOM tests, use the provisioned CommonJS helper at test/helpers/loadApp.js exactly as follows: "
            "const { loadApp, closeApp, reloadApp } = require('./helpers/loadApp.js'); "
            "const loaded = await loadApp(); try { /* assertions on loaded.document */ } "
            "finally { closeApp(loaded); }. Do not default-import the helper, destructure closeApp "
            "from the loaded result, or assign to global.navigator. "
            "Always pass the entire loaded object to closeApp, never { window } or no argument. "
            "it installs the JSDOM document as the global document before importing "
            "the app module, waits for the app to mount, and returns "
            "{dom, window, document, app} plus closeApp to restore globals. "
            "If the public initializer accepts a document or mount element, pass the JSDOM "
            "document or its element directly and assert on that same document. "
            "Use node:test and node:assert/strict; require both from a CommonJS .test.js file. "
            "Never use import.meta, static import, or manual module-cache reset code in this test; "
            "the loader handles fresh app imports for each call. "
            "Use loaded.window.Event for DOM events, never global.Event. "
            "ES module namespace exports cannot be monkey-patched to spy on a click handler; "
            "assert observable effects instead. Use loaded.window.localStorage, not global.localStorage. "
            "Each loadApp call has fresh storage. For persistence across a reload, call "
            "const reloaded = await reloadApp(loaded), which closes the old page and copies its storage; "
            "then closeApp(reloaded) in finally. Do not close the old page again. "
            "For the browser starter, init(mount) renders the page and returns no public API. "
            "Call public functions as named exports on loaded.app, such as loaded.app.generatePlaylist(...); "
            "never assume init returns a service object. "
            "Register cleanup before assertions to close windows and restore globals. Leave layout and download checks to a real browser."
            if task.get("testPackages", {}).get("jsdom") else ""
        )
        await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task,
            instructions="Tester author. Return the complete content of target.path using node:test and node:assert/strict. "
            "Test only the current feature's criteria and preserve valid existing cases. "
            "Do not test behavior assigned to a later feature, even if the overall spec mentions it. "
            "Use feature.publicInterface when provided. "
            "When feature.exports is present, call only those functions, by those exact names; "
            "a failing call to any other name is routed back to you. "
            "The workflow checks CSS syntax with Stylelint separately. Use Node tests for behavior. "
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
            "implementation. Explicitly passing the JSDOM document or mount to a renderer is valid. "
            "For example, the test imports app code in Node but asserts on a separate JSDOM "
            "document; name the loading mechanism and which realm (Node or JSDOM) runs the import. "
            "ES module namespace exports are not mutable spies, global.Event is not the JSDOM Event, "
            "and separate loadApp calls do not share localStorage unless reloadApp is used. "
            "Classify these test assumptions as test_invalid or harness_defect, not implementation_defect. "
            "Report blocked when the runner cannot support the behavior or the user must clarify. "
            "Report unknown when evidence is insufficient for a diagnosis. "
            + (
                "Report expected_failure for missing current-feature behavior, even when a module or export is absent. "
                "Report already_passing when coverage is adequate and all tests pass."
                if red
                else "Report implementation_defect only when the implementation itself is wrong or incomplete."
            )
        )
        if task.get("execution", {}).get("regression"):
            prompt += (
                " This is a project regression: the failed test belongs to an earlier completed feature "
                "and passed before the current feature changed implementation files. Diagnose whether "
                "the current implementation broke that behavior. Do not call the test invalid merely "
                "because it belongs to an earlier feature."
            )
        response = await self.runtime.execute(
            AgentRole.TESTER, self.SYSTEM_PROMPT, task, instructions=prompt, stage=f"Tester diagnosis ({phase})",
            schema=RedAssessment if red else GreenAssessment, task_record=task_record,
        )
        return response.output
