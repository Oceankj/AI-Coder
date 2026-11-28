# Author: Ching Kao
# Student ID: 85768427
"""Feature-by-feature LangGraph workflow. The runner owns check outcomes."""

import asyncio
import json
import inspect
import re
from pathlib import Path
from typing import Literal, TypedDict

from langchain_core.exceptions import OutputParserException
from langgraph.graph import END, START, StateGraph

from ai_coder.agents.architect import Architect, ReviewDecision
from ai_coder.agents.coder import Coder
from ai_coder.agents.planner import Planner
from ai_coder.agents.runtime import AgentBudgetExceeded, AgentExecutionError, AgentInterrupted, AgentRuntime, TaskRecord
from ai_coder.config import Provider
from ai_coder.agents.tester import Assessment, Decision, Tester
from ai_coder.llm.errors import LLMError
from ai_coder.models import RUN_STOP_REQUESTED, AgentRole, TaskFeature
from ai_coder.workspaces.checks import TestRunnerError, run_checks, test_runner_for_project
from ai_coder.workspaces.environment import (
    EnvironmentError, environment_initialized, mark_environment_initialized,
    missing_npm_package, prepare_environment,
)
from ai_coder.workspaces.permissions import is_test_file
from ai_coder.workspaces.service import InvalidPathError, resolve_project_path


Route = Literal["tests", "code", "advance", "pause", "environment", "environment_fix", "architecture", "plan", "red", "green"]
Phase = Literal["Red", "Green"]
# Each feature or repair may visit several graph nodes; leave room for routing and reporting.
GRAPH_STEPS_PER_FEATURE_OR_REPAIR = 12
MAX_REVIEW_FILE_CHARS = 6_000
MAX_REVIEW_TOTAL_CHARS = 18_000
MAX_CODER_TEST_CHARS = 18_000


class State(TypedDict, total=False):
    resume_node: str
    retry_node: str
    spec: str
    features: list[dict]
    index: int
    execution: dict
    assessment: dict
    clarification: str
    route: Route
    environment: dict
    environment_result: str
    test_runner: str
    environment_error: str
    environment_repair: bool
    environment_consulted: bool
    environment_return: str
    review_feedback: str
    review: dict


class WorkflowBlock(Exception):
    """A recoverable condition that needs user input."""


