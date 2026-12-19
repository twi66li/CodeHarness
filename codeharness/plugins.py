"""Project plugin switches and explicit grants for trusted stdio servers."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from .mcp import Client, fingerprint, tool_name
from .tools import Tool, ToolError


BUILTINS = {
    "review": ("代码审查", "/review · 只读核查 Git 变更"),
    "impact": ("影响分析", "/impact · 本地分析 Python 调用关系"),
    "test": ("自动测试", "/test · 预览或执行测试"),
    "plan": ("任务规划", "/plan · 拆解目标和跟踪进度"),
    "context": ("上下文管理", "/context · 查看组成和手动压缩"),
    "memory": ("项目记忆", "/memory · 会话置顶、跨会话保存和召回"),
}


def python_key(path):
    return "python:" + fingerprint(str(Path(path).resolve()))


def mcp_tool(server, spec, deadline, center):
    name = spec["name"]

    def check_grant():
        if center.grants.get(server.identity(), {}).get(name) != spec:
            raise ToolError("MCP 工具授权已撤销或变更，请重新确认。")

    def call(**args):
        check_grant()
        with Client(server, deadline) as client:
            if client.discover().get(name) != spec:
                raise ToolError("MCP 工具定义已变化，请重新发现并授权。")
            check_grant()
            return client.call(name, args)

    return Tool(tool_name(server.name, name), str(spec.get("description") or name),
                spec["inputSchema"], call, "execute")


class PluginCenter:
    def __init__(self, store, workspace, paths, servers, *, memory, execute, disabled_tools=()):
        self.workspace = str(workspace.resolve())
        self.database = store.path
        self.servers = servers
        self.memory = memory
        self.execute = execute
        self.disabled_tools = set(disabled_tools)
        self.paths = {python_key(p): Path(p).name for p in paths}
        self.catalog = {}
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS plugin_settings (workspace TEXT PRIMARY KEY, data TEXT NOT NULL)")
    def _settings(self, db=None):
        if db is None:
            with closing(sqlite3.connect(self.database)) as connection:
                return self._settings(connection)
        row = db.execute("SELECT data FROM plugin_settings WHERE workspace=?", (self.workspace,)).fetchone()
        return json.loads(row[0]) if row else {}

    @property
    def disabled(self):
        return set(self._settings().get("disabled", []))

    @property
    def grants(self):
        return self._settings().get("grants", {})

    def enabled(self, key):
        return key not in self.disabled and (key != "memory" or self.memory)

    def snapshot(self):
        settings = self._settings()
        disabled = settings.get("disabled", [])
        plugins = [{"key": key, "title": title, "description": description,
                    "enabled": key not in disabled and (key != "memory" or self.memory),
                    "locked": key == "memory" and not self.memory}
                   for key, (title, description) in BUILTINS.items()]
        plugins.extend({"key": key, "title": name, "description": "Python 扩展 · 本机权限",
                        "enabled": key not in disabled} for key, name in self.paths.items())
        servers = []
        for name, server in self.servers.items():
            approved = settings.get("grants", {}).get(server.identity(), {})
            specs = {**approved, **self.catalog.get(name, {})}
            tools = []
            for key, spec in specs.items():
                alias = tool_name(name, key)
                tools.append({"name": key, "alias": alias, "description": spec.get("description", ""),
                              "schema": spec["inputSchema"], "enabled": key in approved,
                              "locked": alias in self.disabled_tools})
            servers.append({"name": name, "discovered": name in self.catalog, "tools": tools})
        return {"plugins": plugins, "servers": servers, "execute": self.execute}

    def change(self, store, body):
        action = body.get("action", "list")
        if action == "list":
            return self.snapshot()
        key, enabled = body.get("key"), body.get("enabled")
        if action in {"switch", "grant"} and type(enabled) is not bool:
            raise ValueError("请输入有效的开关状态。")
        if action == "switch":
            if key not in BUILTINS and key not in self.paths:
                raise ValueError("未知插件。")
            if key == "memory" and enabled and not self.memory:
                raise ValueError("请在启动时开启 --enable-memory。")
        elif action in {"discover", "grant"}:
            if key not in self.servers:
                raise ValueError("服务未在启动配置中声明。")
            server = self.servers[key]
            if action == "discover":
                if not self.execute:
                    raise ValueError("需要允许本机执行，并使用默认工具集。")
                self.catalog.pop(key, None)
                try:
                    with Client(server, time.monotonic() + 15) as client:
                        specs = client.discover()
                except ToolError as exc:
                    raise ValueError(str(exc)) from None
                self.catalog[key] = specs
            else:
                name = body["tool"]
                if enabled:
                    spec = self.catalog.get(key, {}).get(name)
                    if not self.execute or not spec or tool_name(key, name) in self.disabled_tools:
                        raise ValueError("请先发现工具并检查执行权限。")
        else:
            raise ValueError("未知插件操作。")
        # 发现服务可能很慢。完成后再加写锁，合并其他实例已提交的改动。
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            settings = self._settings(store.db)
            if action == "switch":
                disabled = set(settings.get("disabled", []))
                (disabled.discard if enabled else disabled.add)(key)
                settings["disabled"] = sorted(disabled)
            else:
                approved = settings.setdefault("grants", {}).setdefault(server.identity(), {})
                if action == "discover":
                    for name in list(approved):
                        if specs.get(name) != approved[name]:
                            del approved[name]
                elif enabled:
                    approved[name] = spec
                else:
                    approved.pop(name, None)
            store.db.execute("INSERT OR REPLACE INTO plugin_settings VALUES (?,?)",
                             (self.workspace, json.dumps(settings, ensure_ascii=False)))
        return self.snapshot()

    def register_tools(self, registry, deadline):
        if not self.execute or not registry.policy.allow_exec or registry.policy.readonly:
            return
        grants = self.grants
        for server in self.servers.values():
            for name, spec in grants.get(server.identity(), {}).items():
                alias = tool_name(server.name, name)
                if alias in self.disabled_tools:
                    continue

                registry.register(mcp_tool(server, spec, deadline, self))
                registry.mcp_tools.add(alias)
