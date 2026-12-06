"""Check that an installed azahar-mcp executable answers over stdio."""

import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(command: str) -> None:
    async with stdio_client(StdioServerParameters(command=command)) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert {"azahar_launch", "azahar_attach", "azahar_run_scenario", "azahar_native_input",
                    "azahar_wait_memory", "azahar_save_state", "azahar_load_state", "azahar_stop",
                    "azahar_calibrate_timing", "azahar_decompile_movie"} <= tools
            result = (await session.call_tool("azahar_status", {})).model_dump(by_alias=True)
            assert not result["isError"] and result["structuredContent"]["running"] is False
            print(f"Installed server responded over stdio with {len(tools)} tools.")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
