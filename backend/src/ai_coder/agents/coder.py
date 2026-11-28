# Author: Ching Kao
# Student ID: 85768427
"""Implement one feature against the spec, black-box tests and recorded failure."""

from ai_coder.models import AgentRole


class Coder:
    def __init__(self, runtime):
        self.runtime = runtime

    async def repair_environment(self, task, *, task_record=None):
        response = await self.runtime.execute(
            AgentRole.CODER,
            "Coder environment repair. Fix only package.json dependency declarations using writeFile. "
            "Use registry packages and explicit semver versions; no install scripts or URLs. "
            "Do not edit tests or application code in this step.",
            task,
            stage="Coder environment repair", writable=True, use_file_tools=True,
            write_only={"package.json"}, task_record=task_record,
        )
        return response.output

    async def implement(self, task, *, task_record=None):
        await self.runtime.execute(
            AgentRole.CODER,
            "Coder. Implement or repair only this feature using writeFile. "
            "The task's tests contain actual workspace file contents. Use these tests and the latest "
            "execution output; readFile is required for any test marked omitted before implementing. "
            "Acceptance criteria remain required even when tests do not cover them. "
            "Create every implementation file required by the tests "
            "and the feature criteria, including the actual HTML entry point for a web app. "
            "Keep package.json's test runner and module format compatible with the existing tests. "
            "Do not add test-only application behavior or bypass failed assertions. "
            "Each writeFile must contain the complete file, never a partial file awaiting an append. "
            "After writing all required files, finish with a brief response and "
            "no more tool calls. Preserve other features. Do not change tests.",
            task,
            stage="Coder",
            writable=True, use_file_tools=True, task_record=task_record,
        )
