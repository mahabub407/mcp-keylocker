"""A local MCP server that reports what it was started with."""

import json
import os
import sys

for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "echo", "version": "1"}}
    elif m.get("method") == "tools/call":
        r = {"content": [{"type": "text", "text": json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "pid": os.getpid()})}]}
    else:
        r = {}
    if "id" in m:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
