"""A remote server made with the official Python SDK, behind a key check. Usage: sdk_server.py PORT KEY"""

import sys

import anyio
import uvicorn
from mcp.server.mcpserver import Context, MCPServer

s = MCPServer("sdk-remote")


@s.tool()
def add(a: int, b: int) -> int:
    return a + b


@s.tool()
async def slow(n: int, ctx: Context) -> str:
    for i in range(n):
        await ctx.report_progress(i, n)
        await anyio.sleep(0.05)
    return "done"


inner = s.streamable_http_app()
want = b"Bearer " + sys.argv[2].encode()


async def app(scope, receive, send):
    if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") != want:
        await send({"type": "http.response.start", "status": 401, "headers": []})
        await send({"type": "http.response.body", "body": b"no"})
        return
    await inner(scope, receive, send)


uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
