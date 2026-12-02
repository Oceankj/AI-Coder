# Author: Ching Kao
# Student ID: 85768427
"""Feature-by-feature LangGraph workflow. The runner owns check outcomes."""

import asyncio
import re
from functools import partial
from pathlib import Path
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from ai_coder.agents.coder import Coder
from ai_coder.agents.coordinator import Coordinator
from ai_coder.agents.planner import Planner
from ai_coder.agents.runtime import AgentBudgetExceeded, AgentExecutionError, AgentRuntime, TaskRecord
from ai_coder.agents.tools import FileSnapshot
from ai_coder.agents.tester import Assessment, Decision, Tester
from ai_coder.llm.errors import LLMError
from ai_coder.models import RUN_STOP_REQUESTED, AgentRole, TaskFeature
from ai_coder.mcp.client import AgentMCPClient, MCPServerError
from ai_coder.mcp.tools.files import FileTools
from ai_coder.mcp.tools.scope import ToolScope
from ai_coder.workspaces.browser import (
    BROWSER_STARTER_FILES, TEST_HARNESS_CONTRACT_MARKER, TEST_LOADER_PATH,
    seed_browser_project, seed_test_loader,
)
from ai_coder.workspaces.checks import IMPORT_SCOPE_CHECK, SYNTAX_FAILURE, run_checks
from ai_coder.workspaces.contract_checks import harness_violations, missing_exports, undeclared_calls
from ai_coder.workspaces.style_checks import STYLELINT_COMMAND, STYLELINT_VERSION, run_stylelint
from ai_coder.workspaces.environment import (
    BROWSER_TEST_PACKAGES, PackageInstallError, PackageRequested, missing_npm_package, install_approved_packages,
)
from ai_coder.workspaces.permissions import authorize_read, can_read, is_test_file
from ai_coder.workspaces.spotify import SPOTIFY_CAPABILITY, SPOTIFY_CONTRACT


Route = Literal["tests", "code", "advance", "pause"]
Phase = Literal["Red", "Green"]


def planner_feature_input(feature: dict) -> dict:
    """Present a stored feature in the Planner's output shape when revising it."""
    browser_checks = feature.get("browserChecks") or {}  # Pre-Stylelint continuations.
    return {
        "title": feature["title"],
        "criteria": feature["criteria"],
        "checks": {
            "testFiles": feature.get("testFiles", []),
            "stylesheets": feature.get("cssFiles", browser_checks.get("stylesheets", [])),
        },
        "implementationFiles": feature.get("implementationFiles", []),
        "relatedFiles": feature.get("relatedFiles", []),
        "publicInterface": feature.get("publicInterface"),
        "exports": feature.get("exports", []),
    }
# Each feature or repair may visit several graph nodes; leave room for routing and reporting.
GRAPH_STEPS_PER_FEATURE_OR_REPAIR = 12
MAX_FILE_CONTEXT_CHARS = 18_000
# A test-harness viability failure routes back to Tester without spending
# repair budget; cap those rewrites per feature so a broken harness cannot
# loop the graph forever.
MAX_VIABILITY_REPAIRS_PER_FEATURE = 2
# What the diagnoser needs to tell a harness defect from an implementation
# defect: the fixed runner command, and which realm (Node or JSDOM) runs the
# import. The runner executes test files in Node; a JSDOM document created
# inside a test is a separate realm.
DIAGNOSIS_HARNESS_CONTEXT = (
    "The runner executes test files in Node.js with the fixed command in execution.command. "
    "A JSDOM document created inside a test is a separate realm: code imported with import() or "
    "require() in the test runs in Node. App code can access the test DOM when the test installs "
    "the document globally, uses test/helpers/loadApp.js, or passes the document or mount to the app."
)


class State(TypedDict, total=False):
    resume_node: str
    spec: str
    features: list[dict]
    index: int
    execution: dict
    assessment: dict
    clarification: str
    phase: Phase
    file_index: int
    browser_starter: bool
    spotify_enabled: bool
    existing_files: list[str]
    viability_repairs: dict
    rejected_stylesheet: dict


def needs_file_plan(features):
    return any(
        not feature.get("implementationFiles") or not (feature.get("testFiles") or feature.get("cssFiles") or feature.get("browserChecks"))
        for feature in features
    )


class WorkflowBlock(Exception):
    """A recoverable condition that needs user input."""


class RejectedStylesheet(WorkflowBlock):
    def __init__(self, execution):
        super().__init__(execution["log"])
        self.execution = execution