class TDDRun:
    def __init__(self, storage, gateway, settings, context):
        self.storage, self.settings = storage, settings
        self.ctx = context
        self.runtime = AgentRuntime(
            gateway=gateway, provider=self.run_record().provider, settings=settings,
            context=context, storage=storage,
        )
        self.checkpoint = None

    def run_record(self):
        return self.storage.get_run(self.ctx.workspace_id, self.ctx.run_id)

    async def plan(self, state):
        revising = (bool(state.get("features"))
                    and state.get("index", 0) < len(state["features"])
                    and not state.get("review_feedback"))
        payload = {
            "request": self.run_record().input.to_json(),
            "clarification": state.get("clarification"),
            "existingFiles": [file.path for file in self.storage.list_project_files(self.ctx)],
            "reviewFeedback": state.get("review_feedback"),
        }
        limit = self.settings.max_features
        if revising:
            payload.update(
                feature=state["features"][state["index"]],
                previousSpec=state["spec"],
                previousAssessment=state.get("assessment"),
                execution=state.get("execution"),
            )
            limit = 1
        plan = await Planner(self.runtime).specify(payload, limit=limit, task_record=TaskRecord())
        features = [f.model_dump() for f in plan.features]
        if revising:
            features = list(state["features"])
            features[state["index"]] = plan.features[0].model_dump()
        spec = state["spec"] + "\nClarification: " + plan.spec if revising else plan.spec
        return {
            "spec": spec,
            "features": features,
            "index": state.get("index", 0) if revising else 0,
            "assessment": {},
            "execution": {},
            "review_feedback": "",
            "environment_consulted": False,
            "environment_repair": False,
        }

    def environment_gate(self, state):
        """Reuse a prepared workspace; ask Architect only for first setup or a failure."""
        if environment_initialized(self.storage.project_dir(self.ctx)):
            self.storage.append_event(self.ctx, "environment_bypassed", "Reusing the workspace environment.")
            return {"route": "environment", "environment": {"reason": "Existing workspace environment", "packages": {}}}
        return {"route": "architecture"}

    async def architecture(self, state):
        manifest = self.storage.project_dir(self.ctx) / "package.json"
        manifest_data = None
        if manifest.is_file() and not manifest.is_symlink():
            try:
                parsed = json.loads(manifest.read_text(encoding="utf-8"))
                manifest_data = {
                    key: parsed.get(key) for key in ("type", "dependencies", "devDependencies")
                    if isinstance(parsed, dict) and key in parsed
                }
            except (OSError, UnicodeError, json.JSONDecodeError):
                manifest_data = {"error": "package.json is not readable JSON"}
        plan = await Architect(self.runtime).design_environment({
            "request": self.run_record().input.to_json(),
            "spec": state["spec"],
            "features": state["features"],
            "existingFiles": [file.path for file in self.storage.list_project_files(self.ctx)],
            "packageManifest": manifest_data,
            "environmentError": state.get("environment_error"),
        }, task_record=TaskRecord(plan=state["spec"]))
        self.storage.append_event(self.ctx, "environment_plan", plan.reason, role=AgentRole.ARCHITECT)
        return {"environment": plan.model_dump(), "environment_consulted": True,
                "environment_repair": False}

    async def environment(self, state):
        self.storage.update_run(self.ctx, active_role=None)
        packages = {} if state.get("environment_repair") else state["environment"]["packages"]
        try:
            result = await prepare_environment(self.storage.project_dir(self.ctx), packages,
                                               timeout_seconds=self.settings.setup_timeout_seconds)
            runner = test_runner_for_project(self.storage.project_dir(self.ctx))
            if state.get("environment_consulted"):
                mark_environment_initialized(self.storage.project_dir(self.ctx))
        except (EnvironmentError, TestRunnerError) as error:
            return self.environment_failure(str(error), state, repairable=getattr(error, "repairable", True))
        self.storage.append_event(self.ctx, "environment_ready", f"{result} Test runner: {runner.value}.")
        return {"route": state.get("environment_return") or "tests", "environment_result": result,
                "environment_error": "", "test_runner": runner.value, "environment_return": "", "retry_node": ""}

    def environment_failure(self, reason, state, *, repairable=True, return_to=None):
        self.storage.append_event(self.ctx, "environment_failed", reason)
        used = self.run_record().repair_count
        return_to = return_to or state.get("environment_return") or "tests"
        if not repairable:
            return {"route": "pause", "assessment": {"reason": reason},
                    "retry_node": "environment" if return_to == "tests" else return_to}
        if used >= self.settings.max_repairs or "npm was not found" in reason:
            return {"route": "pause", "assessment": {"reason": reason}}
        self.storage.update_run(self.ctx, repair_count=used + 1)
        if not state.get("environment_consulted"):
            return {"route": "architecture", "environment_error": reason, "environment_return": return_to}
        return {"route": "environment_fix", "environment_error": reason, "environment_return": return_to}

    async def environment_fix(self, state):
        await Coder(self.runtime).repair_environment({
            "spec": state["spec"],
            "environment": state["environment"],
            "environmentError": state["environment_error"],
        }, task_record=TaskRecord(plan=state["spec"]))
        return {"environment_repair": True}

    def task(self, state):
        feature = state["features"][state["index"]]
        return {
            "spec": state["spec"],
            "feature": feature,
            "execution": state.get("execution"),
            "assessment": state.get("assessment"),
            "environment": state.get("environment"),
            "testRunner": state.get("test_runner"),
            "existingTestFiles": [
                file.path for file in self.storage.list_project_files(self.ctx) if is_test_file(file.path)
            ],
            "reviewFeedback": state.get("review_feedback"),
            "clarification": state.get("clarification"),
        }

    async def tests(self, state):
        await Tester(self.runtime).write_cases(self.task(state), task_record=self.task_record(state))

    async def check(self, state, phase: Phase):
        self.storage.update_run(self.ctx, active_role=None)
        try:
            await prepare_environment(self.storage.project_dir(self.ctx), {},
                                      timeout_seconds=self.settings.setup_timeout_seconds)
            runner = test_runner_for_project(self.storage.project_dir(self.ctx))
        except (EnvironmentError, TestRunnerError) as error:
            return self.environment_failure(f"Environment setup before {phase} checks failed: {error}", state,
                                            repairable=getattr(error, "repairable", True), return_to=phase.lower())
        if runner.value != state["test_runner"]:
            raise WorkflowBlock(
                f"Test runner changed from {state['test_runner']} to {runner.value} after Tester authored the tests. "
                "Keep one runner for the current feature."
            )
        check = await run_checks(self.storage, self.ctx)
        self.storage.record_checks(self.ctx, check, feature_number=state["index"] + 1, phase=phase)
        result = check.to_json()
        result["log"] = check.log if len(check.log) <= 4000 else check.log[:500] + "\n…\n" + check.log[-3500:]
        if check.outcome == "failed":
            package = missing_npm_package(result["log"])
            if package:
                return {"execution": result, **self.environment_failure(
                    f"Node checks cannot resolve npm package {package}.", state, return_to=phase.lower()
                )}
        return {"execution": result}

    async def red(self, state):
        return await self.check(state, "Red")

    async def green(self, state):
        return await self.check(state, "Green")

    @staticmethod
    def route_assessment(assessment: Assessment, state: State, phase: Phase) -> tuple[Route, Assessment]:
        """Match the Tester's diagnosis against the recorded runner result."""
        check = state["execution"]
        decision = assessment.decision
        if decision in (Decision.BLOCKED, Decision.UNKNOWN):
            return "pause", assessment
        if decision == Decision.TEST_INVALID:
            return "tests", assessment
        if phase == "Green" and decision == Decision.EXPECTED_FAILURE:
            assessment = Assessment(decision=Decision.IMPLEMENTATION_DEFECT, reason=assessment.reason)
            decision = assessment.decision
        if phase == "Red" and decision == Decision.ALREADY_PASSING and TDDRun.passed(state):
            return "advance", assessment
        if (
            decision == (Decision.EXPECTED_FAILURE if phase == "Red" else Decision.IMPLEMENTATION_DEFECT)
            and check["outcome"] == "failed"
            and not check["timedOut"]
            and check["failed"] > 0
        ):
            return "code", assessment
        return "pause", Assessment(
            decision=Decision.BLOCKED,
            reason=f"Tester diagnosis conflicts with execution {check['id']}. {assessment.reason}",
        )

    def missing_implementation(self, state):
        """Identify an absent project module without confusing it with a missing npm package."""
        log = state["execution"].get("log", "")
        missing = re.search(r"Cannot find module ['\"](\./[^'\"]+)['\"]", log)
        if not missing:
            missing = re.search(
                r"Cannot find module ['\"](/[^'\"]+\.(?:js|cjs|mjs))['\"]", log,
            )
        if not missing:
            return None
        project_root = self.storage.project_dir(self.ctx).resolve()
        missing_path = missing.group(1)
        try:
            project_path = (Path(missing_path).relative_to(project_root).as_posix()
                            if missing_path.startswith("/") else missing_path.removeprefix("./"))
            target = resolve_project_path(project_root, project_path)
        except (ValueError, InvalidPathError):
            return None
        named_modules = {name.removeprefix("./") for name in re.findall(r"[\w./-]+\.(?:js|cjs|mjs)\b", state["spec"])}
        if (not target.exists() and not is_test_file(project_path)
                and not project_path.startswith("node_modules/")
                and (not named_modules or project_path in named_modules)):
            return project_path
        return None

    async def assess(self, state: State, phase: Phase):
        check = state["execution"]
        missing = self.missing_implementation(state) if check["outcome"] == "failed" and not check["timedOut"] else None
        syntax = re.search(r"\[runChecks\] Syntax error in (test|implementation) file: ([^\n]+)", check.get("log", ""))
        if syntax:
            assessment = Assessment(
                decision=(Decision.TEST_INVALID if syntax.group(1) == "test" else
                          Decision.EXPECTED_FAILURE if phase == "Red" else Decision.IMPLEMENTATION_DEFECT),
                reason=f"Node syntax validation failed for {syntax.group(2)} ({syntax.group(1)} file).",
            )
        elif missing:
            assessment = Assessment(
                decision=Decision.EXPECTED_FAILURE if phase == "Red" else Decision.IMPLEMENTATION_DEFECT,
                reason=f"The required implementation module {missing} has not been created.",
            )
        else:
            assessment = await Tester(self.runtime).assess_execution(
                self.task(state), phase=phase, task_record=self.task_record(state),
            )
        route, assessment = self.route_assessment(assessment, state, phase)
        # A failed test hook can be an incomplete test setup. Give the Tester
        # one chance to repair it; an ordinary requirement blocker still pauses.
        if (phase == "Red" and route == "pause"
                and assessment.decision == Decision.BLOCKED
                and state["execution"]["outcome"] == "failed"
                and not state["execution"]["timedOut"]
                and "failureType: 'hookFailed'" in state["execution"].get("log", "")
                and self.run_record().repair_count == 0):
            route = "tests"
        if route == "tests" or (route == "code" and phase == "Green"):
            used = self.run_record().repair_count
            if used >= self.settings.max_repairs:
                route = "pause"
                assessment = Assessment(
                    decision=Decision.BLOCKED, reason="Repair budget exhausted. " + assessment.reason
                )
            else:
                self.storage.update_run(self.ctx, repair_count=used + 1)
        self.storage.append_event(
            self.ctx,
            "diagnosis",
            f"Execution {state['execution']['id']}: {assessment.decision.value} — {assessment.reason}",
            role=AgentRole.TESTER,
        )
        return {"assessment": assessment.model_dump(mode="json"), "route": route}

    @staticmethod
    def passed(state):
        check = state["execution"]
        return check["outcome"] == "passed" and check["passed"] > 0

    async def red_review(self, state):
        return await self.assess(state, "Red")

    async def diagnose(self, state):
        return await self.assess(state, "Green")

    def task_record(self, state):
        """Build durable task metadata separately from the agent's model input."""
        feature = state["features"][state["index"]]
        return TaskRecord(
            plan=state["spec"],
            feature=TaskFeature(
                title=feature["title"], description="\n".join(feature["criteria"]),
                number=state["index"] + 1, total=len(state["features"]),
            ),
            repair=(state.get("assessment") or {}).get("decision") in (
                Decision.TEST_INVALID, Decision.IMPLEMENTATION_DEFECT,
            ),
            previous_failure=(state.get("execution") or {}).get("log"),
        )

    async def code(self, state):
        await Coder(self.runtime).implement(self.coder_input(state), task_record=self.task_record(state))

    def coder_input(self, state):
        """Build the Coder's input from the current spec, actual tests and latest check."""
        payload = {
            "spec": state["spec"],
            "feature": state["features"][state["index"]],
            "testRunner": state.get("test_runner"),
            "tests": self.coder_tests(),
        }
        execution = state.get("execution")
        if execution:
            payload["execution"] = {
                key: execution[key]
                for key in ("command", "outcome", "exitCode", "timedOut", "passed", "failed", "log")
                if key in execution
            }
        if state.get("clarification"):
            payload["clarification"] = state["clarification"]
        if state.get("review_feedback"):
            payload["reviewFeedback"] = state["review_feedback"]
        return payload

    def coder_tests(self):
        """Attach complete test files within a shared budget; explicitly mark omissions."""
        project = self.storage.project_dir(self.ctx)
        remaining = MAX_CODER_TEST_CHARS
        tests = []
        for file in self.storage.list_project_files(self.ctx):
            if not is_test_file(file.path):
                continue
            test = {"path": file.path}
            try:
                path = resolve_project_path(project, file.path)
                with path.open(encoding="utf-8") as source:
                    content = source.read(remaining + 1)
                if len(content) > remaining:
                    test["omitted"] = "Input size limit; read the complete file with readFile."
                else:
                    test["content"] = content
                    remaining -= len(content)
            except (OSError, UnicodeError, InvalidPathError):
                raise WorkflowBlock(f"Cannot read test file {file.path}; Coder was not started.") from None
            tests.append(test)
        return tests

    async def advance(self, state):
        self.storage.append_event(self.ctx, "feature_completed", state["features"][state["index"]]["title"])
        return {"index": state["index"] + 1, "assessment": {}, "execution": {}}

    async def acceptance(self, state):
        project = self.storage.project_dir(self.ctx)
        files = self.storage.list_project_files(self.ctx)
        contents = {}
        remaining = MAX_REVIEW_TOTAL_CHARS
        for file in files:
            if remaining <= 0:
                break
            path = project / file.path
            if file.size > MAX_REVIEW_FILE_CHARS or path.is_symlink():
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if len(content) <= remaining:
                contents[file.path] = content
                remaining -= len(content)
        review = await Architect(self.runtime).review_project({
            "request": self.run_record().input.to_json(),
            "spec": state["spec"], "features": state["features"],
            "files": [file.path for file in files],
            "fileContents": contents,
            "environment": state.get("environment_result"),
            "checks": [check.to_json() for check in self.storage.list_check_executions(self.ctx)],
        }, task_record=TaskRecord(plan=state["spec"]))
        self.storage.append_event(self.ctx, "acceptance", f"{review.decision.value}: {review.reason}", role=AgentRole.ARCHITECT)
        if review.decision == ReviewDecision.APPROVE:
            return {"review": review.model_dump(mode="json"), "route": "advance"}
        used = self.run_record().repair_count
        if review.decision == ReviewDecision.BLOCKED or used >= self.settings.max_repairs:
            reason = review.reason if review.decision == ReviewDecision.BLOCKED else "Repair budget exhausted. " + review.reason
            return {"route": "pause", "assessment": {"reason": reason}}
        self.storage.update_run(self.ctx, repair_count=used + 1)
        target = {
            ReviewDecision.REVISE_PLAN: "plan",
            ReviewDecision.REVISE_CODE: "code",
            ReviewDecision.REVISE_TESTS: "tests",
        }[review.decision]
        return {"route": target, "index": 0 if target == "plan" else len(state["features"]) - 1,
                "review_feedback": review.reason}

    async def pause(self, state, *, retry_node=None, reason=None):
        reason = reason or state["assessment"]["reason"]
        self.storage.block_run(
            self.ctx, reason, {**state, "resume_node": retry_node or state.get("retry_node") or "plan"},
        )

    async def finish(self, state):
        self.storage.package_run(self.ctx)
        report = await self.summarize_result("completed", {
            "summary": f"Completed all {len(state['features'])} planned features. All required tests passed.",
            "request": self.run_record().input.description,
        })
        self.storage.complete_run(self.ctx, report)

    async def summarize_result(self, status, evidence):
        """Summarize the recorded verdict; a reporting outage cannot change it."""
        prompt = (
            "Coordinator report. Briefly report the recorded run outcome in the user's language. "
            "For a blocker, state what information or action is needed. Preserve the recorded verdict."
        )
        try:
            response = await self.runtime.execute("coordinator", prompt, {"status": status, **evidence})
            return response.output.strip() or evidence["summary"]
        except (LLMError, AgentBudgetExceeded, TimeoutError):
            return evidence["summary"]

    def checkpoint_node(self, name):
        async def execute_node(state):
            # Save the input to the actual step, not the last emitted graph snapshot.
            # A provider failure can then retry this step after a process restart.
            self.checkpoint = {**state, "resume_node": name}
            self.storage.update_run(self.ctx, continuation=self.checkpoint)
            try:
                result = getattr(self, name)(state)
                return await result if inspect.isawaitable(result) else result
            except AgentInterrupted as interruption:
                # Only these existing authoring steps may proceed to deterministic checks.
                recoverable = (
                    name in {"tests", "code", "environment_fix"}
                    and self.runtime.provider == Provider.GROQ
                    and interruption.error.code in {"GROQ_RATE_LIMIT", "GROQ_TOOL_CALL_INVALID", "GROQ_TIMEOUT"}
                )
                if not recoverable:
                    raise interruption.error from interruption
                self.storage.append_event(
                    self.ctx, "partial_result_accepted",
                    f"Checking written files after {interruption.error.code}.", role=interruption.role,
                )
                return {"environment_repair": True} if name == "environment_fix" else None
        return execute_node

    def build_graph(self):
        """Declare the TDD steps and their evidence-based transitions."""
        graph = StateGraph(State)
        nodes = ("plan", "environment_gate", "architecture", "environment", "environment_fix", "tests", "red", "red_review", "code", "green", "diagnose", "advance", "acceptance", "pause", "finish")
        for name in nodes:
            graph.add_node(name, self.checkpoint_node(name))
        graph.add_conditional_edges(START, lambda state: state.get("resume_node", "plan"), list(nodes))
        graph.add_edge("plan", "environment_gate")
        graph.add_conditional_edges("environment_gate", lambda s: s["route"])
        graph.add_edge("architecture", "environment")
        graph.add_conditional_edges("environment", lambda s: s["route"])
        graph.add_edge("environment_fix", "environment")
        graph.add_edge("tests", "red")
        graph.add_conditional_edges("red", lambda s: s["route"] if s["route"] in {"architecture", "environment_fix", "pause"} else "red_review")
        graph.add_conditional_edges("red_review", lambda s: s["route"])
        graph.add_edge("code", "green")
        graph.add_conditional_edges("green", lambda s: s["route"] if s["route"] in {"architecture", "environment_fix", "pause"} else ("advance" if self.passed(s) else "diagnose"))
        graph.add_conditional_edges("diagnose", lambda s: s["route"])
        graph.add_conditional_edges(
            "advance", lambda s: "tests" if s["index"] < len(s["features"]) else "acceptance"
        )
        graph.add_conditional_edges("acceptance", lambda s: "finish" if s["route"] == "advance" else s["route"])
        graph.add_edge("pause", END)
        graph.add_edge("finish", END)
        return graph.compile()

    async def execute(self):
        graph = self.build_graph()
        initial = self.run_record().continuation or {"index": 0}
        self.storage.update_run(self.ctx, status="running", error=None)
        result = initial
        graph_step_budget = self.settings.max_features + self.settings.max_repairs + 3
        config = {"recursion_limit": GRAPH_STEPS_PER_FEATURE_OR_REPAIR * graph_step_budget}
        try:
            async for snapshot in graph.astream(
                initial, config, stream_mode="values", version="v1"
            ):
                result = snapshot
            if self.run_record().status == "blocked":
                return
        except (WorkflowBlock, AgentExecutionError, AgentBudgetExceeded, OutputParserException) as error:
            reason = (
                str(error)
                if isinstance(error, (WorkflowBlock, AgentExecutionError, AgentBudgetExceeded))
                else "The agent returned an unreadable plan or diagnosis."
            )
            checkpoint = self.checkpoint or result
            await self.pause(checkpoint, reason=reason, retry_node=checkpoint.get("resume_node"))
        except LLMError as error:
            checkpoint = self.checkpoint or result
            await self.pause(checkpoint, reason=str(error), retry_node=checkpoint.get("resume_node"))
        except asyncio.CancelledError as error:
            if error.args != (RUN_STOP_REQUESTED,):
                self.storage.update_run(self.ctx, status="failed", error="Run interrupted.", active_role=None)
            raise
        except Exception as error:
            # Parser and tool exceptions may contain full model output.
            reason = (
                str(error)
                if isinstance(error, LLMError) or type(error) is ValueError
                else f"Workflow stopped ({type(error).__name__})."
            )
            self.storage.fail_run(self.ctx, reason[:500])


class TDDWorkflow:
    def __init__(self, storage, gateway, settings):
        self.storage, self.gateway, self.settings = storage, gateway, settings

    async def run(self, context):
        await TDDRun(self.storage, self.gateway, self.settings, context).execute()
