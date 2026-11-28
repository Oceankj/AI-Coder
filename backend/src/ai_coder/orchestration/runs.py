# Author: Ching Kao
# Student ID: 85768427
"""Commands shared by HTTP and the chat Coordinator."""

from ai_coder.config import Provider
from ai_coder.models import RUN_STOP_REQUESTED, RunContext
from ai_coder.workspaces.environment import package_reply


class RunService:
    def __init__(self, storage, scheduler):
        self.storage = storage
        self.scheduler = scheduler

    def start(self, workspace_id, description, requirements, *, provider: Provider = Provider.GEMINI):
        run = self.storage.create_run(workspace_id, description, requirements, provider=provider)
        self.scheduler.submit(RunContext(workspace_id, run.id))
        return run

    def resume(self, context, clarification):
        run = self.storage.get_run(context.workspace_id, context.run_id)
        if not run or run.status != "blocked" or not run.continuation:
            raise ValueError("Only a blocked run can accept clarification.")
        state = {**run.continuation, "clarification": clarification}
        if package := state.pop("requested_package", None):
            version = package_reply(package, clarification)
            if version is None:
                state["resume_node"] = "plan"
                state["clarification"] = f"The user declined {package}. Continue within the fixed stack without it."
            else:
                state["approved_package"] = [package, version]
        run = self.storage.update_run(
            context, status="queued", error=None, continuation=state, coordinator_report=None
        )
        self.scheduler.submit(context)
        return run

    async def stop(self, context):
        run = self.storage.get_run(context.workspace_id, context.run_id)
        if run is None or run.status not in {"queued", "running"}:
            return run
        await self.scheduler.stop(context)
        run = self.storage.get_run(context.workspace_id, context.run_id)
        if run is not None and run.status in {"queued", "running"}:
            run = self.storage.update_run(context, status="stopped", active_role=None, error=None)
            self.storage.append_event(context, "stopped", RUN_STOP_REQUESTED, role="coordinator")
        return run
