# Author: Ching Kao
# Student ID: 85768427
"""Implement one feature against the spec, black-box tests and recorded failure."""

from ai_coder.agents.tools import FileContent, has_omitted_file_context
from ai_coder.models import AgentRole


class Coder:
    SYSTEM_PROMPT = (
        "You are the Coder. Use native HTML, CSS, JavaScript, Node built-ins and approvedPackages. Preserve existing behavior."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def implement(self, task, *, apply_output, task_record=None):
        can_read_omissions = has_omitted_file_context(task)
        stylesheet = task.get("target", {}).get("path", "").lower().endswith(".css")
        await self.runtime.execute(
            AgentRole.CODER, self.SYSTEM_PROMPT, task,
            instructions="Coder. Return the complete content of target.path only. Implement its part of "
            "the current criteria using the supplied tests, related files and latest failure. "
            "Keep the module format compatible. When browserStarter is present and target.path is app.js, "
            "export init(mount) and render the feature into that mount. The starter index.html calls "
            "init(document.getElementById('app')) when the page loads; call any feature-specific "
            "initializers from init so the page exposes its behavior. "
            "init(mount) does not return a public service object. Export other public functions "
            "named by feature.publicInterface from root app.js, importing or re-exporting them "
            "from feature modules as needed, so tests can call them through loaded.app. "
            "When feature.exports names target.path as a module, export each of those names from it. "
            "testPackages are for tests only."
            + (" For this stylesheet target, return CSS only. Use related scripts and HTML only to identify selectors."
               if stylesheet else "")
            + (" Use readFile only for essential files marked omitted." if can_read_omissions else ""),
            stage="Coder", use_file_tools=can_read_omissions, schema=FileContent,
            apply_output=apply_output, task_record=task_record,
        )
