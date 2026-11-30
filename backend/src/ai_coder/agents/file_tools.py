"""Run scoped file tools through the existing model gateway."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Annotated, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from ai_coder.config import Provider
from ai_coder.llm.gateway import LLMGateway
from ai_coder.workspaces.service import resolve_project_path, validate_relative_path

if TYPE_CHECKING:
    from ai_coder.checks import CheckResult

MAX_TOOL_ROUNDS = 12
MAX_READ_LINES = 80
File = TypeVar("File", bound=BaseModel)


def _validate_implementation_path(value: str) -> str:
    path = PurePosixPath(value.casefold())
    if {"test", "tests", "__tests__"}.intersection(path.parts[:-1]) or path.stem.endswith((".test", ".spec")):
        raise ValueError("The path must name an implementation file.")
    if {"node_modules", "__pycache__"}.intersection(path.parts[:-1]):
        raise ValueError("The path must name a project source file.")
    return value


ImplementationPath = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/)*[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.(?:mjs|js|cjs|html|css|json)$"),
    AfterValidator(_validate_implementation_path),
]


class ReadFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(description="A project-relative file path from the handoff.")
    start_line: int = Field(default=1, ge=1, description="First line to read, starting at 1.")
    end_line: int | None = Field(default=None, ge=1, description="Last line, inclusive. At most 80 lines are returned.")


async def complete_with_files(
    gateway: LLMGateway, *, role: str, provider: Provider, instruction: str, content: str,
    readable: dict[str, str] | None = None, write_model: type[File] | None = None,
) -> tuple[str, dict[str, File]]:
    tools = []
    if readable is not None:
        tools.append({
            "name": "read_file",
            "description": "Read a range of lines from a file in this run. Use next_line to continue if needed.",
            "parameters": ReadFile.model_json_schema(),
        })
    if write_model is not None:
        tools.append({
            "name": "write_file",
            "description": "Create or replace a file with its complete source. Only paths allowed for your role are writable.",
            "parameters": write_model.model_json_schema(),
        })

    messages = [{"role": "user", "content": content}]
    written: dict[str, File] = {}
    with TemporaryDirectory(prefix="ai-coder-agent-files-") as staging:
        for round_number in range(MAX_TOOL_ROUNDS + 1):
            result = await gateway.complete(
                messages, system_instruction=instruction, provider=provider, role=role, tools=tools,
            )
            calls = result.get("toolCalls")
            if not calls:
                reply = result["message"]["content"].strip()
                if reply.startswith("```json\n") and reply.endswith("\n```"):
                    reply = reply.removeprefix("```json\n").removesuffix("\n```")
                return reply, written

            if round_number == MAX_TOOL_ROUNDS:
                break
            messages.append({**result["message"], "providerContent": result["providerContent"]})
            for call in calls:
                output = _file_call(call, Path(staging), readable, write_model, written)
                messages.append({"role": "tool", "toolCallId": call["id"], "content": json.dumps(output, ensure_ascii=False)})
    raise ValueError(f"{role.capitalize()} exceeded the file tool round limit.")


def _file_call(
    call: dict, staging: Path, readable: dict[str, str] | None,
    write_model: type[File] | None, written: dict[str, File],
) -> dict:
    try:
        if call["name"] == "read_file" and readable is not None:
            request = ReadFile.model_validate(call["args"])
            path = validate_relative_path(request.path)
            if path in written:
                content = resolve_project_path(staging, path).read_text(encoding="utf-8")
            elif path in readable:
                content = readable[path]
            else:
                return {"error": "File is not available in this run."}
            lines = content.splitlines(keepends=True)
            start = request.start_line
            if request.end_line is not None and request.end_line < start:
                return {"error": "end_line must be at least start_line."}
            end = min(start + MAX_READ_LINES - 1, request.end_line or len(lines), len(lines))
            return {
                "path": path, "start_line": start, "total_lines": len(lines),
                "content": "".join(lines[start - 1:end]),
                "next_line": end + 1 if start <= end < len(lines) else None,
            }
        if call["name"] == "write_file" and write_model is not None:
            file = write_model.model_validate(call["args"])
            path = resolve_project_path(staging, file.path)
            name = file.path.casefold()
            for existing in (*written, *(readable or {})):
                other = existing.casefold()
                if existing != file.path and (
                    name == other or name.startswith(other + "/") or other.startswith(name + "/")
                ):
                    return {"error": "Path conflicts with an existing file."}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(file.content.encode("utf-8"))
            written[file.path] = file
            return {"path": file.path, "written": True}
    except (ValueError, OSError):
        return {"error": "Invalid file arguments or path for this role."}
    return {"error": "Tool is unavailable for this role."}


def summarize_failure(result: CheckResult, test_paths: list[str]) -> dict:
    failures = []
    for match in re.finditer(r"^not ok \d+ - ([^\n]{1,180})[^\n]*\n((?:[ \t].*\n)*)", result.log, re.MULTILINE):
        failure = {"test": match[1]}
        location = re.search(r"^  location: ['\"](.+?):(\d+):\d+['\"]$", match[2], re.MULTILINE)
        if location:
            for path in test_paths:
                if location[1] == path or location[1].endswith("/" + path):
                    failure.update(path=path, line=int(location[2]))
                    break
        code = re.search(r"^  code: ['\"]([A-Z][A-Z_0-9]+)['\"]$", match[2], re.MULTILINE)
        if code:
            failure["code"] = code[1]
        failures.append(failure)
        if len(failures) == 8:
            break
    summary = {"reason": result.reason, "codes": result.failure_codes, "failures": failures}
    if result.browser_checks:
        summary["browserFailures"] = [
            check.model_dump(by_alias=True) for check in result.browser_checks if check.outcome != "passed"
        ]
    return summary
