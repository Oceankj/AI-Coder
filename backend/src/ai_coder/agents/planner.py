# Author: Ching Kao
# Student ID: 85768427
"""Planner output and acceptance criteria for a development request."""

from collections.abc import Collection
from functools import partial
from re import escape
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ai_coder.agents.music_tools import youtube_search_tool
from ai_coder.agents.planning_context import planner_files
from ai_coder.agents.runtime import AgentExecutionError
from ai_coder.models import AgentRole
from ai_coder.structured_types import NonBlankText, nonempty_array, nonnullable, require_one_field
from ai_coder.workspaces.browser import BROWSER_STARTER_FILES
from ai_coder.workspaces.browser_checks import BrowserChecks
from ai_coder.workspaces.permissions import TEST_FILE_SUFFIX, can_write
from ai_coder.workspaces.service import InvalidPathError, validate_relative_path


TestPath = Annotated[str, Field(json_schema_extra={"pattern": escape(TEST_FILE_SUFFIX) + "$"})]


class Feature(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, json_schema_extra=partial(
        require_one_field, testFiles=nonempty_array, browserChecks=nonnullable,
    ))

    title: NonBlankText
    criteria: list[NonBlankText] = Field(min_length=1)
    testFiles: list[TestPath] = Field(
        description=f"Unique Node test paths ending in {TEST_FILE_SUFFIX}. Empty for browser-only features.",
    )
    implementationFiles: list[NonBlankText] = Field(
        min_length=1, description="Unique project-relative application paths. Exclude tests and managed dependency files.",
    )
    relatedFiles: list[NonBlankText] = Field(default_factory=list, description="Project-relative context paths.")
    publicInterface: NonBlankText | None = Field(
        default=None,
        description="Public exports, signatures or DOM selectors this feature reads, preserves or adds.",
    )
    browserChecks: BrowserChecks | None = None


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    spec: NonBlankText
    features: list[Feature] = Field(min_length=1)
    browserApp: bool = Field(default=False, description="True when the user needs a browser page.")

    @property
    def is_browser_app(self):
        return self.browserApp or any(feature.browserChecks for feature in self.features) or any(
            path.lower().endswith(".html") for feature in self.features for path in feature.implementationFiles
        )


def _validate_plan(plan: Plan, *, limit: int, pending_count: int | None, existing_files: Collection[str]) -> None:
    if len(plan.features) > limit:
        raise AgentExecutionError(f"Planner must return at most {limit} features.")
    if pending_count is not None and len(plan.features) != pending_count:
        raise AgentExecutionError(f"Planner must return exactly {pending_count} pending features in order.")
    available_paths = set(existing_files)
    for feature in plan.features:
        available_paths.update(feature.testFiles)
        available_paths.update(feature.implementationFiles)
    if plan.is_browser_app and "index.html" not in existing_files:
        available_paths.update(BROWSER_STARTER_FILES)
    for feature in plan.features:
        if not (feature.testFiles or feature.browserChecks):
            raise AgentExecutionError("Planner must assign Node test files or browser checks to each feature.")
        if len(set(feature.testFiles)) != len(feature.testFiles):
            raise AgentExecutionError("Planner testFiles must be unique per feature.")
        if len(set(feature.implementationFiles)) != len(feature.implementationFiles):
            raise AgentExecutionError("Planner implementationFiles must be unique per feature.")
        for path in feature.testFiles:
            if not _plan_path(path, "testFiles").endswith(TEST_FILE_SUFFIX):
                raise AgentExecutionError(f"Planner testFiles must end in {TEST_FILE_SUFFIX}.")
        for path in feature.implementationFiles:
            if not can_write(AgentRole.CODER, _plan_path(path, "implementationFiles")):
                raise AgentExecutionError("Planner implementationFiles must exclude tests and managed dependency paths.")
        for path in feature.relatedFiles:
            _plan_path(path, "relatedFiles")
            if path not in available_paths:
                raise AgentExecutionError(f"Planner relatedFiles contains an unknown path: {path!r}.")
    if plan.is_browser_app and "index.html" not in existing_files:
        planned = {path for feature in plan.features for path in feature.implementationFiles}
        if "app.js" not in {*existing_files, *planned} and "index.html" not in planned:
            raise AgentExecutionError("Plan app.js or index.html to connect the browser feature to the starter page.")


def _plan_path(path: str, field: str) -> str:
    try:
        return validate_relative_path(path)
    except InvalidPathError as error:
        raise AgentExecutionError(f"Planner {field}: {error}") from None


class Planner:
    SYSTEM_PROMPT = (
        "You are the Planner. Define public interfaces and testable behavior for native HTML, CSS, JavaScript and node:test."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def specify(self, payload, limit, *, existing_paths=(), project_files=None, task_record=None):
        files = []
        if project_files is not None:
            request = payload["request"]
            text = " ".join([request["description"], *request["requirements"], payload.get("clarification") or ""])
            files = await planner_files(project_files, existing_paths, text)
        payload = {**payload, "files": files}
        pending_count = len(payload["pendingFeatures"]) if "pendingFeatures" in payload else None
        validate_output = partial(
            _validate_plan, limit=limit, pending_count=pending_count, existing_files=existing_paths,
        )
        youtube_api_key = self.runtime.settings.youtube_api_key
        response = await self.runtime.execute(
            AgentRole.PLANNER, self.SYSTEM_PROMPT, payload,
            instructions="Planner. Cover the request in "
            + (f"exactly {pending_count} ordered features. " if pending_count is not None else f"at most {limit} ordered features. ")
            + "Use project-relative paths such as test/app.test.js, without a ./ prefix. "
            f"Every testFiles path must end in {TEST_FILE_SUFFIX}. List unique testFiles and implementationFiles per feature. "
            "List relatedFiles only when needed. Exclude tests and managed npm files from implementationFiles. "
            "Default to one test file per feature. Each feature must be testable using its own targets and "
            "existing or earlier dependencies. Keep UI and behavior together if the same test needs both. "
            "Use files.snippets and files.referencedBy to inspect existing code and direct callers. Read more with readFile as needed. "
            "Reuse the actual source and test paths. Include dependencies in relatedFiles and record the relevant existing "
            "exports or selectors in publicInterface for Tester. Use .cjs or .mjs only for implementation modules "
            "when an explicit format is needed. "
            "For browser UI set browserApp and specify DOM selectors, a callable initializer and storage keys when needed. "
            "Use browserChecks for stylesheet loading and objective computed CSS requirements on index.html. "
            "Omit it for other criteria. "
            "Allow equivalent computed values unless the user requires a specific style. Use an empty testFiles list "
            "for browser-only features, and give Coder the files needed to pass each browser check. "
            "Without a root index.html, the starter supplies index.html with #app, an ES module app.js, and styles.css. "
            "If neither index.html nor app.js already exists, plan at least one of those files for a browser project. "
            "Use the starter's app.js for new browser behavior, or follow the actual entry module in existing HTML. "
            "If pendingFeatures is present, assign paths in order. Otherwise, on clarification revise only the current feature.",
            stage="Planner",
            schema=Plan, validate_output=validate_output, use_file_tools=project_files is not None,
            task_record=task_record, tools=[youtube_search_tool(youtube_api_key)] if youtube_api_key else None,
        )
        return response.output
