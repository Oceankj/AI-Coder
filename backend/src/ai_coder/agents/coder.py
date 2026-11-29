# Author: Ching Kao
# Student ID: 85768427
"""Implement one feature against the spec, black-box tests and recorded failure."""

from ai_coder.agents.tools import FileBatch, FileContent, package_request_tool
from ai_coder.models import AgentRole


class Coder:
    SYSTEM_PROMPT = (
        "You are the Coder. Implement the requested behavior in workspace files within the current "
        "task's scope with native HTML/CSS/JavaScript and Node built-ins. Preserve existing features, keep tests intact and follow the task instructions."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def implement(self, task, *, apply_output, task_record=None):
        multiple = "targets" in task
        output_instruction = (
            "Return complete contents for every target in the same order."
            if multiple else "Return the complete content of the target file."
        )
        await self.runtime.execute(
            AgentRole.CODER, self.SYSTEM_PROMPT, task,
            instructions="Coder. Implement or repair this feature in the specified targets. "
            "Use the supplied tests, target contents, related files and latest check. "
            "A target with null content is a new file. Generate it directly. "
            "Use readFile only when necessary context is missing or marked omitted. "
            "Preserve existing features and implement all relevant acceptance criteria. "
            "For web apps provide working HTML and bindings in the designated files. "
            "Keep the module format compatible, and leave test and dependency files to their owners. "
            "Packages in testPackages are for Node tests. Use requestPackage for an essential extra npm dependency. "
            + output_instruction,
            stage="Coder", tools=[package_request_tool(task.get("testPackages", {}))],
            use_file_tools=True, schema=FileBatch if multiple else FileContent,
            apply_output=apply_output, task_record=task_record,
        )
