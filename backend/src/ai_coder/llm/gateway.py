# Author: Ching Kao
# Student ID: 85768427
"""The single model-call entry point for chat and run agents."""
import asyncio
from time import perf_counter
from uuid import uuid4

from ai_coder.config import Provider
from ai_coder.llm.adapter import ModelAdapter
from ai_coder.llm.errors import LLMError
from ai_coder.storage.records import JsonlRecords


class LLMGateway:
    def __init__(self, adapters: dict[Provider, ModelAdapter], records: JsonlRecords, *, request_id: str | None = None):
        self._adapters = adapters
        self._records = records
        self._request_id = request_id

    async def complete(
        self, messages: list[dict], *, system_instruction: str, provider: Provider,
        role: str | None = None,
        request_id: str | None = None, tools: list[dict] | None = None,
        response_schema: dict | None = None, json_object: bool = False,
    ) -> dict:
        adapter = self._adapters[provider]
        call_id = uuid4().hex
        fields = {
            "callId": call_id, "requestId": request_id or self._request_id or call_id,
            "caller": "agent" if role else "chat", "model": adapter.model,
            "provider": provider, "role": role,
            "messageCount": len(messages),
            "inputCharacters": sum(len(message["content"]) for message in messages),
            **adapter.call_metadata(),
        }
        started = perf_counter()
        await self._records.write({**fields, "event": "started"})
        try:
            options = {"tools": tools} if tools else {}
            if tools and role in {"coder", "tester"}:
                options["tool_retry_feedback"] = True
            if response_schema is not None:
                options["response_schema"] = response_schema
            elif json_object:
                options["json_object"] = True
            result = await adapter.complete(messages, system_instruction=system_instruction, **options)
        except asyncio.CancelledError:
            await self._records.write({**fields, "event": "cancelled", "durationMs": round((perf_counter() - started) * 1000, 2)})
            raise
        except Exception as original:
            error = _public_error(original, provider)
            await self._failure(fields, error, started)
            if isinstance(original, LLMError):
                raise
            raise error from None
        await self._records.write({
            **fields, "event": "completed", "status": 200,
            "durationMs": round((perf_counter() - started) * 1000, 2),
            "resolvedModel": result["resolvedModel"], **result["timing"], **result["usage"],
            **({"invalidToolCallRetries": result["invalidToolCallRetries"]} if result.get("invalidToolCallRetries") else {}),
        })
        return result

    async def _failure(self, fields: dict, error: LLMError, started: float) -> None:
        safe = {key: error.metadata[key] for key in ("providerStatus", "providerErrorType", "providerMs", "adapterMs", "pacingMs",
                "rateLimitLimit", "rateLimitUsed", "rateLimitRequested", "invalidToolCallRetries") if key in error.metadata}
        await self._records.write({**fields, "event": "failed", "status": error.status,
                                  "errorCode": error.code, "durationMs": round((perf_counter() - started) * 1000, 2), **safe})


def _public_error(error: Exception, provider: str) -> LLMError:
    """Keep provider errors; turn unexpected failures into safe API errors."""
    if isinstance(error, LLMError):
        return error
    if isinstance(error, TimeoutError):
        return LLMError(504, f"{provider.upper()}_TIMEOUT", f"{provider.capitalize()} took too long to respond. Please try again.")
    return LLMError(502, "LLM_UNAVAILABLE", "The AI service could not complete this request. Please try again.")
