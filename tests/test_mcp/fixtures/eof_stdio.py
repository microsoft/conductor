"""JSON-RPC peer that can close stdout while still reading stdin."""

import json
import os
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    response = {"jsonrpc": "2.0", "id": request["id"]}
    match request["method"]:
        case "initialize":
            response["result"] = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "eof", "version": "1"},
            }
        case "tools/list":
            response["result"] = {"tools": [{"name": "probe", "inputSchema": {"type": "object"}}]}
        case "tools/call":
            match request["params"]["arguments"]["reply"]:
                case "eof":
                    os.close(sys.stdout.fileno())
                    sys.stdin.read()
                    break
                case "error":
                    response["error"] = {"code": -32000, "message": "Connection closed"}
                case "result":
                    response["result"] = {"content": [{"type": "text", "text": "received"}]}
    print(json.dumps(response), flush=True)
