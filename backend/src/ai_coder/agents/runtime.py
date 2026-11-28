# Author: Ching Kao
# Student ID: 85768427
"""Execute one bounded agent conversation; return output or interruption evidence."""

import asyncio
import json
from dataclasses import dataclass

from langchain.agents import create_agent
from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from ai_coder.agents.gateway_model import GatewayModel
from ai_coder.agents.tools import bounded_tools, file_tools
from ai_coder.llm.errors import LLMError
from ai_coder.models import AgentRole, TaskFeature


MAX_AGENT_MODEL_CALLS = 10
MAX_AGENT_TOOL_CALLS = 12
MAX_CONSECUTIVE_TOOL_ERRORS = 3
AGENT_GRAPH_RECURSION_LIMIT = 2 * MAX_AGENT_MODEL_CALLS + 4


class AgentBudgetExceeded(RuntimeError):
    """One agent used its bounded model or tool allowance."""


class AgentBudget:
    def __init__(self):
        self.model_calls = 0
        self.tool_calls = 0
        self.consecutive_tool_errors = 0

    def use_model(self):
        if self.model_calls >= MAX_AGENT_MODEL_CALLS:
            raise AgentBudgetExceeded(f"Agent exceeded {MAX_AGENT_MODEL_CALLS} model calls in one step.")
        self.model_calls += 1

    def use_tool(self):
        if self.tool_calls >= MAX_AGENT_TOOL_CALLS:
            raise AgentBudgetExceeded(f"Agent exceeded {MAX_AGENT_TOOL_CALLS} tool calls in one step.")
        self.tool_calls += 1

    def tool_result(self, name: str, *, failed: bool):
        self.consecutive_tool_errors = self.consecutive_tool_errors + 1 if failed else 0
        if self.consecutive_tool_errors >= MAX_CONSECUTIVE_TOOL_ERRORS:
            raise AgentBudgetExceeded(
                f"Tool calls failed {MAX_CONSECUTIVE_TOOL_ERRORS} times without a successful tool call "
                f"(last: {name}). "
                "Check the tool result before trying again."
            )


async def invoke(model, prompt, messages, tools, timeout):
    agent = create_agent(model=model, tools=tools, system_prompt=prompt)
    async with asyncio.timeout(timeout):
        state = await agent.ainvoke(
            {"messages": messages}, {"recursion_limit": AGENT_GRAPH_RECURSION_LIMIT}
        )
    return state["messages"]


class AgentExecutionError(RuntimeError):
    """An invocation did not satisfy its requested execution contract."""


class AgentInterrupted(RuntimeError):
    """Files were written before a provider error; the workflow decides recovery."""

    def __init__(self, error, *, role, written_paths):
        super().__init__(f"Agent interrupted ({error.code}).")
        self.error = error
        self.role = role
        self.written_paths = list(written_paths)


@dataclass
class TaskRecord:
    """Recording metadata supplied by the caller, never inferred from model input."""

    plan: str | None = None
    feature: TaskFeature | None = None
    repair: bool = False
    previous_failure: str | None = None


@dataclass
class AgentResponse:
    output: object
    messages: list

    @property
    def metadata(self):
        """Aggregate model usage, including calls whose tools returned directly."""
        replies = [m for m in self.messages if isinstance(m, AIMessage) and "usage" in m.response_metadata]
        if not replies:
            raise AgentExecutionError("Agent returned no model response metadata.")
        metadata = dict(replies[-1].response_metadata)
        usage = [m.response_metadata["usage"] for m in replies]
        metadata["usage"] = {
            key: sum(value[key] for value in usage) if all(value[key] is not None for value in usage) else None
            for key in usage[0]
        }
        return {key: metadata[key] for key in ("usage", "model", "resolvedModel", "timing")}


