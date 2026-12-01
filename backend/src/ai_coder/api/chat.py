# Author: Ching Kao
# Student ID: 85768427
"""Chat entry point and local provider configuration."""
import asyncio
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from ai_coder.config import GroqModel, Provider
from ai_coder.agents.coordinator import Coordinator
from ai_coder.agents.runtime import AgentBudgetExceeded, AgentRuntime
from ai_coder.api.errors import ApiError, not_found
from ai_coder.llm.errors import LLMError

router = APIRouter(prefix="/api/chat")

class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=20000)


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider = Provider.GEMINI
    workspaceId: str | None = None
    runId: str | None = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=51)

    @model_validator(mode="after")
    def conversation_order(self):
        if any(message.role != ("user" if index % 2 == 0 else "assistant") for index, message in enumerate(self.messages)) or self.messages[-1].role != "user":
            raise ValueError("Messages must alternate user/assistant and end with a user message.")
        if sum(len(message.content) for message in self.messages) > 100000:
            raise ValueError("Conversation is too long. Start a new chat.")
        return self


class KeyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider = Provider.GEMINI
    apiKey: SecretStr

    @field_validator("apiKey")
    @classmethod
    def valid_key(cls, value):
        key = value.get_secret_value().strip()
        if not key or len(key) > 512 or any(char.isspace() for char in key):
            raise ValueError("Enter a non-empty API key without spaces.")
        return SecretStr(key)


class GroqModelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: GroqModel


@router.get("/config")
async def get_config(request: Request, response: Response, provider: Provider = Provider.GEMINI):
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.llm.configuration(provider)


@router.post("/config")
async def set_config(body: KeyInput, request: Request, response: Response):
    llm = request.app.state.llm
    try:
        llm.set_api_key(body.provider, body.apiKey.get_secret_value())
    except LLMError as error:
        raise ApiError(error.status, error.code, str(error)) from None
    response.headers["Cache-Control"] = "no-store"
    return await llm.configuration(body.provider)


@router.post("/model")
async def set_groq_model(body: GroqModelInput, request: Request, response: Response):
    llm = request.app.state.llm
    llm.set_groq_model(body.model)
    response.headers["Cache-Control"] = "no-store"
    return await llm.configuration(Provider.GROQ)


@router.post("")
async def chat(body: ChatInput, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        if body.workspaceId and request.app.state.storage.get_workspace(body.workspaceId) is None:
            raise not_found()
        if body.runId and (not body.workspaceId or request.app.state.storage.get_run(body.workspaceId, body.runId) is None):
            raise not_found()
        return await _reply_until_disconnected(body, request)
    except LLMError as error:
        request.state.chat_error_code = error.code
        raise ApiError(error.status, error.code, str(error)) from None
    except AgentBudgetExceeded as error:
        request.state.chat_error_code = "AGENT_STEP_LIMIT"
        raise ApiError(503, "AGENT_STEP_LIMIT", str(error)) from None


async def coordinate(app, body: ChatInput, request_id):
    """Compose the chat role and translate its result into the HTTP contract."""
    runtime = AgentRuntime(
        gateway=app.llm, provider=body.provider, settings=app.settings, request_id=request_id,
    )
    coordinator = Coordinator(
        runtime=runtime, runs=app.runs, workspace_id=body.workspaceId, run_id=body.runId,
    )
    response, action = await coordinator.respond([(m.role, m.content) for m in body.messages])
    return {
        **response.metadata,
        "message": {"role": "assistant", "content": response.output},
        **action,
    }


async def _reply_until_disconnected(body: ChatInput, request: Request):
    async def wait_for_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    reply = asyncio.create_task(coordinate(request.app.state, body, getattr(request.state, "request_id", None)))
    disconnected = asyncio.create_task(wait_for_disconnect())
    try:
        await asyncio.wait({reply, disconnected}, return_when=asyncio.FIRST_COMPLETED)
        if reply.done():
            return reply.result()
        return Response(status_code=499, headers={"Cache-Control": "no-store"})
    finally:
        for task in (reply, disconnected):
            if not task.done():
                task.cancel()
        await asyncio.gather(reply, disconnected, return_exceptions=True)
