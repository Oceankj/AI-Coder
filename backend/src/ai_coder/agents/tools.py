# Author: Ching Kao
# Student ID: 85768427
"""Bounded LangChain tools and structured file responses."""

from langchain_core.tools import StructuredTool, tool
from pydantic import BaseModel, ConfigDict, Field

from ai_coder.mcp.tools.files import FileTools
from ai_coder.mcp.tools.scope import ToolScope
from ai_coder.workspaces.environment import PACKAGE_NAME, PackageRequested


class FileContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1)


class FileBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files: list[FileContent]


class FileSnapshot(BaseModel):
    path: str
    content: str | None
    omitted: str | None = None


def package_request_tool(test_packages):
    @tool("requestPackage")
    async def request_package(name: str) -> str:
        """Pause for user approval of one essential extra npm package by registry name."""
        if not PACKAGE_NAME.fullmatch(name):
            return "Supply one npm registry package name, without a version or subpath."
        if name in test_packages:
            return f"{name}@{test_packages[name]} is already available for Node tests."
        raise PackageRequested(name)

    return request_package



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


def file_read_tool(storage, context, role, budget):
    files = FileTools(ToolScope(storage, context, role))

    @tool("readFile")
    async def read_file(path: str) -> str:
        """Read essential context missing from the task through the role's file permissions."""
        budget.use_tool()
        try:
            content = files.read_file(path)
        except (OSError, ValueError) as error:
            budget.tool_result("readFile", failed=True)
            return f"Tool error: {error}"
        budget.tool_result("readFile", failed=False)
        return content

    return read_file
