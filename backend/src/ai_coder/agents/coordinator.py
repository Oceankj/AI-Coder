# Author: Ching Kao
# Student ID: 85768427
"""Chat Coordinator role and its workspace-scoped development commands."""

import asyncio

from langchain_core.tools import tool

from ai_coder.models import RunContext
from ai_coder.structured_types import NonBlankText
from ai_coder.workspaces.service import InvalidPathError, resolve_project_path


MAX_CHAT_FILE_BYTES = 30_000


class Coordinator:
    SYSTEM_PROMPT = (
        "You are the AI Coder Coordinator. Write replies in the user's language and clarify ambiguous requests. "
        "Start runs only on implementation requests. For implementation with no tools, ask for a workspace. "
        "Call getRun before explaining a run failure or status. Use packageJsonExists for manifest claims. "
        "For questions about project files, use listFiles and readFile to inspect the current workspace before answering. "
        "These tools read the current project, including changes from later runs; do not infer file contents from run status. "
        "Use resumeRun for blocked retries and package decisions. Relay the exact approval options from getRun. "
        "Call at most one of startRun or resumeRun per turn. Its result is displayed directly. "
        "Ground action claims in tool results. Summarize supplied run evidence without tools when asked to report. "
        "The stack is native HTML, CSS, JavaScript and node:test."
    )

    def __init__(self, *, runtime, runs, workspace_id=None, run_id=None):
        self.runtime = runtime
        self.runs = runs
        self.workspace_id = workspace_id
        self.run_id = run_id

    async def respond(self, messages):
        """Return the agent response and any run action performed by its tools."""
        action = {}
        tools = self._tools(messages, action) if self.workspace_id else []
        try:
            response = await self.runtime.execute("coordinator", self.SYSTEM_PROMPT, messages=messages, tools=tools)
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
        async def start_run(description: NonBlankText, requirements: list[str]) -> str:
            """Start development in this workspace. Supply a non-empty description and a requirements list, which may be empty."""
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
        async def resume_run(clarification: NonBlankText, run_id: str = "") -> str:
            """Retry a blocked run using the user's instruction, keeping its run ID and project files."""
            run = self._selected_run(run_id)
            if not run:
                return "A blocked run and instruction are required."
            if not action:
                if (run.continuation or {}).get("requested_package"):
                    clarification = next((text for role, text in reversed(messages) if role == "user"), "")
                try:
                    run = self.runs.resume(RunContext(workspace_id, run.id), clarification)
                except ValueError as error:
                    return str(error)
                action.update(runId=run.id, status=run.status)
            return f"Resumed development run {action['runId']}."

        @tool("listFiles")
        async def list_files() -> list[dict]:
            """List the current workspace project's files with their relative paths and byte sizes."""
            storage = self.runs.storage
            return [
                {"path": file.path, "size": file.size}
                for file in storage.list_project_files(RunContext(workspace_id, ""))
            ]

        @tool("readFile")
        async def read_file(path: NonBlankText) -> str:
            """Read one UTF-8 project file by its path from listFiles, up to 30,000 bytes."""
            storage = self.runs.storage
            files = storage.list_project_files(RunContext(workspace_id, ""))
            if path not in {file.path for file in files}:
                return f"'{path}' is not a listed project file. Call listFiles to see available paths."
            try:
                location = resolve_project_path(storage.project_dir(RunContext(workspace_id, "")), path)
            except InvalidPathError as error:
                return f"Invalid project path: {error}"
            if not location.is_file():
                return f"'{path}' no longer exists. Call listFiles again."
            if location.stat().st_size > MAX_CHAT_FILE_BYTES:
                return f"'{path}' exceeds the {MAX_CHAT_FILE_BYTES}-byte chat read limit."
            try:
                return location.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                return f"'{path}' is not a UTF-8 text file."

        return [start_run, get_run, resume_run, list_files, read_file]