class AgentRuntime:
    """Execute independent conversations, optionally scoped to a development run."""

    def __init__(self, *, gateway, provider, settings, context=None, storage=None, request_id=None):
        self.gateway = gateway
        self.settings = settings
        self.context = context
        self.provider = provider
        self.storage = storage
        self.request_id = request_id

    def create_model(self, role):
        return GatewayModel(
            gateway=self.gateway, provider=self.provider, context=self.context,
            # Gateway role identifies run records; unscoped conversations remain chat calls.
            role=role if self.context is not None else None,
            budget=AgentBudget(), request_id=self.request_id,
        )

    async def execute(self, role, prompt, payload=None, *, messages=None, tools=None, stage=None,
                      schema=None, validate_output=None, writable=False, use_file_tools=False,
                      write_only=None, task_record=None):
        if payload is not None and messages is not None:
            raise ValueError("Supply either a payload or conversation messages.")
        if use_file_tools and (self.context is None or self.storage is None):
            raise ValueError("Workspace file tools require a run context and storage.")
        record_task = self.context is not None and stage is not None
        if record_task and self.storage is None:
            raise ValueError("Scoped agent tasks require storage for lifecycle records.")
        if task_record is not None and (self.context is None or self.storage is None):
            raise ValueError("Task metadata requires a run context and storage.")

        history = messages if messages is not None else [("user", json.dumps(payload))]
        written_paths = []
        if record_task:
            task = task_record or TaskRecord()
            self.storage.update_run(self.context, active_role=role)
            self.storage.append_event(self.context, "role_started", stage, role=role)
            self.storage.publish_task(
                self.context, role, prompt, plan=task.plan, feature=task.feature,
                repair=task.repair, previous_failure=task.previous_failure,
            )

        try:
            model = self.create_model(role)
            parser = PydanticOutputParser(pydantic_object=schema) if schema else None
            if parser:
                prompt += "\n" + parser.get_format_instructions()
            async with file_tools(
                self.settings, self.context, role, self.storage, budget=model.budget,
                written_paths=written_paths if writable else None,
                enabled=use_file_tools, write_only=write_only,
            ) as workspace_tools:
                try:
                    messages = await invoke(
                        model, prompt, history,
                        [*bounded_tools(tools or [], model.budget), *workspace_tools],
                        self.settings.agent_timeout_seconds,
                    )
                except LLMError as error:
                    if not written_paths:
                        raise
                    raise AgentInterrupted(error, role=role, written_paths=written_paths) from error
            if writable and not written_paths:
                raise AgentExecutionError(
                    f"{role.value.capitalize()} finished without writing a permitted project file."
                )
            summary = messages[-1].text
            output = parser.parse(summary) if parser else summary
            if validate_output is not None:
                validate_output(output)
        except (Exception, asyncio.CancelledError) as error:
            if record_task:
                self._record_failure(role, error, written_paths)
            raise
        else:
            if record_task:
                features = []
                if role == AgentRole.PLANNER:
                    features = [
                        {"title": feature.title, "description": "\n".join(feature.criteria)}
                        for feature in output.features
                    ]
                summary = output.model_dump_json() if isinstance(output, BaseModel) else output
                self.storage.submit_result(
                    self.context, role, summary=summary, artifact_paths=written_paths,
                    outcome="success", features=features,
                )
            return AgentResponse(output=output, messages=messages)

    def _record_failure(self, role, error, written_paths):
        # Provider, parser and tool exceptions may contain secrets or model content.
        if isinstance(error, AgentInterrupted):
            kind = "agent_interrupted"
            summary = f"{role.value} wrote {len(written_paths)} file(s); interrupted ({error.error.code})."
        elif isinstance(error, asyncio.CancelledError):
            kind, summary = "agent_cancelled", "Agent execution cancelled."
        else:
            kind = "agent_failed"
            code = error.code if isinstance(error, LLMError) else type(error).__name__
            summary = f"Agent execution stopped ({code})."
        self.storage.submit_result(
            self.context, role, summary=summary, artifact_paths=written_paths, outcome="failure",
        )
        self.storage.append_event(self.context, kind, summary, role=role)
