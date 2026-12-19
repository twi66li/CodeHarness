"""Local MCP stdio client. Only an explicitly supplied config may start processes."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from threading import Timer
import time

from .tools import ToolError, test_subprocess_env


VERSION = "2025-11-25"


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass
class Server:
    name: str
    argv: list[str]
    cwd: Path
    env: dict[str, str]

    def identity(self):
        return fingerprint([self.name, self.argv, str(self.cwd), self.env])


def load_servers(path: Path | None, workspace: Path) -> dict[str, Server]:
    if path is None:
        return {}
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = config.get("mcpServers") if isinstance(config, dict) else None
    if not isinstance(entries, dict):
        raise ValueError("MCP 配置需要 mcpServers 对象。")
    servers = {}
    for name, item in entries.items():
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", name) or not isinstance(item, dict):
            raise ValueError("MCP 服务名只能包含 1–32 个字母、数字、下划线或短横线。")
        command, args, env = item.get("command"), item.get("args", []), item.get("env", {})
        if (item.get("type", "stdio") != "stdio" or not isinstance(command, str) or not command.strip()
                or not isinstance(args, list) or not all(isinstance(a, str) for a in args)
                or not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values())
                or not isinstance(item.get("cwd", ""), str)):
            raise ValueError(f"{name} 需要 stdio、command 字符串、args 字符串数组和可选的 env 对象。")
        cwd = (path.parent / item["cwd"]).resolve() if "cwd" in item else workspace
        servers[name] = Server(name, [sys.executable if command == "python" else command, *args], cwd, env)
    return servers


def tool_name(server, name):
    raw = f"mcp__{server}__{name}"
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", raw):
        return raw
    return re.sub(r"[^a-zA-Z0-9_-]", "_", raw)[:51] + "_" + fingerprint(raw)[:12]


class Client:
    def __init__(self, server, deadline):
        self.server = server
        self.deadline = deadline
        self.seq = 0
        self.process = None

    def __enter__(self):
        try:
            self.process = subprocess.Popen(
                self.server.argv, cwd=self.server.cwd, env={**test_subprocess_env(), **self.server.env},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, ValueError):
            raise ToolError(f"{self.server.name} 启动失败，请检查程序和工作目录。") from None
        try:
            result = self.request("initialize", {"protocolVersion": VERSION, "capabilities": {},
                                                 "clientInfo": {"name": "CodeHarness", "version": "0.1.0"}})
            if result.get("protocolVersion") not in {VERSION, "2025-06-18", "2025-03-26", "2024-11-05"}:
                raise ToolError("MCP 协议版本不兼容。")
            if not isinstance(result.get("capabilities"), dict) or "tools" not in result["capabilities"]:
                raise ToolError("MCP 服务未声明工具能力。")
            self.send({"method": "notifications/initialized"})
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        proc = self.process
        if proc is None:
            return
        self.process = None
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()

    def __exit__(self, *exc):
        self.close()

    def send(self, payload):
        wire = json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=False) + "\n"
        self.process.stdin.write(wire.encode("utf-8"))
        self.process.stdin.flush()

    def request(self, method, params):
        self.seq += 1
        proc = self.process
        timeout = min(20, self.deadline - time.monotonic())
        if timeout <= 0:
            raise ToolError("MCP 请求时间预算已用尽。")
        watchdog = Timer(timeout, proc.kill)
        watchdog.start()
        try:
            self.send({"id": self.seq, "method": method, "params": params})
            while True:
                raw = proc.stdout.readline(4_000_001)
                if not raw or len(raw) > 4_000_000:
                    raise ValueError
                msg = json.loads(raw.decode("utf-8"))
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                    raise ValueError
                if "method" in msg:
                    if "id" in msg:
                        response = {"result": {}} if msg["method"] == "ping" else {
                            "error": {"code": -32601, "message": "Method not supported"}}
                        self.send({"id": msg["id"], **response})
                    continue
                if msg.get("id") != self.seq:
                    raise ValueError
                if "error" in msg:
                    raise ToolError(f"{self.server.name} 拒绝了 {method} 请求。")
                if not isinstance(msg.get("result"), dict):
                    raise ValueError
                return msg["result"]
        except (ValueError, OSError):
            reason = "请求超时" if not watchdog.is_alive() else "连接中断或响应格式无效"
            raise ToolError(f"{self.server.name} {method} {reason}。") from None
        finally:
            watchdog.cancel()

    def discover(self):
        result, seen, params = {}, set(), {}
        while True:
            page = self.request("tools/list", params)
            if not isinstance(page.get("tools"), list):
                raise ToolError("MCP 工具列表无效。")
            for tool in page["tools"]:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or not name or name in result:
                    raise ToolError("MCP 工具名称无效或重复。")
                schema = tool.get("inputSchema")
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    raise ToolError("MCP 工具需要对象参数。")
                props = schema.setdefault("properties", {})
                required = schema.get("required", [])
                if (not isinstance(props, dict) or not all(isinstance(p, dict) for p in props.values())
                        or not isinstance(required, list) or not all(isinstance(k, str) for k in required)):
                    raise ToolError("MCP 参数格式无效。")
                result[name] = tool
            cursor = page.get("nextCursor")
            if not cursor:
                return result
            if not isinstance(cursor, str) or cursor in seen:
                raise ToolError("MCP 工具列表分页无效。")
            seen.add(cursor)
            params = {"cursor": cursor}

    def call(self, name, args):
        data = self.request("tools/call", {"name": name, "arguments": args})
        content = data.get("content", [])
        if not isinstance(content, list):
            raise ToolError("MCP 工具结果格式无效。")
        texts = [str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type") == "text"]
        if data.get("isError"):
            raise ToolError("MCP 工具执行失败。" + "\n".join(texts)[:500])
        result = {"content": "\n".join(texts)}
        if "structuredContent" in data:
            result["structuredContent"] = data["structuredContent"]
        if len(texts) < len(content):
            result["omitted"] = len(content) - len(texts)
        return result