class TDDRun:
    def __init__(self, storage, gateway, settings, context):
        self.storage, self.settings = storage, settings
        self.ctx = context
        self.runtime = AgentRuntime(
            gateway=gateway, provider=self.run_record().provider, settings=settings,
            context=context, storage=storage,
        )
        self.checkpoint = None
        self.test_packages = {}

    def run_record(self):
        return self.storage.get_run(self.ctx.workspace_id, self.ctx.run_id)

    async def specify(self, state):
        index = state.get("index", 0)
        previous = state.get("features") or []
        pending = previous[index:]
        legacy = needs_file_plan(pending)
        revising = bool(pending)
        payload = {
            "request": self.run_record().input.to_json(),
            "clarification": state.get("clarification"),
        }
        spotify_marker = self.storage.workspace_dir(self.ctx.workspace_id) / SPOTIFY_CAPABILITY
        request_text = " ".join([payload["request"]["description"], *payload["request"]["requirements"],
                                 payload["clarification"] or ""])
        enable_spotify = spotify_marker.is_file() or bool(re.search(r"\bSpotify\b", request_text, re.I))
        if enable_spotify:
            payload["spotifyRuntime"] = SPOTIFY_CONTRACT
        existing_paths = [file.path for file in self.storage.list_project_files(self.ctx)]
        limit = self.settings.max_features
        if legacy:
            payload.update(pendingFeatures=[planner_feature_input(item) for item in pending], previousSpec=state["spec"])
            limit = len(pending)
        elif revising:
            payload.update(
                feature=planner_feature_input(pending[0]), previousSpec=state["spec"],
                previousAssessment=state.get("assessment"), execution=state.get("execution"),
            )
            limit = 1
        context_files = None
        if existing_paths:
            context_files = FileTools(ToolScope(self.storage, self.ctx, AgentRole.PLANNER))
        plan = await Planner(self.runtime).specify(
            payload, limit=limit, existing_paths=existing_paths, project_files=context_files, task_record=TaskRecord(),
        )
        if enable_spotify:
            spotify_marker.touch()
        features = [feature.to_handoff() for feature in plan.features]
        if legacy:
            features = previous[:index] + [
                {**planned, "title": original["title"], "criteria": original["criteria"]}
                for planned, original in zip(features, pending, strict=True)
            ]
            spec = state["spec"]
        elif revising:
            features = [*previous[:index], features[0], *pending[1:]]
            spec = state["spec"] + "\nClarification: " + plan.spec
        else:
            spec = plan.spec
        return {
            "spec": spec,
            "features": features,
            "spotify_enabled": enable_spotify,
            "browser_starter": state.get("browser_starter", False) or (
                plan.is_browser_app and "index.html" not in existing_paths
            ),
            "index": index if revising else 0,
            "assessment": {},
            "execution": {},
            "file_index": 0,
            "existing_files": state.get("existing_files", [
                path for path in existing_paths
                if not state.get("browser_starter") or path not in BROWSER_STARTER_FILES
            ]),
        }

    def feature_input(self, state):
        task = {
            "spec": state["spec"],
            "feature": state["features"][state["index"]],
        }
        if state.get("browser_starter"):
            task["browserStarter"] = {"files": list(BROWSER_STARTER_FILES), "mount": "#app", "module": "app.js"}
        if state.get("spotify_enabled"):
            task["spotifyRuntime"] = SPOTIFY_CONTRACT
        return task

    def fixed_test_packages(self, state):
        packages = {}
        project_files = self.storage.list_project_files(self.ctx)
        if (any(feature.get("cssFiles") or any(path.lower().endswith(".css") for path in feature.get("implementationFiles", []))
                for feature in state.get("features", []))
                or any(file.path.lower().endswith(".css") for file in project_files)):
            packages["stylelint"] = STYLELINT_VERSION
        if not (any(feature.get("testFiles") for feature in state.get("features", []))
                or any(is_test_file(file.path) for file in project_files)):
            return packages
        planned_html = any(
            path.lower().endswith(".html")
            for feature in state.get("features", []) for path in feature.get("implementationFiles", [])
        )
        project = self.storage.project_dir(self.ctx)
        if state.get("browser_starter") or planned_html or (project / "index.html").is_file():
            packages.update(BROWSER_TEST_PACKAGES)
        return packages

    async def prepare_test_environment(self, state):
        if not self.test_packages and (packages := self.fixed_test_packages(state)):
            approved = self.storage.approved_packages(self.ctx)
            await install_approved_packages(
                self.storage.project_dir(self.ctx), approved,
                test_packages=packages, timeout_seconds=self.settings.setup_timeout_seconds,
            )
            self.test_packages = {name: approved.get(name, version) for name, version in packages.items()}
            if "jsdom" in packages:
                try:
                    seed_test_loader(self.storage.project_dir(self.ctx))
                except (OSError, ValueError) as error:
                    reason = str(error) if isinstance(error, ValueError) else "Could not create the DOM test loader."
                    raise WorkflowBlock(reason) from error

    async def write_tests(self, state):
        if state.get("browser_starter"):
            try:
                created = seed_browser_project(self.storage.project_dir(self.ctx))
            except (OSError, ValueError) as error:
                reason = str(error) if isinstance(error, ValueError) else "Could not create browser starter files."
                raise WorkflowBlock(reason) from error
            if created:
                self.storage.append_event(self.ctx, "starter_created", "Created " + ", ".join(created) + ".")
        await self.prepare_test_environment(state)
        feature = state["features"][state["index"]]
        paths = feature["testFiles"]
        execution = state.get("execution") or {}
        if execution.get("outcome") == "failed" and execution.get("testFile") in paths:
            paths = [execution["testFile"]]
        await self.generate_files(state, "tests", AgentRole.TESTER, paths, Tester(self.runtime).write_cases)

    async def check(self, state, phase: Phase):
        await self.prepare_test_environment(state)
        self.storage.update_run(self.ctx, active_role=None)
        feature = state["features"][state["index"]]
        unavailable_imports = self.upcoming_implementation_files(state)
        passed_files = []
        failed_stylesheet = None
        for path in feature["testFiles"]:
            check = await run_checks(
                self.storage, self.ctx, test_file=path, implementation_files=feature["implementationFiles"],
                unavailable_imports=unavailable_imports,
            )
            self.storage.record_checks(self.ctx, check, feature_number=state["index"] + 1, phase=phase)
            if check.outcome == "failed":
                break
            passed_files.append(path)
        else:
            css_paths = feature.get("cssFiles") or [
                path for path in feature["implementationFiles"] if path.lower().endswith(".css")
            ]
            for stylesheet in css_paths:
                css_result = await run_stylelint(self.storage, self.ctx, [stylesheet])
                self.storage.record_checks(
                    self.ctx, css_result, feature_number=state["index"] + 1, phase=phase, scope="CSS",
                )
                if phase == "Green" or css_result.outcome == "failed" or not passed_files:
                    check = css_result
                if css_result.outcome == "failed":
                    failed_stylesheet = stylesheet
                    break
        result = check.to_json()
        if failed_stylesheet:
            result["stylesheet"] = failed_stylesheet
        result["passedTestFiles"] = passed_files
        result["log"] = check.log if len(check.log) <= 4000 else check.log[:500] + "\n…\n" + check.log[-3500:]
        if (check.outcome == "failed" and check.command != STYLELINT_COMMAND
                and not SYNTAX_FAILURE.match(result["log"])):
            package = missing_npm_package(result["log"])
            if package:
                raise PackageRequested(package)
        return {"execution": result}

    async def check_regression(self, state):
        checked_features = state["features"][:state["index"] + 1]
        if (any(feature.get("testFiles") for feature in checked_features)
                or any(is_test_file(file.path) for file in self.storage.list_project_files(self.ctx))):
            suite = await run_checks(self.storage, self.ctx)
            if suite.outcome == "failed" and not suite.timed_out and suite.exit_code is not None:
                failed_path = re.match(r"not ok - ([^:\n]+):", suite.log)
                earlier_tests = {
                    path for feature in state["features"][:state["index"]]
                    for path in feature.get("testFiles", [])
                }
                passed_baseline = any(
                    previous.id < suite.id and previous.test_file is None
                    and previous.outcome == "passed" and previous.command.startswith("node --permission")
                    for previous in self.storage.list_check_executions(self.ctx)
                )
                failed_existing_test = (
                    failed_path and failed_path.group(1) in state.get("existing_files", [])
                    and passed_baseline
                )
                if failed_path and (failed_path.group(1) in earlier_tests or failed_existing_test):
                    self.storage.record_checks(
                        self.ctx, suite, feature_number=state["index"] + 1, phase="Regression",
                    )
                    return {"execution": {
                        **suite.to_json(), "testFile": failed_path.group(1), "regression": True,
                        "log": suite.log if len(suite.log) <= 4000 else suite.log[:500] + "\n…\n" + suite.log[-3500:],
                    }}
            self.record_regression(state, suite)
        css_paths = [file.path for file in self.storage.list_project_files(self.ctx) if file.path.lower().endswith(".css")]
        if css_paths:
            suite = await run_stylelint(self.storage, self.ctx, css_paths)
            self.record_regression(state, suite)

    def record_regression(self, state, suite):
        scope = "CSS" if suite.command == STYLELINT_COMMAND else None
        self.storage.record_checks(self.ctx, suite, feature_number=state["index"] + 1, phase="Regression", scope=scope)
        if suite.outcome == "failed":
            failure = next((line.strip() for line in suite.log.splitlines()
                            if line.lstrip().startswith("not ok ")), suite.log.split("\n", 1)[0])
            raise WorkflowBlock(
                f"Project regression check {suite.id} failed after the feature tests passed. "
                f"Resolve the suite failure and retry. {failure[:500]}"
            )

    @staticmethod
    def route_assessment(assessment: Assessment, state: State, phase: Phase) -> tuple[Route, Assessment]:
        """Match the Tester's diagnosis against the recorded runner result."""
        check = state["execution"]
        decision = assessment.decision
        if decision in (Decision.BLOCKED, Decision.UNKNOWN):
            return "pause", assessment
        if decision in (Decision.TEST_INVALID, Decision.HARNESS_DEFECT):
            return "tests", assessment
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
        check = state["execution"]
        log = check.get("log", "")
        missing = re.search(r"Cannot find module ['\"]((?:\.\.?/|/)[^'\"]+)['\"]", log)
        if not missing:
            return None
        root = self.storage.project_dir(self.ctx).resolve()
        # CommonJS resolves relative to the importing file, which may itself be
        # an implementation module. ESM diagnostics usually give an absolute path.
        importer = re.search(r"Require stack:\s*- ([^\n]+)", log)
        source = importer.group(1).strip() if importer else check.get("testFile")
        directory = (root / source).parent if source else root
        try:
            target = (directory / missing.group(1)).resolve()
            project_path = target.relative_to(root).as_posix()
        except (OSError, ValueError):
            return None
        planned = state["features"][state["index"]].get("implementationFiles")
        if planned is None:  # Historical feature records only named modules in the spec.
            planned = [name.removeprefix("./") for name in re.findall(r"[\w./-]+\.(?:js|cjs|mjs)\b", state["spec"])]
        if (not target.exists() and not is_test_file(project_path)
                and not project_path.startswith("node_modules/")
                and (not planned or project_path in planned)):
            return project_path
        return None

    async def contract_assessment(self, state: State, phase: Phase) -> tuple[Assessment, bool] | None:
        """Decide who must change a failed test run from the feature contract, without a model call.

        Returns (assessment, harness_repair), or None when the evidence is not
        unambiguous and the Tester should diagnose. See workspaces/contract_checks.py.
        """
        check = state["execution"]
        test_file = check.get("testFile")
        if check["outcome"] != "failed" or check["timedOut"] or not test_file:
            return None
        if (self.test_packages or self.fixed_test_packages(state)).get("jsdom"):
            try:
                source = FileTools(ToolScope(self.storage, self.ctx, AgentRole.TESTER)).read_file(test_file)
            except (OSError, ValueError):
                source = ""
            if violations := harness_violations(source):
                # Like a loader contract error: Tester fixes its own harness outside the repair budget.
                return Assessment(
                    decision=Decision.TEST_INVALID,
                    reason=f"{test_file} breaks the DOM test loader rules: {'; '.join(violations)}.",
                ), True
        exports = state["features"][state["index"]].get("exports") or []
        if not exports:
            return None
        if phase == "Green":
            missing = await missing_exports(self.storage.project_dir(self.ctx).resolve(), exports)
            if missing:
                return Assessment(
                    decision=Decision.IMPLEMENTATION_DEFECT,
                    reason=f"Declared exports are missing: {', '.join(missing)}. "
                           "Export each name exactly as feature.exports declares it.",
                ), False
        if undeclared := undeclared_calls(check.get("log", ""), exports):
            declared = ", ".join(f"{item['module']}: {item['name']}" for item in exports)
            return Assessment(
                decision=Decision.TEST_INVALID,
                reason=f"{test_file} calls {', '.join(undeclared)}, which feature.exports does not declare "
                       f"({declared}). Call only the declared exports.",
            ), False
        return None

    @staticmethod
    def upcoming_implementation_files(state: State) -> set[str]:
        available = {
            path for feature in state["features"][:state["index"] + 1]
            for path in feature.get("implementationFiles", [])
        }
        available.update(state.get("existing_files", []))
        return {
            path for feature in state["features"][state["index"] + 1:]
            for path in feature.get("implementationFiles", [])
        } - available

    async def assess(self, state: State, phase: Phase):
        check = state["execution"]
        syntax = SYNTAX_FAILURE.match(check.get("log", ""))
        missing = None
        css_check = check.get("command") == STYLELINT_COMMAND
        if not css_check and not syntax and check["outcome"] == "failed" and not check["timedOut"]:
            missing = self.missing_implementation(state)
        diagnosis_role = None
        viability_repair = TEST_HARNESS_CONTRACT_MARKER in check.get("log", "")
        if css_check:
            reason = check["log"]
            if check["exitCode"] is None:
                decision = Decision.BLOCKED
            elif self.passed(state):
                decision = Decision.ALREADY_PASSING
            else:
                decision = Decision.EXPECTED_FAILURE if phase == "Red" else Decision.IMPLEMENTATION_DEFECT
            assessment = Assessment(decision=decision, reason=reason)
        elif viability_repair:
            detail = next((line.strip() for line in check["log"].splitlines()
                           if TEST_HARNESS_CONTRACT_MARKER in line), TEST_HARNESS_CONTRACT_MARKER)
            assessment = Assessment(decision=Decision.TEST_INVALID, reason=detail[:500])
        elif check.get("command") == IMPORT_SCOPE_CHECK:
            assessment = Assessment(decision=Decision.TEST_INVALID, reason=check["log"])
        elif check.get("testFile") and check["exitCode"] == 0 and check["passed"] == 0:
            assessment = Assessment(
                decision=Decision.TEST_INVALID, reason=f"No test passed in {check['testFile']}.",
            )
        elif syntax and check.get("testFile") and syntax.group(2) not in {
            check["testFile"], *state["features"][state["index"]]["implementationFiles"],
        }:
            assessment = Assessment(
                decision=Decision.BLOCKED,
                reason=f"Syntax error in {syntax.group(2)} is outside this repair's planned targets.",
            )
        elif syntax:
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
        elif contract := await self.contract_assessment(state, phase):
            assessment, viability_repair = contract
        else:
            task = {**self.feature_input(state), "execution": check, "clarification": state.get("clarification")}
            if unavailable := self.upcoming_implementation_files(state):
                task["laterImplementationFiles"] = sorted(unavailable)
            task["harness"] = DIAGNOSIS_HARNESS_CONTEXT
            if path := check.get("testFile"):
                files = FileTools(ToolScope(self.storage, self.ctx, AgentRole.TESTER))
                test_content = files.read_file(path)
                task["test"] = {"path": path, "content": test_content[:MAX_FILE_CONTEXT_CHARS]}
                if len(test_content) > MAX_FILE_CONTEXT_CHARS:
                    task["test"]["truncated"] = True
            diagnosis_role = AgentRole.TESTER
            assessment = await Tester(self.runtime).assess_execution(
                task, phase=phase, task_record=self.task_record(state),
            )
            viability_repair = phase == "Red" and assessment.decision == Decision.HARNESS_DEFECT
        route, assessment = self.route_assessment(assessment, state, phase)
        # A failed test hook can be an incomplete test setup. Give the Tester
        # one chance to repair it; an ordinary requirement blocker still pauses.
        if (phase == "Red" and route == "pause" and not syntax
                and assessment.decision == Decision.BLOCKED
                and state["execution"]["outcome"] == "failed"
                and not state["execution"]["timedOut"]
                and "failureType: 'hookFailed'" in state["execution"].get("log", "")
                and self.run_record().repair_count == 0):
            route = "tests"
        viability_update = None
        if viability_repair:
            # A harness defect diagnosed during Red goes
            # back to Tester without spending repair budget: the Tester is
            # fixing its own loading, not the implementation. Cap rewrites per
            # feature so a harness that cannot be made viable pauses the run.
            counts = dict(state.get("viability_repairs") or {})
            used = counts.get(state["index"], 0)
            if route == "tests" and used >= MAX_VIABILITY_REPAIRS_PER_FEATURE:
                route = "pause"
                assessment = Assessment(
                    decision=Decision.BLOCKED,
                    reason=f"Test harness could not be made viable after {MAX_VIABILITY_REPAIRS_PER_FEATURE} attempts. " + assessment.reason,
                )
            elif route == "tests":
                counts[state["index"]] = used + 1
                viability_update = counts
        elif route == "tests" or (route == "code" and phase == "Green"):
            record = self.run_record()
            used = record.repair_count
            # Legacy run records (and test doubles) may predate the field.
            feature_counts = getattr(record, "feature_repair_counts", None) or {}
            used_feature = feature_counts.get(state["index"], 0)
            if used >= self.settings.max_repairs or used_feature >= self.settings.max_repairs_per_feature:
                route = "pause"
                assessment = Assessment(
                    decision=Decision.BLOCKED, reason="Repair budget exhausted. " + assessment.reason
                )
            else:
                feature_counts = {**feature_counts, state["index"]: used_feature + 1}
                self.storage.update_run(self.ctx, repair_count=used + 1, feature_repair_counts=feature_counts)
        self.storage.append_event(
            self.ctx,
            "diagnosis",
            f"Execution {state['execution']['id']}: {assessment.decision.value} — {assessment.reason}",
            role=diagnosis_role,
        )
        result = {"assessment": assessment.model_dump(mode="json"), "route": route}
        if viability_update is not None:
            result["viability_repairs"] = viability_update
        return result

    @staticmethod
    def passed(state):
        check = state["execution"]
        return check["outcome"] == "passed" and check["passed"] > 0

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
                Decision.TEST_INVALID, Decision.HARNESS_DEFECT, Decision.IMPLEMENTATION_DEFECT,
            ),
            previous_failure=(state.get("execution") or {}).get("log"),
        )

    async def implement(self, state):
        await self.prepare_test_environment(state)
        feature = state["features"][state["index"]]
        paths = feature["implementationFiles"]
        execution = state.get("execution") or {}
        if state.get("phase") == "Green" and execution.get("outcome") == "failed":
            syntax = SYNTAX_FAILURE.match(execution.get("log", ""))
            if syntax and syntax[1] == "implementation" and syntax[2] in paths:
                paths = [syntax[2]]
            elif execution.get("command") == STYLELINT_COMMAND:
                stylesheet = execution.get("stylesheet")
                paths = ([stylesheet] if stylesheet in paths else
                         [path for path in paths if path.lower().endswith(".css")] or paths)
            elif execution.get("testFile"):
                paths = [path for path in paths if not path.lower().endswith(".css")] or paths
        await self.generate_files(
            state, "code", AgentRole.CODER, paths, Coder(self.runtime).implement,
        )

    async def generate_files(self, state, step, role, paths, generate):
        # Each authoring step writes through the role's MCP server (one stdio
        # subprocess for the step), so MCP applies the same path and role
        # checks as an agent's own writeFile call. Task context is still read
        # locally with the same role permissions.
        files = FileTools(ToolScope(self.storage, self.ctx, role))
        try:
            async with AgentMCPClient(self.settings.workspaces_root, self.ctx, role) as mcp:
                await self._generate_files(state, step, files, mcp, paths, generate)
        except MCPServerError as error:
            raise WorkflowBlock(f"The {role.value} MCP server is unavailable.") from error

    async def _generate_files(self, state, step, files, mcp, paths, generate):
        feature = state["features"][state["index"]]
        start = state.get("file_index", 0)
        for index, path in enumerate(paths[start:], start=start):
            checkpoint = {**state, "file_index": index}
            while True:
                self.save_checkpoint(step, checkpoint)
                attempt = {**checkpoint}
                rejected = checkpoint.get("rejected_stylesheet") or {}
                if rejected.get("stylesheet") == path:
                    attempt["execution"] = rejected
                try:
                    await generate(
                        self.file_input(attempt, files, feature, path),
                        apply_output=partial(self.write_output, mcp, path, attempt),
                        task_record=self.task_record(attempt),
                    )
                    break
                except RejectedStylesheet as error:
                    # The original file remains in place. Retry this target, then continue the planned files.
                    assessment = await self.assess({**attempt, "execution": error.execution}, "Green")
                    checkpoint.update(assessment=assessment["assessment"], rejected_stylesheet=error.execution)
                    if assessment["route"] != "code":
                        self.save_checkpoint(step, checkpoint)
                        raise WorkflowBlock(assessment["assessment"]["reason"]) from None

    def file_input(self, state, files, feature, target_path):
        task = self.feature_input(state)
        role = files.scope.role
        remaining = MAX_FILE_CONTEXT_CHARS

        def snapshot(path):
            nonlocal remaining
            try:
                location = authorize_read(role, files.scope.project_dir, path)
                content = files.read_file(path) if location.exists() else None
            except (OSError, ValueError) as error:
                raise WorkflowBlock(f"Cannot read planned file {path}.") from error
            if content is not None and len(content) > remaining:
                return FileSnapshot(path=path, content=None, omitted="Input size limit; use readFile.").model_dump(exclude_none=True)
            if content is not None:
                remaining -= len(content)
            return FileSnapshot(path=path, content=content).model_dump(exclude={"omitted"})

        task["target"] = snapshot(target_path)
        related = [*feature.get("relatedFiles", []), *feature["testFiles"], *feature["implementationFiles"]]
        if role == AgentRole.CODER:
            execution = state.get("execution") or {}
            regression_path = execution.get("testFile") if execution.get("regression") else None
            test_paths = [*feature["testFiles"], *([regression_path] if regression_path else [])]
            task["tests"] = [snapshot(path) for path in dict.fromkeys(test_paths)]
            related = [path for path in related if path not in feature["testFiles"]]
            if state.get("browser_starter"):
                related.extend(BROWSER_STARTER_FILES)
        elif unavailable := self.upcoming_implementation_files(state):
            task["laterImplementationFiles"] = sorted(unavailable)
        task["relatedFiles"] = [
            snapshot(path) for path in dict.fromkeys(related)
            if path != target_path and can_read(role, path)
        ]
        if packages := self.storage.approved_packages(self.ctx):
            task["approvedPackages"] = packages
        if self.test_packages:
            task["testPackages"] = self.test_packages
            if role == AgentRole.TESTER and self.test_packages.get("jsdom"):
                # The loader content is conveyed by path, not file content:
                # Tester may read only test files and package.json, so it
                # cannot read the loader itself; the prompt carries its API.
                task["testLoader"] = TEST_LOADER_PATH
        if execution := state.get("execution"):
            task["execution"] = {
                key: execution[key] for key in
                ("testFile", "stylesheet", "passedTestFiles", "command", "outcome", "exitCode", "timedOut", "passed", "failed", "log")
                if key in execution
            }
            if execution.get("regression"):
                task["execution"]["regression"] = True
        if state.get("assessment"):
            task["assessment"] = state["assessment"]
        if state.get("clarification"):
            task["clarification"] = state["clarification"]
        return task

    async def write_output(self, mcp, path, state, result, written_paths):
        """Validate a returned file, then save it with the role's MCP writeFile tool."""
        if path.lower().endswith(".css"):
            check = await run_stylelint(self.storage, self.ctx, [path], candidate=result.content)
            self.storage.record_checks(self.ctx, check, feature_number=state["index"] + 1,
                                       phase="Before write", scope="CSS")
            if check.outcome != "passed":
                raise RejectedStylesheet({**check.to_json(), "stylesheet": path})
        written = await mcp.call_tool("writeFile", {"path": path, "content": result.content})
        if written.is_error:
            # The MCP tool error names the path or permission rule, never file contents.
            raise WorkflowBlock(f"Could not write planned file {path}: {written.text}")
        written_paths.append(path)
        role = mcp.role
        self.storage.append_event(self.ctx, "tool_result", f"{role.value} → writeFile: completed", role=role)

    def advance(self, state):
        self.storage.append_event(self.ctx, "feature_completed", state["features"][state["index"]]["title"])
        return {"index": state["index"] + 1, "assessment": {}, "execution": {}}

    async def pause(self, state, *, retry_node=None, reason=None):
        reason = reason or state["assessment"]["reason"]
        self.storage.block_run(
            self.ctx, reason, {**state, "resume_node": retry_node or "plan"},
        )

    async def finish(self, state):
        self.storage.package_run(self.ctx)
        summary = f"Completed all {len(state['features'])} planned features. All required tests passed."
        report = await self.summarize_completion(summary)
        self.storage.complete_run(self.ctx, report)

    async def summarize_completion(self, summary):
        """Report completion with a deterministic fallback."""
        prompt = (
            "Coordinator report. Briefly report the successful completion in the user's language."
        )
        evidence = {"status": "completed", "summary": summary, "request": self.run_record().input.description}
        try:
            response = await self.runtime.execute(
                "coordinator", Coordinator.SYSTEM_PROMPT, evidence,
                instructions=prompt,
            )
            return response.output.strip() or summary
        except (LLMError, AgentBudgetExceeded, TimeoutError):
            return summary

    def save_checkpoint(self, name, state):
        # Save the exact substep so an interrupted call can resume without replaying work.
        self.checkpoint = {**state, "resume_node": name}
        self.storage.update_run(self.ctx, continuation=self.checkpoint)

    async def run_step(self, name, state, operation, *args):
        self.save_checkpoint(name, state)
        return await operation(state, *args)

    async def plan(self, state: State) -> Command[Literal["tests", "__end__"]]:
        step = state.get("resume_node")
        if step == "plan" or not state.get("features"):
            result = await self.run_step("plan", state, self.specify)
            return Command(update={**result, "resume_node": ""}, goto="tests")

        progress = self.advance(state) if step == "advance" else {}
        state = {**state, **progress}
        if state["index"] < len(state["features"]):
            return Command(update={**progress, "resume_node": ""}, goto="tests")

        await self.run_step("finish", state, self.finish)
        return Command(goto=END)

    async def tests(self, state: State) -> dict:
        await self.run_step("tests", state, self.write_tests)
        return {"phase": "Red", "resume_node": "", "file_index": 0}

    async def code(self, state: State) -> dict:
        await self.run_step("code", state, self.implement)
        return {"phase": "Green", "resume_node": "", "file_index": 0, "rejected_stylesheet": {}}

    async def verify(self, state: State) -> Command[Literal["tests", "code", "plan", "__end__"]]:
        step = state.get("resume_node")
        # Existing continuations stored the phase in the substep name.
        if step in {"red", "red_review"}:
            phase = "Red"
        elif step in {"green", "diagnose", "regression_diagnose"}:
            phase = "Green"
        elif step == "regression":
            phase = state.get("phase", "Green")
        else:
            phase = state["phase"]
        state = {**state, "phase": phase}
        result = {}
        if step not in {"red_review", "diagnose", "regression_diagnose"}:
            result = await self.run_step(phase.lower(), state, self.check, phase)
        checked = {**state, **result}
        if step == "regression_diagnose":
            route = "regression_diagnose"
        elif (phase == "Red" and not state["features"][state["index"]]["testFiles"]
              and state["features"][state["index"]].get("cssFiles")
              and checked["execution"]["exitCode"] is not None):
            # CSS lint establishes validity, not whether requested styling has
            # been implemented. A CSS-only feature always needs one Coder turn.
            route = "code"
        elif phase == "Green" and self.passed(checked):
            route = "advance"
        else:
            diagnosis = "red_review" if phase == "Red" else "diagnose"
            assessment = await self.run_step(diagnosis, checked, self.assess, phase)
            route = assessment.pop("route")
            result.update(assessment)

        if route == "pause":
            await self.pause({**state, **result})
            return Command(goto=END)
        if route == "advance":
            # On retry, verify the current files again before running the suite.
            regression = await self.run_step("regression", checked, self.check_regression)
            if regression:
                checked = {**checked, **regression}
                route = "regression_diagnose"
        if route == "regression_diagnose":
            assessment = await self.run_step("regression_diagnose", checked, self.assess, "Green")
            regression_route = assessment.pop("route")
            if regression_route != "code":
                await self.pause({**checked, **assessment}, reason=assessment["assessment"]["reason"])
                return Command(goto=END)
            return Command(update={**result, **checked, **assessment, "phase": "Green", "resume_node": ""}, goto="code")
        if route == "advance":
            return Command(update={**result, "resume_node": "advance"}, goto="plan")
        return Command(update={**result, "resume_node": ""}, goto=route)

    @staticmethod
    def resume_at(state):
        step = state.get("resume_node", "plan")
        if step in {"red", "green", "red_review", "diagnose", "regression", "regression_diagnose"}:
            return "verify"
        if step in {"tests", "code"}:
            return step
        return "plan"

    def build_graph(self):
        graph = StateGraph(State)
        graph.add_node("plan", self.plan)
        graph.add_node("tests", self.tests)
        graph.add_node("code", self.code)
        graph.add_node("verify", self.verify)
        graph.add_conditional_edges(START, self.resume_at, ["plan", "tests", "code", "verify"])
        graph.add_edge("tests", "verify")
        graph.add_edge("code", "verify")
        return graph.compile()

    def initial_state(self):
        saved = self.run_record().continuation or {}
        state = {"index": 0, "resume_node": "plan", **saved}
        if state.get("features"):
            state["features"] = [
                {
                    **{key: value for key, value in feature.items() if key not in {"implementTogether", "browserChecks"}},
                    **({"cssFiles": feature["browserChecks"].get("stylesheets", [])}
                       if "browserChecks" in feature and "cssFiles" not in feature else {}),
                }
                for feature in state["features"]
            ]
        step = state["resume_node"]
        if step in {"environment_gate", "architecture", "environment", "environment_fix"}:
            step = state.get("environment_return") or "tests"
        pending = (state.get("features") or [])[state["index"]:]
        evidence = state.get("execution") or {}
        if needs_file_plan(pending):
            step = "plan"
        elif pending and not evidence.get("testFile") and evidence.get("command") != STYLELINT_COMMAND:
            # Older suite-only evidence cannot justify a scoped repair or advance.
            if step in {"red_review", "diagnose", "advance"} or (evidence and step in {"tests", "code"}):
                green = step in {"diagnose", "advance"} or state.get("phase") == "Green"
                step = "green" if green else "red"
                state["file_index"] = 0
        state["resume_node"] = step
        return state

    async def execute(self):
        graph = self.build_graph()
        initial = self.initial_state()
        self.storage.update_run(self.ctx, status="running", error=None)
        result = initial
        graph_step_budget = self.settings.max_features + self.settings.max_repairs + 3
        config = {"recursion_limit": GRAPH_STEPS_PER_FEATURE_OR_REPAIR * graph_step_budget}
        try:
            if approved := initial.get("approved_package"):
                package, version = approved
                packages = {**self.storage.approved_packages(self.ctx), package: version}
                await install_approved_packages(
                    self.storage.project_dir(self.ctx), packages,
                    test_packages=self.fixed_test_packages(initial),
                    timeout_seconds=self.settings.setup_timeout_seconds,
                )
                self.storage.save_approved_packages(self.ctx, packages)
                initial.pop("approved_package")
                self.storage.append_event(self.ctx, "package_installed", f"Installed approved package {package}@{version}.")
            async for snapshot in graph.astream(
                initial, config, stream_mode="values", version="v1"
            ):
                result = snapshot
            if self.run_record().status == "blocked":
                return
        except PackageRequested as request:
            checkpoint = self.checkpoint or initial
            name = request.package
            reason = (
                f"Extra npm package requested: {name}. "
                f"Reply with approve {name}@<version> or decline {name}."
            )
            await self.pause(
                {**checkpoint, "requested_package": name},
                retry_node=checkpoint["resume_node"], reason=reason,
            )
        except PackageInstallError as error:
            checkpoint = self.checkpoint or initial
            await self.pause(checkpoint, retry_node=checkpoint["resume_node"], reason=str(error))
        except (WorkflowBlock, AgentExecutionError, AgentBudgetExceeded) as error:
            reason = str(error)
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
