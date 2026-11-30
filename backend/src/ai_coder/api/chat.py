"""Start the Groq generation workflow through the existing Canvas chat entry point."""

from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, SecretStr

from ai_coder.api.errors import ApiError, invalid_input
from ai_coder.api.runs import GenerationRuns, USAGE_KEYS

router = APIRouter(prefix="/api/chat")


class Credentials(BaseModel):
    provider: str = "groq"
    apiKey: SecretStr


class ModelChoice(BaseModel):
    model: Literal["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=100_000)


class ChatRequest(BaseModel):
    provider: str = "groq"
    workspaceId: str | None = None
    runId: str | None = None
    messages: list[Message] = Field(min_length=1, max_length=51)


def configuration(generation: GenerationRuns) -> dict:
    return {
        "provider": "groq", "supportedProviders": ["groq"],
        "model": generation.settings.groq_model, "configured": bool(generation.settings.groq_api_key),
    }


def require_groq(provider: str) -> None:
    if provider != "groq":
        raise ApiError(400, "PROVIDER_UNSUPPORTED", "This generation backend supports Groq.")


@router.get("/config")
async def chat_config(request: Request):
    return configuration(request.app.state.generation)


@router.post("/config")
async def configure_chat(body: Credentials, request: Request):
    require_groq(body.provider)
    key = body.apiKey.get_secret_value().strip()
    if not key:
        raise invalid_input("A Groq API key is required.")
    generation = request.app.state.generation
    generation.settings = replace(generation.settings, groq_api_key=key)
    return configuration(generation)


@router.post("/model")
async def set_model(body: ModelChoice, request: Request):
    generation = request.app.state.generation
    generation.settings = replace(generation.settings, groq_model=body.model)
    return configuration(generation)


@router.post("")
async def start_generation(body: ChatRequest, request: Request):
    require_groq(body.provider)
    if body.workspaceId is None:
        raise ApiError(400, "WORKSPACE_REQUIRED", "Create or select a workspace to generate an application.")
    message = body.messages[-1]
    if message.role != "user" or not message.content.strip():
        raise invalid_input("The final message must contain a user prompt.")

    generation = request.app.state.generation
    if body.runId is not None:
        generation.storage.run(body.workspaceId, body.runId)
    record = generation.start(body.workspaceId, message.content)
    return {
        "runId": record["id"], "status": record["status"], "model": generation.settings.groq_model,
        "message": {"role": "assistant", "content": "Generation started. Follow the progress in this workspace."},
        "usage": dict.fromkeys(USAGE_KEYS, 0),
    }
