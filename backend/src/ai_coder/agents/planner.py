# Author: Ching Kao
# Student ID: 85768427
"""Planner output and acceptance criteria for a development request."""

from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from ai_coder.agents.runtime import AgentExecutionError
from ai_coder.models import AgentRole
from ai_coder.workspaces.permissions import can_write
from ai_coder.workspaces.service import validate_relative_path


class Feature(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1)
    criteria: list[str] = Field(min_length=1)
    testFiles: list[str] = Field(min_length=1)
    implementationFiles: list[str] = Field(min_length=1)
    relatedFiles: list[str] = Field(default_factory=list)
    implementTogether: bool = False


class Plan(BaseModel):
    spec: str = Field(min_length=1)
    features: list[Feature] = Field(min_length=1)
    browserApp: bool = Field(default=False, description="True when the user needs a browser page.")

    @property
    def is_browser_app(self):
        return self.browserApp or any(
            path.lower().endswith(".html") for feature in self.features for path in feature.implementationFiles
        )


def _validate_plan(plan: Plan, *, limit: int, pending_count: int | None, existing_files: list[str]) -> None:
    if len(plan.features) > limit:
        raise ValueError("Planner exceeded the feature limit.")
    if pending_count is not None and len(plan.features) != pending_count:
        raise ValueError("Planner must assign targets for every pending feature.")
    for feature in plan.features:
        for role, paths in (
            (AgentRole.TESTER, feature.testFiles),
            (AgentRole.CODER, feature.implementationFiles),
        ):
            if len(set(paths)) != len(paths) or any(
                not can_write(role, validate_relative_path(path)) for path in paths
            ):
                raise ValueError(f"Planner returned invalid or duplicate {role.value} target paths.")
        for path in feature.relatedFiles:
            validate_relative_path(path)
    if plan.is_browser_app and "index.html" not in existing_files:
        planned = {path for feature in plan.features for path in feature.implementationFiles}
        if "app.js" not in {*existing_files, *planned} and "index.html" not in planned:
            raise AgentExecutionError("Plan app.js or index.html to connect the browser feature to the starter page.")


class Planner:
    SYSTEM_PROMPT = (
        "You are the Planner. Define observable behavior, public interfaces and testable acceptance "
        "criteria for native HTML/CSS/JavaScript and node:test. Plan within that stack. Tester and Coder use your plan as the shared contract. Follow the task instructions "
        "and return the requested output format."
    )

    def __init__(self, runtime):
        self.runtime = runtime

    async def specify(self, payload, limit, *, task_record=None):
        pending_count = len(payload["pendingFeatures"]) if "pendingFeatures" in payload else None
        validate_output = partial(
            _validate_plan, limit=limit, pending_count=pending_count, existing_files=payload.get("existingFiles", []),
        )
        response = await self.runtime.execute(
            AgentRole.PLANNER, self.SYSTEM_PROMPT, payload,
            instructions="Planner. Specify observable JS behavior, module paths and public interfaces. "
            f"Plan at most {limit} ordered features with testable acceptance criteria."
            " List exact relative testFiles (*.test.js) and implementationFiles for each feature."
            " List relatedFiles only when their contents are needed. Default to one test file per feature."
            " Set implementTogether only when multiple implementation targets need coordinated edits."
            " Use .cjs or .mjs for explicit module formats without editing package.json."
            " Include every requested behavior, including empty-input and persistence requirements."
            " Set browserApp for an app with a browser UI. If there is no root index.html, the workflow creates "
            "index.html, styles.css and app.js. The starter index.html loads app.js as an ES module and provides "
            "#app as the mount element. Plan app.js for browser behavior and include index.html or styles.css "
            "when you need to change their starter contents. Plan the entry page explicitly for static sites."
            " For browser apps specify concrete DOM selectors, the storage key, and a consistent module format"
            " in the spec so Tester and Coder share one public contract. Browser tests can use the workflow's"
            " built-in jsdom test dependency. Specify a callable UI initializer for DOM tests."
            " Group related behavior into cohesive product features; writing tests is part of each feature,"
            " not a separate feature."
            " Preserve and extend existing files when present; do not plan a replacement project."
            " If pendingFeatures is present, assign paths to those existing features in order."
            " Otherwise, on clarification revise only the current feature.",
            stage="Planner",
            schema=Plan, validate_output=validate_output, task_record=task_record,
        )
        return response.output
