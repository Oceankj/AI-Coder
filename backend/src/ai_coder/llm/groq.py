# Author: Ching Kao
# Student ID: 85768427
"""Groq chat completions behind the shared LLM gateway."""

import asyncio
import json
import re
from asyncio import sleep
from collections.abc import Callable
from contextlib import asynccontextmanager
from itertools import islice
from math import ceil
from time import monotonic, perf_counter

import httpx

from ai_coder.config import Provider
from ai_coder.llm.errors import LLMError

MAX_RATE_LIMIT_RETRIES = 2
MAX_INVALID_TOOL_CALL_RETRIES = 1
GPT_OSS_COMPLETION_TOKENS = 4096
GROQ_REQUEST_INTERVAL_SECONDS = 60


class GroqPacer:
    """Space actual HTTP attempts across the runs owned by one backend."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._next_request = 0.0

    @asynccontextmanager
    async def request_slot(self, on_wait: Callable[[int], None] | None):
        async with self._lock:
            while (remaining := self._next_request - monotonic()) > 0:
                if on_wait is not None:
                    on_wait(ceil(remaining))
                await sleep(remaining)
            try:
                yield
            finally:
                self._next_request = monotonic() + GROQ_REQUEST_INTERVAL_SECONDS

    def defer(self, seconds: float) -> None:
        self._next_request = max(self._next_request, monotonic() + seconds)


class GroqAdapter:
    name = Provider.GROQ

    def __init__(
        self, *, api_key: str, model: str, timeout_seconds: float,
        pacer: GroqPacer | None = None, on_wait: Callable[[int], None] | None = None,
    ):
        self._api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self._pacer = pacer if pacer is not None else GroqPacer()
        self._on_wait = on_wait

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    async def configuration(self) -> dict:
        return {"provider": self.name, "configured": self.configured, "model": self.model}

    def call_metadata(self) -> dict:
        return {}

    def set_api_key(self, key: str) -> None:
        self._api_key = key

    async def complete(
        self, messages: list[dict], *, system_instruction: str, tools: list[dict] | None = None,
        response_schema: dict | None = None, json_object: bool = False, tool_retry_feedback: bool = False,
    ) -> dict:
        if not self.configured:
            raise LLMError(409, "GROQ_KEY_REQUIRED", "Configure a Groq API key to call the model.")
        started = perf_counter()
        history = [{"role": "system", "content": system_instruction}]
        history.extend(_chat_message(message) for message in messages)
        payload = {"model": self.model, "messages": history}
        if response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": response_schema},
            }
        elif json_object:
            payload["response_format"] = {"type": "json_object"}
        if self.model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            # The provider's default completion cap can be consumed entirely by
            # reasoning, leaving an empty reply before the model writes a tool call.
            payload.update(reasoning_effort="low", max_completion_tokens=GPT_OSS_COMPLETION_TOKENS)
        elif self.model == "qwen/qwen3.8-27b":
            payload.update(reasoning_effort="none", reasoning_format="hidden", max_completion_tokens=4096)
        if tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in tools]
            # Groq's default sampling repeatedly produced malformed tool-call JSON
            # for the Planner. Lower sampling kept the same request valid.
            payload["temperature"] = 0.2

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            provider_elapsed = 0.0
            pacing_elapsed = 0.0
            api_calls = 0
            invalid_tool_call_retries = 0
            rate_limit_retries = 0
            try:
                while True:
                    queued = perf_counter()
                    async with self._pacer.request_slot(self._on_wait):
                        sent = perf_counter()
                        pacing_elapsed += sent - queued
                        api_calls += 1
                        try:
                            async with asyncio.timeout(self.timeout_seconds):
                                response = await client.post(
                                    "https://api.groq.com/openai/v1/chat/completions",
                                    headers={"Authorization": f"Bearer {self._api_key}"},
                                    json=payload,
                                )
                        finally:
                            provider_elapsed += perf_counter() - sent
                    if (tools and invalid_tool_call_retries < MAX_INVALID_TOOL_CALL_RETRIES
                            and _tool_use_failed(response)):
                        payload = {**payload, "temperature": 0.1}
                        if tool_retry_feedback:
                            payload.update(_tool_retry(response, history, tools))
                        invalid_tool_call_retries += 1
                        continue
                    delay = _rate_limit_delay(response)
                    if rate_limit_retries < MAX_RATE_LIMIT_RETRIES and delay is not None:
                        rate_limit_retries += 1
                        self._pacer.defer(delay)
                        continue
                    break
            except (TimeoutError, httpx.TimeoutException):
                raise LLMError(504, "GROQ_TIMEOUT", "Groq timed out. Please try again.") from None
            except httpx.RequestError:
                raise LLMError(502, "GROQ_UNAVAILABLE", "Could not reach Groq.") from None
        timing = {
            "providerMs": round(provider_elapsed * 1000, 2),
            "pacingMs": round(pacing_elapsed * 1000, 2),
            "adapterMs": round((perf_counter() - started) * 1000, 2),
        }
        metadata = {**timing, "providerStatus": response.status_code}
        if invalid_tool_call_retries:
            metadata["invalidToolCallRetries"] = invalid_tool_call_retries
        if not response.is_success:
            raise _provider_error(response, metadata)
        try:
            result = _completion(response.json(), self.model)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise LLMError(502, "GROQ_INVALID_REPLY", "Groq returned an unreadable response.", metadata=metadata) from None
        if not result["message"]["content"].strip() and not result.get("toolCalls"):
            raise LLMError(502, "GROQ_EMPTY_REPLY", "Groq returned no text or tool calls.", metadata=metadata)
        result["usage"]["apiCalls"] = api_calls
        return {**result, "timing": timing, "invalidToolCallRetries": invalid_tool_call_retries}


def _tool_use_failed(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        error = response.json()["error"]
    except (ValueError, KeyError, TypeError):
        return False
    return isinstance(error, dict) and (
        error.get("code") == "tool_use_failed" or error.get("failed_generation") is not None
    )


def _tool_retry(response: httpx.Response, history: list[dict], tools: list[dict]) -> dict:
    error = response.json()["error"]
    failed = error.get("failed_generation")
    schemas = {tool["name"]: tool.get("parameters", {}) for tool in tools}
    tool_name = None
    if isinstance(failed, str):
        prefix, brace, tail = failed.partition("{")
        tool_name = next((part for part in re.findall(r"[\w-]+", prefix) if part in schemas), None)
        failed = brace + tail

    problem = "Groq could not parse or validate the tool call."
    try:
        arguments = _decode_tool_arguments(failed)
        if isinstance(arguments, dict):
            name = arguments.get("name") or arguments.get("tool_name")
            for field in ("arguments", "attempted_arguments", "parameters", "input"):
                if field in arguments:
                    if isinstance(name, str) and name in schemas:
                        tool_name = name
                    arguments = _decode_tool_arguments(arguments[field])
                    break
        if tool_name and isinstance(arguments, dict):
            schema = schemas[tool_name]
            issues = list(islice(_argument_issues(arguments, schema, schema.get("$defs", {})), 8))
            if issues:
                problem = f"The tool arguments did not match the schema: {', '.join(issues)}."
    except json.JSONDecodeError as exc:
        problem = f"The tool arguments were invalid JSON: {exc.msg} at line {exc.lineno}, column {exc.colno}."
    except RecursionError:
        problem = "The tool arguments were nested too deeply."
    if not failed and "json" in str(error.get("message", "")).lower():
        problem = "Groq could not parse the tool arguments as JSON."

    action = f"the {tool_name} call" if tool_name else "the rejected tool call"
    guidance = (
        f"{problem} It was rejected before execution. Regenerate only {action}, with a single valid JSON object "
        "matching its parameter schema. Encode quotes, backslashes, and newlines inside string values. "
        "Use the existing tool results and do not repeat any completed calls."
    )
    choice = {"type": "function", "function": {"name": tool_name}} if tool_name else "required"
    # The rejected response never produced a valid call ID. Continue from the last valid history.
    return {"messages": [*history, {"role": "user", "content": guidance}], "tool_choice": choice}


def _decode_tool_arguments(value):
    if isinstance(value, str) and value.strip():
        return json.JSONDecoder().raw_decode(value.lstrip())[0]
    return value


def _argument_issues(value, schema: dict, definitions: dict, path: str = ""):
    reference = schema.get("$ref", "")
    if reference.startswith("#/$defs/"):
        schema = definitions.get(reference.removeprefix("#/$defs/"), {})
    kind = schema.get("type")
    container = {"object": dict, "array": list, "string": str}.get(kind) if isinstance(kind, str) else None
    if container is not None and not isinstance(value, container):
        yield f"{path or 'arguments'} must be a JSON {kind}"
        return
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                yield f"missing {path}.{key}" if path else f"missing {key}"
        if schema.get("additionalProperties") is False and value.keys() - properties.keys():
            yield f"{path or 'arguments'} contains unsupported fields"
        for key, property_schema in properties.items():
            if key in value:
                yield from _argument_issues(value[key], property_schema, definitions, f"{path}.{key}" if path else key)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            yield from _argument_issues(item, schema["items"], definitions, f"{path}[{index}]")
    if "enum" in schema and value not in schema["enum"]:
        yield f"{path or 'the value'} must use an allowed option"


def _rate_limit_delay(response: httpx.Response) -> float | None:
    if response.status_code != 429:
        return None
    value = response.headers.get("retry-after") or response.headers.get("x-ratelimit-reset-tokens")
    if not value:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s?", value)
    if not match:
        return None
    delay = float(match.group(1))
    return delay + 0.25 if delay <= GROQ_REQUEST_INTERVAL_SECONDS else None


def _chat_message(message: dict) -> dict:
    if message["role"] == "tool":
        return {"role": "tool", "tool_call_id": message["toolCallId"], "content": message["content"]}
    if "providerContent" in message:
        return message["providerContent"]
    return {"role": message["role"], "content": message["content"]}


def _completion(data: dict, model: str) -> dict:
    message = data["choices"][0]["message"]
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("Invalid message content")
    usage = data.get("usage") or {}
    result = {
        "message": {"role": "assistant", "content": content or ""},
        "model": model,
        "resolvedModel": data.get("model") or model,
        "usage": {
            "apiCalls": 1,
            "inputTokens": usage.get("prompt_tokens"),
            "outputTokens": usage.get("completion_tokens"),
            "totalTokens": usage.get("total_tokens"),
        },
    }
    if message.get("tool_calls"):
        calls = []
        for call in message["tool_calls"]:
            function = call["function"]
            arguments = json.loads(function["arguments"])
            if not isinstance(arguments, dict) or not isinstance(call["id"], str) or not isinstance(function["name"], str):
                raise ValueError("Invalid tool call")
            calls.append({"name": function["name"], "id": call["id"], "args": arguments})
        result["toolCalls"] = calls
        result["providerContent"] = {"role": "assistant", "content": content, "tool_calls": message["tool_calls"]}
    return result


def _provider_error(response: httpx.Response, metadata: dict) -> LLMError:
    status = response.status_code
    if status == 429:
        try:
            message = response.json().get("error", {}).get("message", "")
        except (ValueError, AttributeError):
            message = ""
        # Keep a closed diagnostic vocabulary; never persist the raw provider body.
        dimension = next((name for name in ("tokens per day", "tokens per minute", "requests per day", "requests per minute")
                          if name in str(message).lower()), "rate limit")
        metadata = {**metadata, "providerErrorType": dimension.replace(" ", "_")}
        for label in ("Limit", "Used", "Requested"):
            match = re.search(rf"\b{label}\s+(\d+)", str(message))
            if match:
                metadata[f"rateLimit{label}"] = int(match.group(1))
    if status == 400:
        try:
            error = response.json()["error"]
        except (ValueError, KeyError, TypeError):
            error = {}
        if _tool_use_failed(response):
            return LLMError(
                502, "GROQ_TOOL_CALL_INVALID",
                "Groq could not generate a valid tool call. Try the request again.",
                metadata={**metadata, "providerErrorType": "tool_use_failed"},
            )
        return LLMError(
            502, "GROQ_BAD_REQUEST",
            "Groq rejected the model request. Check its model and tool settings.",
            metadata={**metadata, "providerErrorType": "invalid_request"},
        )
    errors = {
        401: (401, "GROQ_KEY_INVALID", "Groq rejected the API key."),
        403: (403, "GROQ_ACCESS_DENIED", "Groq denied access to this request."),
        404: (502, "GROQ_MODEL_NOT_FOUND", "Check GROQ_MODEL and the models available to your account."),
        429: (429, "GROQ_RATE_LIMIT", "Groq's quota or rate limit was reached."),
        504: (504, "GROQ_TIMEOUT", "Groq timed out. Please try again."),
    }
    fallback = (502, "GROQ_UNAVAILABLE", "Groq could not complete this request.")
    return LLMError(*errors.get(status, fallback), metadata=metadata)
