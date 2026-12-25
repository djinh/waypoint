"""Write the tools' input schemas, as the mcp library makes them, to src/waypoint/mcp_schemas.json for the slim
MCP server (stdio_mcp.py). Run it after changing a tool's arguments; a test tells when it is needed.

    python scripts/freeze_schemas.py
"""

import json
import os
from pathlib import Path

os.environ["WAYPOINT_MCP"] = "old"
from waypoint import mcp_server  # noqa: E402

tools = mcp_server.build(mcp_server.WaypointClient("http://127.0.0.1", "x"), "x")._tool_manager.list_tools()
path = Path(mcp_server.__file__).with_name("mcp_schemas.json")
path.write_text(json.dumps({t.name: t.parameters for t in tools}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"{len(tools)} tools in {path.name}")
