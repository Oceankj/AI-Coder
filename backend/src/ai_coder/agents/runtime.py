# Author: Ching Kao
# Student ID: 85768427
"""Execute one bounded agent conversation; return output or interruption evidence."""

import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import dataclass
from inspect import isawaitable

from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy, StructuredOutputError
from langchain_core.messages import AIMessage
from pydantic import BaseModel, ValidationError

from ai_coder.agents.gateway_model import GatewayModel
from ai_coder.agents.tools import bounded_tools, file_read_tool
from ai_coder.llm.errors import LLMError
from ai_coder.mcp.client import AgentMCPClient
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


async def invoke(model, prompt, messages, tools, timeout, *, response_format=None):
    agent = create_agent(model=model, tools=tools, system_prompt=prompt, response_format=response_format)
    async with asyncio.timeout(timeout):
        state = await agent.ainvoke(
            {"messages": messages}, {"recursion_limit": AGENT_GRAPH_RECURSION_LIMIT}
        )
    return state


class AgentExecutionError(RuntimeError):
    """An invocation did not satisfy its requested execution contract."""


def _structured_output_error(schema, error):
    source = getattr(error, "source", None)
    while source is not None and not isinstance(source, ValidationError):
        source = source.__cause__
    if isinstance(source, ValidationError):
        issue = source.errors(include_input=False, include_context=False)[0]
        location = issue["loc"][:-1] if issue["type"] == "extra_forbidden" else issue["loc"]
        if location and location[0] in schema.model_fields:
            path = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in location)
            return f"{schema.__name__}{path} failed validation ({issue['type']})."
        return f"{schema.__name__} response failed validation ({issue['type']})."
    return f"{schema.__name__} response failed validation ({type(error).__name__})."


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


def _task_messages(payload, instructions):
    if instructions is not None:
        payload = {**(payload or {}), "instructions": instructions}
    return [("user", json.dumps(payload))]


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

    async def execute(
        self, role, system_prompt, payload=None, *, instructions=None, messages=None, tools=None,
        stage=None, schema=None, validate_output=None, use_file_tools=False,
        task_record=None, apply_output=None,
    ):
        if messages is not None and (payload is not None or instructions is not None or schema is not None):
            raise ValueError("Supply either a task or conversation messages.")
        if use_file_tools and (self.context is None or self.storage is None):
            raise ValueError("Workspace file tools require a run context and storage.")
        record_task = self.context is not None and stage is not None
        if record_task and self.storage is None:
            raise ValueError("Scoped agent tasks require storage for lifecycle records.")
        if task_record is not None and (self.context is None or self.storage is None):
            raise ValueError("Task metadata requires a run context and storage.")

        if record_task:
            self._start_task(role, stage, instructions or system_prompt, task_record or TaskRecord())

        written_paths = []
        try:
            model = self.create_model(role)
            history = messages if messages is not None else _task_messages(payload, instructions)
            available = bounded_tools(tools or [], model.budget)

            options = {}
            if schema is not None:
                options["response_format"] = ProviderStrategy(schema, strict=True)
            async with AsyncExitStack() as stack:
                if use_file_tools:
                    # Workspace file reads go through this role's MCP server
                    # (stdio subprocess); it stops when the conversation ends.
                    mcp = await stack.enter_async_context(
                        AgentMCPClient(self.settings.workspaces_root, self.context, role)
                    )
                    available.append(file_read_tool(mcp, model.budget))
                try:
                    state = await invoke(
                        model, system_prompt, history, available, self.settings.agent_timeout_seconds, **options,
                    )
                except StructuredOutputError as error:
                    raise AgentExecutionError(_structured_output_error(schema, error)) from None

            replies = state["messages"]
            if schema is None:
                output = replies[-1].text
            else:
                output = state.get("structured_response")
                if output is None:
                    raise AgentExecutionError(f"Agent did not submit a {schema.__name__} response.")

            if validate_output is not None:
                validate_output(output)
            if apply_output is not None:
                applied = apply_output(output, written_paths)
                if isawaitable(applied):
                    await applied
        except (Exception, asyncio.CancelledError) as error:
            if record_task:
                self._record_failure(role, error, written_paths)
            raise

        if record_task:
            self._record_success(role, output, written_paths, applied=apply_output is not None)
        return AgentResponse(output=output, messages=replies)

    def _start_task(self, role, stage, instructions, task: TaskRecord):
        self.storage.update_run(self.context, active_role=role)
        self.storage.append_event(self.context, "role_started", stage, role=role)
        self.storage.publish_task(
            self.context, role, instructions, plan=task.plan, feature=task.feature,
            repair=task.repair, previous_failure=task.previous_failure,
        )

    def _record_success(self, role, output, written_paths, *, applied):
        features = []
        if role == AgentRole.PLANNER:
            features = [
                {"title": feature.title, "description": "\n".join(feature.criteria)}
                for feature in output.features
            ]

        if applied:
            summary = f"Wrote {', '.join(written_paths)}."
        elif isinstance(output, BaseModel):
            summary = output.model_dump_json()
        else:
            summary = output
        self.storage.submit_result(
            self.context, role, summary=summary, artifact_paths=written_paths,
            outcome="success", features=features,
        )

    def _record_failure(self, role, error, written_paths):
        # Provider, parser and tool exceptions may contain secrets or model content.
        if isinstance(error, asyncio.CancelledError):
            kind, summary = "agent_cancelled", "Agent execution cancelled."
        else:
            kind = "agent_failed"
            code = error.code if isinstance(error, LLMError) else type(error).__name__
            summary = f"Agent execution stopped ({code})."
        self.storage.submit_result(
            self.context, role, summary=summary, artifact_paths=written_paths, outcome="failure",
        )
        self.storage.append_event(self.context, kind, summary, role=role)
