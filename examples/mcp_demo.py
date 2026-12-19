"""Offline stdio sample for --mcp-config examples/mcp_demo.json."""

import json
import sys


TOOLS = [
    {"name": "text_stats", "description": "统计文本字符和行数，不读取文件。",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "default": "Hello CodeHarness"}},
                     "required": ["text"], "additionalProperties": False}},
    {"name": "add", "description": "将两个整数相加，返回计算结果。",
     "inputSchema": {"type": "object", "properties": {"a": {"type": "integer", "default": 20},
                                                       "b": {"type": "integer", "default": 22}},
                     "required": ["a", "b"], "additionalProperties": False}},
]


def respond(method, params):
    if method == "initialize":
        return {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                "serverInfo": {"name": "offline-demo", "version": "1.0"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "ping":
        return {}
    if method != "tools/call":
        raise KeyError(method)
    args = params["arguments"]
    if params["name"] == "add":
        text = str(args["a"] + args["b"])
    elif params["name"] == "text_stats":
        value = args["text"]
        text = f"{len(value)} 个字符，{len(value.splitlines())} 行"
    else:
        raise KeyError(params["name"])
    return {"content": [{"type": "text", "text": text}]}


if __name__ == "__main__":
    for raw in sys.stdin.buffer:
        request = json.loads(raw)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            reply["result"] = respond(request["method"], request.get("params", {}))
        except (KeyError, TypeError):
            reply["error"] = {"code": -32602, "message": "Invalid tool arguments"}
        print(json.dumps(reply), flush=True)
