# Author: Ching Kao
# Student ID: 85768427
"""Chat Coordinator role and its workspace-scoped development commands."""

import asyncio

from langchain_core.tools import tool

from ai_coder.models import RunContext


class Coordinator:
    def __init__(self, *, runtime, runs, workspace_id=None, run_id=None):
        self.runtime = runtime
        self.runs = runs
        self.workspace_id = workspace_id
        self.run_id = run_id

    async def respond(self, messages):
        """Return the agent response and any run action performed by its tools."""
        action = {}
        prompt = (
            "You are the AI Coder Coordinator, acting as project manager. Reply in the user's language. "
            "Answer questions directly. Clarify ambiguous requirements. Only start a run when "
            "the user asks for implementation. Call getRun before explaining a run failure or its "
            "workspace files. An npm failure alone does not mean package.json is missing; use the "
            "packageJsonExists result instead of guessing. When the user asks to retry a blocked run, "
            "call resumeRun with that instruction. Keep the user's requirements, including their chosen "
            "test runner. The Architect owns technical acceptance. Never claim an action without its "
            "tool result."
        )
        tools = self._tools(messages, action) if self.workspace_id else []
        if self.workspace_id:
            if self.run_id:
                prompt += f" Current run: {self.run_id}."
        else:
            prompt += " You have no tools until a workspace is selected. For development requests ask the user to select or create a workspace."
        try:
            response = await self.runtime.execute("coordinator", prompt, messages=messages, tools=tools)
        except asyncio.CancelledError:
            if self.workspace_id and action.get("runId"):
                await self.runs.stop(RunContext(self.workspace_id, action["runId"]))
            raise
        return response, action

    def _selected_run(self, run_id):
        selected = run_id or self.run_id
        if selected:
            return self.runs.storage.get_run(self.workspace_id, selected)
        latest = self.runs.storage.list_runs(self.workspace_id)
        return latest[0] if latest else None

    def _tools(self, messages, action):
        workspace_id = self.workspace_id

        @tool("startRun", return_direct=True)
        async def start_run(description: str, requirements: list[str]) -> str:
            """Start development in this workspace. Continue from the selected stopped run's files when available."""
            if not description.strip():
                return "A description is required."
            if not action:
                originals = [content for role, content in messages if role == "user"]
                requirements = [*requirements, "Original user messages (latest clarification takes precedence):\n"
                                + "\n\n".join(originals)]
                run = self.runs.start(workspace_id, description.strip(), requirements, provider=self.runtime.provider)
                action.update(runId=run.id, status=run.status)
            return f"Queued development run {action['runId']}."

        @tool("getRun")
        async def get_run(run_id: str = "") -> dict:
            """Read a run's status, failure, and actual project manifest presence."""
            run = self._selected_run(run_id)
            if not run:
                return {"message": "No matching run in this workspace."}
            return {
                "runId": run.id,
                "status": run.status,
                "role": run.active_role,
                "checks": run.checks.to_json(),
                "reason": run.error,
                "report": run.coordinator_report,
                "packageJsonExists": (
                    self.runs.storage.project_dir(RunContext(workspace_id, run.id)) / "package.json"
                ).is_file(),
            }

        @tool("resumeRun", return_direct=True)
        async def resume_run(clarification: str, run_id: str = "") -> str:
            """Retry a blocked run using the user's instruction, keeping its run ID and project files."""
            run = self._selected_run(run_id)
            if not run or not clarification.strip():
                return "A blocked run and instruction are required."
            if not action:
                try:
                    run = self.runs.resume(RunContext(workspace_id, run.id), clarification)
                except ValueError as error:
                    return str(error)
                action.update(runId=run.id, status=run.status)
            return f"Resumed development run {action['runId']}."

        return [start_run, get_run, resume_run]
