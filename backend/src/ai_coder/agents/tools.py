# Author: Ching Kao
# Student ID: 85768427
"""Adapt scoped MCP file tools to LangChain, with bounded use."""

from contextlib import asynccontextmanager

from langchain_core.tools import StructuredTool

from ai_coder.mcp.client import AgentMCPClient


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


@asynccontextmanager
async def file_tools(settings, context, role, storage, *, budget, written_paths=None,
                     enabled=True, write_only=None):
    if not enabled:
        yield []
        return
    allowed = {"listFiles", "readFile"}
    if written_paths is not None:
        allowed.add("writeFile")
    async with AgentMCPClient(settings.workspaces_root, context, role) as client:

        def adapt(spec):
            async def execute(**arguments):
                budget.use_tool()
                if (spec.name == "writeFile" and write_only is not None
                        and arguments.get("path") not in write_only):
                    budget.tool_result(spec.name, failed=True)
                    return "Tool error: This step may write only package.json."

                result = await client.call_tool(spec.name, arguments)
                if spec.name == "writeFile" and not result.is_error:
                    written_paths.append(arguments["path"])
                    # The project viewer polls this event to refresh the file list.
                    storage.append_event(
                        context, "tool_result", f"{role.value} → writeFile: completed", role=role,
                    )
                budget.tool_result(spec.name, failed=result.is_error)
                text = f"Tool error: {result.text}" if result.is_error else result.text
                return text

            return StructuredTool.from_function(
                name=spec.name, description=spec.description,
                args_schema=spec.input_schema, coroutine=execute,
            )

        yield [adapt(spec) for spec in await client.list_tools() if spec.name in allowed]
