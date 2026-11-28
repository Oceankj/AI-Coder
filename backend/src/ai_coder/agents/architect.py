# Author: Ching Kao
# Student ID: 85768427
"""Technical environment plan and evidence-based project acceptance."""

from enum import StrEnum

from pydantic import BaseModel, Field

from ai_coder.models import AgentRole


class EnvironmentPlan(BaseModel):
    reason: str = Field(min_length=1)
    packages: dict[str, str] = Field(default_factory=dict)


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    REVISE_PLAN = "revise_plan"
    REVISE_CODE = "revise_code"
    REVISE_TESTS = "revise_tests"
    BLOCKED = "blocked"


class ProjectReview(BaseModel):
    decision: ReviewDecision
    reason: str = Field(min_length=1)


class Architect:
    def __init__(self, runtime):
        self.runtime = runtime

    async def design_environment(self, payload, *, task_record=None):
        response = await self.runtime.execute(
            AgentRole.ARCHITECT,
            "Architect environment. Decide from the request, spec, existing file names and "
            "package manifest supplied in the task. Choose only the "
            "registry npm packages required by this request and its Node tests; use explicit "
            "semver versions. Return an empty packages object when Node built-ins suffice. "
            "Do not request shell commands, install scripts, URLs, or a different runtime. "
            "The environment executor installs packages inside this workspace with scripts disabled.",
            payload,
            stage="Architect environment",
            schema=EnvironmentPlan, task_record=task_record,
            use_file_tools=False,
        )
        return response.output

    async def review_project(self, payload, *, task_record=None):
        response = await self.runtime.execute(
            AgentRole.ARCHITECT,
            "Architect acceptance. Compare the original request and every requirement with the "
            "planned features, project file contents, environment result, and recorded passing checks. "
            "Some large or non-text files may be omitted from fileContents. Approve only when the whole project is "
            "usable and covered by the evidence. If something is missing, return revise_plan, "
            "revise_code, or revise_tests with a specific repair reason. Return blocked only "
            "for a genuine external limitation or a question requiring the user. "
            "If tests skip required behavior or register conditionally, choose revise_tests before "
            "judging implementation; a passing check with missing coverage is insufficient. "
            "Do not claim an unobserved build or browser check passed.",
            payload,
            stage="Architect acceptance",
            schema=ProjectReview, task_record=task_record,
            use_file_tools=False,
        )
        return response.output
