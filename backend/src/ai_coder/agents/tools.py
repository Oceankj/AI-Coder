# Author: Ching Kao
# Student ID: 85768427
"""Bounded LangChain tools and structured file responses."""

from langchain_core.tools import StructuredTool, tool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ai_coder.mcp.tools.files import MAX_FILE_BYTES
from ai_coder.structured_types import NonBlankText


class FileContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: NonBlankText = Field(
        description=f"Complete nonblank text of the single target file, at most {MAX_FILE_BYTES} UTF-8 bytes.",
    )

    @field_validator("content")
    @classmethod
    def validate_size(cls, content: str) -> str:
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"File content exceeds {MAX_FILE_BYTES} UTF-8 bytes.")
        return content


class FileSnapshot(BaseModel):
    path: str
    content: str | None
    omitted: str | None = None


def has_omitted_file_context(task: dict) -> bool:
    """Enable readFile only when the workflow hit its context budget."""
    snapshots = (task.get("target", {}), *task.get("tests", ()), *task.get("relatedFiles", ()))
    return any(snapshot.get("omitted") for snapshot in snapshots)

def bounded_tools(tools, budget):
    """Apply the invocation budget to injected tools such as chat run commands."""
    def adapt(tool):
        async def execute(**arguments):
            budget.use_tool()
            try:
                result = await tool.ainvoke(arguments)
            except Exception:
                budget.tool_result(tool.name, failed=True)
                raise
            budget.tool_result(tool.name, failed=False)
            return result

        return StructuredTool.from_function(
            name=tool.name, description=tool.description, args_schema=tool.args_schema,
            coroutine=execute, return_direct=tool.return_direct,
        )

    return [adapt(tool) for tool in tools]


def file_read_tool(mcp, budget):
    """Expose the role's MCP readFile tool to the model.

    `mcp` is an open AgentMCPClient bound to the agent's run and role, so the
    read goes over stdio to that role's MCP server, which applies the path and
    role permissions.
    """

    @tool("readFile")
    async def read_file(path: NonBlankText) -> str:
        """Read essential context missing from the task through the role's file permissions."""
        budget.use_tool()
        result = await mcp.call_tool("readFile", {"path": path})
        budget.tool_result("readFile", failed=result.is_error)
        return f"Tool error: {result.text}" if result.is_error else result.text

    return read_file
