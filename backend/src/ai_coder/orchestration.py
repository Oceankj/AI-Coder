"""Execute the steps of one generation run."""

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel

from ai_coder.agents.coder import Coder, ImplementationDelivery
from ai_coder.agents.planner import Contract, Planner
from ai_coder.agents.tester import TestDelivery, Tester
from ai_coder.checks import CheckResult, check
from ai_coder.config import Provider, Settings, load_settings
from ai_coder.llm.gateway import LLMGateway
from ai_coder.llm.groq import GroqAdapter, GroqPacer
from ai_coder.storage.records import JsonlRecords


class RunResult(BaseModel):
    status: Literal["completed", "needs_fix"]
    contract: Contract
    tests: TestDelivery
    implementation: ImplementationDelivery
    checks: list[CheckResult]


async def run(
    prompt: str, *, settings: Settings | None = None, request_id: str | None = None,
    on_progress: Callable[[str | None, str], None] | None = None,
    on_call: Callable[[dict], None] | None = None,
    groq_pacer: GroqPacer | None = None,
) -> RunResult:
    if not prompt.strip():
        raise ValueError("The Planner requires a non-empty prompt.")
    settings = settings or load_settings()
    stage = None

    def progress(role: str | None, message: str) -> None:
        nonlocal stage
        if role is not None:
            stage = role
        if on_progress is not None:
            on_progress(role, message)

    adapter = GroqAdapter(
        api_key=settings.groq_api_key,
        model=settings.groq_model,
        timeout_seconds=settings.groq_timeout_seconds,
        pacer=groq_pacer,
        on_wait=lambda seconds: progress(None, f"Waiting {seconds}s before the next Groq request."),
    )
    records = JsonlRecords(settings.llm_record_path, on_write=on_call)
    gateway = LLMGateway({Provider.GROQ: adapter}, records, request_id=request_id)
    planner = Planner(gateway, provider=Provider.GROQ)
    tester = Tester(gateway, provider=Provider.GROQ)
    coder = Coder(gateway, provider=Provider.GROQ)
    check_records = JsonlRecords(settings.check_record_path)
    checks = []
    contract = None
    generation_error = None
    delivery_errors: dict[str, str] = {}
    while True:
        try:
            if generation_error is None:
                progress("planner", "Planning the requested playlist application.")
                contract = await planner.plan(prompt)
            else:
                progress("planner", f"Reviewing the {generation_error['stage']} error and restarting generation.")
                contract = await planner.replan(prompt, contract, generation_error)

            progress("tester", "Writing tests for the locked contract.")
            tests = await tester.write_tests(
                contract,
                previous_delivery_error=delivery_errors.get("tester"),
            )
            delivery_errors.pop("tester", None)
            progress("coder", "Writing the implementation.")
            implementation = await coder.implement(
                contract, tests.files,
                previous_delivery_error=delivery_errors.get("coder"),
            )
            while True:
                stage = "coder"
                implementation.validate_browser_entrypoint(contract, tests.files)
                delivery_errors.pop("coder", None)
                attempt = len(checks) + 1
                stage = None
                progress(None, f"Running the generated tests (attempt {attempt}).")
                result = await check(tests.files, implementation.files)
                checks.append(result)
                identity = {"runId": request_id} if request_id is not None else {}
                await check_records.write({**identity, "attempt": attempt, **result.model_dump(by_alias=True)})
                if result.outcome != "failed":
                    break

                progress("planner", "Reviewing the contract against the tests and failed check.")
                contract = await planner.review(prompt, contract, tests.files, result)
                progress("coder", "Updating the implementation for the reviewed contract.")
                repair = await coder.implement(
                    contract, tests.files, implementation=implementation.files, check_result=result,
                )
                files = {file.path: file for file in implementation.files}
                files.update((file.path, file) for file in repair.files)
                implementation = ImplementationDelivery(files=list(files.values()), blockedCriteria=repair.blocked_criteria)
                progress("tester", "Updating tests for the reviewed contract.")
                tests = await tester.write_tests(
                    contract, existing_tests=tests.files,
                    implementation_paths=[file.path for file in implementation.files], check_result=result,
                )
            break
        except ValueError as error:
            if stage is None:
                raise
            message = str(error)[:2000]
            generation_error = {"stage": stage, "message": message}
            if stage in {"tester", "coder"}:
                delivery_errors[stage] = message

    status = "completed" if checks[-1].outcome == "passed" else "needs_fix"
    return RunResult(status=status, contract=contract, tests=tests, implementation=implementation, checks=checks)
