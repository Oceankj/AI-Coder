# Author: Ching Kao
# Student ID: 85768427
"""Translate LangChain model messages through the shared LLM gateway."""

from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from ai_coder.config import Provider
from ai_coder.models import AgentRole, RunContext


class GatewayModel(BaseChatModel):
    gateway: Any = Field(exclude=True)
    budget: Any = Field(exclude=True)
    provider: Provider
    context: RunContext | None = None
    role: AgentRole | Literal["coordinator"] | None = None
    request_id: str | None = None

    @property
    def _llm_type(self):
        return "ai-coder-gateway"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[convert_to_openai_tool(tool)["function"] for tool in tools], **kwargs)

    def _generate(self, *args, **kwargs):
        raise NotImplementedError("Use the async model interface.")

    async def _agenerate(self, messages, stop=None, run_manager=None, tools=None, response_format=None, **kwargs):
        self.budget.use_model()
        instructions, history = [], []
        for msg in messages:
            if isinstance(msg, SystemMessage):
                instructions.append(msg.text)
                continue
            item = {"role": "user", "content": msg.text}
            if isinstance(msg, AIMessage):
                item["role"] = "assistant"
                if "providerContent" in msg.additional_kwargs:
                    item["providerContent"] = msg.additional_kwargs["providerContent"]
            elif isinstance(msg, ToolMessage):
                item.update(role="tool", name=msg.name, toolCallId=msg.tool_call_id)
            history.append(item)
        options = {"response_schema": response_format["json_schema"]["schema"]} if response_format else {}
        response = await self.gateway.complete(
            history,
            system_instruction="\n".join(instructions),
            provider=self.provider,
            context=self.context,
            role=self.role,
            request_id=self.request_id,
            tools=tools,
            **options,
        )
        ai = AIMessage(
            content=response["message"]["content"],
            tool_calls=response.get("toolCalls", []),
            additional_kwargs={k: response[k] for k in ("providerContent",) if k in response},
            response_metadata={k: response[k] for k in ("model", "resolvedModel", "usage", "timing")},
        )
        return ChatResult(generations=[ChatGeneration(message=ai)])
