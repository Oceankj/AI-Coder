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
from ai_coder.structured_types import NonBlankText
from ai_coder.workspaces.browser import BROWSER_STARTER_FILES
from ai_coder.workspaces.permissions import TEST_FILE_SUFFIX, can_write
from ai_coder.workspaces.service import InvalidPathError, validate_relative_path


TestPath = Annotated[str, Field(json_schema_extra={"pattern": escape(TEST_FILE_SUFFIX) + "$"})]
StylesheetPath = Annotated[str, Field(pattern=r"\.css$")]


class FeatureChecks(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    testFiles: list[TestPath] = Field(description="Node test files that verify feature behavior.")
    stylesheets: list[StylesheetPath] = Field(description="Local CSS files checked by Stylelint.")


class ExportSpec(BaseModel):
    """One public function in the feature contract that tests call and Coder must export."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    module: NonBlankText = Field(description="Project-relative module that exports the name, such as app.js.")
    name: str = Field(pattern=r"^[A-Za-z_$][\w$]*$", description="Exact exported JavaScript identifier.")
    signature: NonBlankText = Field(description="Parameters and return value, such as (songs, options) -> Song[].")


class Feature(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: NonBlankText
    criteria: list[NonBlankText] = Field(min_length=1)
    checks: FeatureChecks = Field(
        description="Use [] for unused check types. Include at least one test or browser check per feature.",
    )
    implementationFiles: list[NonBlankText] = Field(
        min_length=1, description="Unique project-relative application paths. Exclude tests and managed dependency files.",
    )
    relatedFiles: list[NonBlankText] = Field(default_factory=list, description="Project-relative context paths.")
    publicInterface: NonBlankText | None = Field(
        default=None,
        description="Public exports, signatures or DOM selectors this feature reads, preserves or adds.",
    )
    exports: list[ExportSpec] = Field(
        default_factory=list,
        description="Every function this feature's tests call, with the exact name and module that exports it.",
    )

    @property
    def has_css_checks(self) -> bool:
        return bool(self.checks.stylesheets)

    def to_handoff(self) -> dict:
        handoff = self.model_dump(exclude={"checks"}, exclude_none=True)
        handoff["testFiles"] = self.checks.testFiles
        if self.has_css_checks:
            handoff["cssFiles"] = self.checks.stylesheets
        return handoff


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    spec: NonBlankText
    features: list[Feature] = Field(min_length=1)
    browserApp: bool = Field(default=False, description="True when the user needs a browser page.")

    @property
    def is_browser_app(self):
        return self.browserApp or any(feature.has_css_checks for feature in self.features) or any(
            path.lower().endswith(".html") for feature in self.features for path in feature.implementationFiles
        )


def _validate_plan(plan: Plan, *, limit: int, pending_count: int | None, existing_files: Collection[str]) -> None:
    if len(plan.features) > limit:
        raise AgentExecutionError(f"Planner must return at most {limit} features.")
    if pending_count is not None and len(plan.features) != pending_count:
        raise AgentExecutionError(f"Planner must return exactly {pending_count} pending features in order.")
    if plan.is_browser_app and "index.html" not in existing_files:
        # The starter page always imports root app.js. Each feature must wire
        # its behavior there until a feature replaces the entry page.
        custom_entry = next(
            (index for index, feature in enumerate(plan.features)
             if "index.html" in feature.implementationFiles), len(plan.features),
        )
        for feature in plan.features[:custom_entry]:
            if "app.js" not in feature.implementationFiles:
                feature.implementationFiles.append("app.js")
    available_paths = set(existing_files)
    for feature in plan.features:
        available_paths.update(feature.checks.testFiles)
        available_paths.update(feature.implementationFiles)
    if plan.is_browser_app and "index.html" not in existing_files:
        available_paths.update(BROWSER_STARTER_FILES)
    available_css = set(existing_files)
    if plan.is_browser_app and "index.html" not in existing_files:
        available_css.update(BROWSER_STARTER_FILES)
    for feature in plan.features:
        # available_css holds existing files plus this and earlier features' targets.
        exported_modules = available_css | set(feature.implementationFiles)
        declared = set()
        for item in feature.exports:
            module = _plan_path(item.module, "exports.module")
            if module not in exported_modules:
                raise AgentExecutionError(
                    f"Planner exports module {module!r} must exist or be an implementation file "
                    "of this feature or an earlier feature."
                )
            if (module, item.name) in declared:
                raise AgentExecutionError("Planner exports must be unique per feature.")
            declared.add((module, item.name))
        test_files = feature.checks.testFiles
        if not (test_files or feature.has_css_checks):
            raise AgentExecutionError(f"Planner feature {feature.title!r} requires at least one test or CSS file check.")
        if len(set(test_files)) != len(test_files):
            raise AgentExecutionError("Planner testFiles must be unique per feature.")
        if len(set(feature.implementationFiles)) != len(feature.implementationFiles):
            raise AgentExecutionError("Planner implementationFiles must be unique per feature.")
        for path in test_files:
            if not _plan_path(path, "testFiles").endswith(TEST_FILE_SUFFIX):
                raise AgentExecutionError(f"Planner testFiles must end in {TEST_FILE_SUFFIX}.")
        for path in feature.implementationFiles:
            if not can_write(AgentRole.CODER, _plan_path(path, "implementationFiles")):
                raise AgentExecutionError("Planner implementationFiles must exclude tests and managed dependency paths.")
        available_css.update(feature.implementationFiles)
        for path in feature.relatedFiles:
            _plan_path(path, "relatedFiles")
        # relatedFiles is optional reading context, not a file creation plan.
        # A guessed path cannot be read; discard it without blocking a valid plan.
        feature.relatedFiles = [path for path in feature.relatedFiles if path in available_paths]
        for path in feature.checks.stylesheets:
            _plan_path(path, "stylesheets")
            if path not in available_css:
                raise AgentExecutionError(f"Planner stylesheet {path!r} must exist or be created by this feature or an earlier feature.")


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
            + "Include a nonempty top-level spec describing the requested application and its public interfaces. "
            "Use project-relative paths such as test/app.test.js, without a ./ prefix. "
            f"Every testFiles path must end in {TEST_FILE_SUFFIX}. List unique testFiles and implementationFiles paths per feature. "
            "List relatedFiles only when needed and only when the path is in the existing files inventory, "
            "another feature's implementationFiles or testFiles, or the browser starter. "
            "Omit guessed paths from relatedFiles. Exclude tests and managed npm files from implementationFiles. "
            "Default to one test file per feature. Each feature must be testable using its own targets and "
            "existing or earlier dependencies. Keep UI and behavior together if the same test needs both. "
            "Use files.snippets and files.referencedBy to inspect existing code and direct callers. Read more with readFile as needed. "
            "Reuse the actual source and test paths. Include dependencies in relatedFiles and record the relevant existing "
            "exports or selectors in publicInterface for Tester. "
            "List in exports every function the feature's tests call, with its exact name, the module that "
            "exports it and its signature; Tester calls only these names and Coder must export them. "
            "Use .cjs or .mjs only for implementation modules "
            "when an explicit format is needed. "
            "For browser UI set browserApp and specify DOM selectors, a callable initializer and storage keys when needed. "
            "Fill checks.testFiles for user interactions and other behavior. "
            "List CSS files to validate with Stylelint in checks.stylesheets. Do not invent browser style assertions. "
            "Use [] for unused check types. Give Coder the files needed to pass each check. "
            "Without a root index.html, the starter supplies index.html with #app, styles.css, "
            "and app.js exporting init(mount). The page calls init(#app) on load. "
            "For a new browser project, init(mount) renders the page and does not return a service object. "
            "Public functions must be named exports from root app.js, which may re-export feature modules. "
            "Until a planned index.html replaces the starter page, each feature must work through root app.js. "
            "The backend adds root app.js to those features' targets if you omit it. "
            "Use the starter's app.js for new browser behavior, or follow the actual entry module in existing HTML. "
            "If pendingFeatures is present, assign paths in order. Otherwise, on clarification revise only the current feature.",
            stage="Planner",
            schema=Plan, validate_output=validate_output, use_file_tools=project_files is not None,
            task_record=task_record, tools=[youtube_search_tool(youtube_api_key)] if youtube_api_key else None,
        )
        return response.output
