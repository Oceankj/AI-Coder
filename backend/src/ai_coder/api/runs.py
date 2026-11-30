"""Own active workspace runs and project their progress into Canvas records."""

import asyncio
import logging
from uuid import uuid4

from ai_coder.api.errors import ApiError
from ai_coder.config import Settings
from ai_coder.llm.errors import LLMError
from ai_coder.llm.groq import GroqPacer
from ai_coder.orchestration import run
from ai_coder.storage.repository import FileStorage, now

logger = logging.getLogger(__name__)
ACTIVE_STATUSES = {"queued", "running"}
USAGE_KEYS = ("apiCalls", "inputTokens", "outputTokens", "totalTokens")


class GenerationRuns:
    def __init__(self, storage: FileStorage, settings: Settings) -> None:
        self.storage = storage
        self.settings = settings
        self.active: dict[str, asyncio.Task] = {}
        self.groq_pacer = GroqPacer()

    def recover(self) -> None:
        for workspace in self.storage.workspaces():
            for record in self.storage.runs(workspace["id"]):
                if record["status"] in ACTIVE_STATUSES:
                    record.update(status="failed", activeRole=None, error="The backend restarted before this run finished.")
                    self.storage.save_run(record)

    def start(self, workspace_id: str, prompt: str) -> dict:
        if workspace_id in self.active:
            raise ApiError(409, "RUN_ACTIVE", "This workspace already has an active generation run.")
        settings = self.settings
        if not settings.groq_api_key:
            raise ApiError(409, "GROQ_KEY_REQUIRED", "Set the Groq API key before starting a generation run.")
        record = {
            "id": str(uuid4()), "workspaceId": workspace_id, "createdAt": now(), "status": "running",
            "activeRole": None, "error": None, "checks": {"build": "not_run", "tests": "not_run"},
            "usage": dict.fromkeys(USAGE_KEYS, 0), "events": [], "tasks": [],
        }
        self.storage.save_run(record)
        task = asyncio.create_task(self._execute(record, prompt, settings), name=f"generation-{record['id']}")
        self.active[workspace_id] = task

        def forget(finished: asyncio.Task) -> None:
            if self.active.get(workspace_id) is finished:
                self.active.pop(workspace_id)

        task.add_done_callback(forget)
        return record

    async def stop(self, workspace_id: str, run_id: str) -> dict:
        record = self.storage.run(workspace_id, run_id)
        task = self.active.get(workspace_id)
        if record["status"] in ACTIVE_STATUSES and task is not None and task.get_name() == f"generation-{run_id}":
            if not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            record = self.storage.run(workspace_id, run_id)
            if record["status"] in ACTIVE_STATUSES:
                record.update(status="stopped", activeRole=None)
                self.storage.save_run(record)
        return record

    async def close(self) -> None:
        tasks = list(self.active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute(self, record: dict, prompt: str, settings: Settings) -> None:
        def progress(role: str | None, message: str) -> None:
            record.update(activeRole=role, progress=message)
            event = {"id": len(record["events"]) + 1, "type": "progress", "message": message, "createdAt": now()}
            if role:
                event["role"] = role
                record["tasks"].append({
                    "id": f"{record['id']}-{event['id']}", "role": role,
                    "instructions": message, "createdAt": event["createdAt"],
                })
            record["events"].append(event)
            self.storage.save_run(record)

        def add_usage(call: dict) -> None:
            if call["event"] == "completed":
                for key in USAGE_KEYS:
                    record["usage"][key] += call.get(key) or 0
                self.storage.save_run(record)

        try:
            result = await run(
                prompt, settings=settings, request_id=record["id"], on_progress=progress, on_call=add_usage,
                groq_pacer=self.groq_pacer,
            )
            self.storage.save_result(record["workspaceId"], record["id"], result)
            check = result.checks[-1]
            record["checks"]["tests"] = check.outcome
            if result.status == "completed":
                record["status"] = "completed"
                record["coordinatorReport"] = f"Tests passed ({check.passed} passed, {check.failed} failed)."
            else:
                record.update(status="failed", error=check.reason or "The generated tests did not pass.")
        except asyncio.CancelledError:
            record["status"] = "stopped"
        except (LLMError, ValueError) as error:
            record.update(status="failed", error=str(error))
        except Exception as error:
            logger.error("Run %s failed with %s", record["id"], type(error).__name__)
            record.update(status="failed", error="Generation failed. Check the backend log.")
        finally:
            record.update(activeRole=None, progress=None)
            self.storage.save_run(record)
