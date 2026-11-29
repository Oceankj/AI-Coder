# Author: Ching Kao
# Student ID: 85768427
"""Implement one feature against the spec, black-box tests and recorded failure."""

from ai_coder.agents.tools import FileContent, package_request_tool
from ai_coder.models import AgentRole


class Coder:
    SYSTEM_PROMPT = (
        "You are the Coder. Use native HTML, CSS, JavaScript, Node built-ins and approvedPackages. Preserve existing behavior."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def implement(self, task, *, apply_output, task_record=None):
        await self.runtime.execute(
            AgentRole.CODER, self.SYSTEM_PROMPT, task,
            instructions="Coder. Return the complete content of target.path only. Implement its part of "
            "the current criteria using the supplied tests, related files and latest failure. "
            "Keep the module format compatible. Use readFile for missing context. "
            "testPackages are for tests only. Use requestPackage for an essential missing dependency.",
            stage="Coder", tools=[package_request_tool(task.get("testPackages", {}), task.get("approvedPackages", {}))],
            use_file_tools=True, schema=FileContent,
            apply_output=apply_output, task_record=task_record,
        )
