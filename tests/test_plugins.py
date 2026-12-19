from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from codeharness.context import Context
from codeharness.demo import DemoModel
from codeharness.gui import Workbench, replay
from codeharness.mcp import Client, Server, load_servers
from codeharness.plugins import PluginCenter, python_key
from codeharness.runtime import Agent, Limits
from codeharness.store import Store
from codeharness.tools import Policy, ToolError


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ADD = "mcp__demo__add"


class PluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = Store(self.root / ".codeharness/state.sqlite3")
        self.addCleanup(self.db.close)
        self.servers = load_servers(EXAMPLES / "mcp_demo.json", self.root)
        self.plugins = [EXAMPLES / "line_count.py"]
        self.center = self.new_center()
        self.model = DemoModel()
        self.gui = Workbench(self.root, self.db.path, self.model.name, Policy(allow_exec=True), Limits(),
                             self.agent, enable_memory=True, plugin_center=self.center)

    def new_center(self, **kwargs):
        return PluginCenter(self.db, self.root, self.plugins, self.servers, memory=True, execute=True, **kwargs)

    def agent(self, db, sid=None, **kw):
        return Agent(self.model, self.root, db, Policy(allow_exec=True), plugins=self.plugins,
                     enable_memory=True, plugin_center=self.center, **kw)

    def change(self, action, key="demo", **kw):
        return self.gui.action("/api/plugins", {"action": action, "key": key, **kw})

    def authorize(self):
        self.change("discover")
        self.change("grant", tool="add", enabled=True)

    def test_plugin_switches_affect_commands_tools_hooks_and_restart(self):
        for key in ("test", "plan", "context", "memory", python_key(self.plugins[0])):
            self.change("switch", key, enabled=False)
        self.center = self.new_center()
        with closing(self.agent(self.db)) as agent:
            self.assertFalse({"plan", "test", "context", "memory", "pin"} & agent.commands().keys())
            self.assertFalse({"line_count", "run_tests", "memory_search"} & set(agent.tool_names()))
            self.assertEqual(agent.run("/plan list a | b").status, "error")
        with self.assertRaises(ValueError):
            self.gui.action("/api/run", {"text": "/test"})
        with self.assertRaises(ValueError):
            self.gui.action("/api/context", {})
        self.assertFalse(self.gui.state()["memory"])

    def test_real_stdio_allowlist_manual_call_replay_and_revocation(self):
        with self.assertRaises(ValueError):
            self.change("grant", tool="add", enabled=True)
        self.servers["demo"].env["SAMPLE_TOKEN"] = "private-config-value"
        self.authorize()
        self.assertNotIn("private-config-value", json.dumps(self.center.snapshot()))
        self.center = self.new_center()
        with closing(self.agent(self.db)) as agent:
            self.assertIn(ADD, agent.tool_names())
            self.assertNotIn("mcp__demo__text_stats", agent.tool_names())
            result = agent.run('/mcp mcp__demo__add {"a":19,"b":23}')
        self.assertEqual(result.answer, "42")
        self.assertEqual(result.usage["requests"], 0)
        self.center.change(self.db, {"action": "grant", "key": "demo", "tool": "add", "enabled": False})
        with patch("codeharness.mcp.subprocess.Popen") as popen, closing(self.agent(self.db)) as agent:
            steps = replay(self.db, result.session_id)["steps"]
            self.assertTrue(any(s.get("name") == ADD and s.get("ok") for s in steps))
            self.assertEqual(agent.run("/mcp " + ADD).status, "error")
            popen.assert_not_called()

    def test_model_uses_tool_but_readonly_and_disabled_registries_cannot(self):
        self.authorize()
        self.model.complete = Mock(side_effect=[DemoModel.call(ADD, {"a": 3, "b": 4}), DemoModel.text("七")])
        with closing(self.agent(self.db)) as agent:
            result = agent.run("求和")
            self.assertEqual(result.status, "completed", result.answer)
            tool = json.loads(self.model.complete.call_args.args[0][-1]["content"])
            self.assertEqual(tool["output"]["content"], "7")
            reg = agent._registry("child", Context(self.root), True, time.monotonic() + 5)
            self.assertNotIn(ADD, reg.tools)
        with closing(self.agent(self.db, disabled_tools=[ADD])) as agent:
            self.assertNotIn(ADD, agent.tool_names())
        with closing(Agent(self.model, self.root, self.db, Policy(), plugin_center=self.center)) as agent:
            self.assertNotIn(ADD, agent.tool_names())

    def test_revocation_reaches_existing_tools_and_survives_other_settings_changes(self):
        self.authorize()
        with closing(Store(self.db.path)) as db, closing(self.agent(self.db)) as agent:
            other = PluginCenter(db, self.root, [], self.servers, memory=True, execute=True)
            registry = agent._registry("main", Context(self.root), False, time.monotonic() + 5)
            self.assertIn(ADD, registry.tools)
            other.change(db, {"action": "grant", "key": "demo", "tool": "add", "enabled": False})
            self.change("switch", key="plan", enabled=False)
            self.assertFalse(other.enabled("plan"))
            self.assertNotIn(ADD, agent.tool_names())
            with patch("codeharness.mcp.subprocess.Popen") as start, self.assertRaisesRegex(ToolError, "授权"):
                registry.invoke(ADD, {"a": 1, "b": 2})
            start.assert_not_called()

    def test_config_change_invalidates_grants_and_cannot_launch_from_api(self):
        self.authorize()
        self.servers["demo"].env["NEW_VALUE"] = "changed"
        with patch("codeharness.mcp.subprocess.Popen") as popen, closing(self.agent(self.db)) as agent:
            self.assertNotIn(ADD, agent.tool_names())
            with self.assertRaises(ValueError):
                self.change("discover", "unconfigured", command="python")
            self.center.execute = False
            with self.assertRaises(ValueError):
                self.change("discover")
            popen.assert_not_called()

    def test_client_timeout_invalid_response_and_cleanup(self):
        for script in ("import time; time.sleep(10)", "print('bad data', flush=True)"):
            server = Server("fixture", [sys.executable, "-I", "-c", script], self.root, {})
            client = Client(server, time.monotonic() + 0.5)
            with self.assertRaises(ToolError):
                with client:
                    pass
            self.assertIsNone(client.process)

    def test_pagination_tool_errors_and_definition_change(self):
        self.authorize()
        client = Client(self.servers["demo"], time.monotonic() + 5)
        client.request = Mock(side_effect=[
            {"tools": [], "nextCursor": "next"},
            {"tools": [{"name": "add", "inputSchema": {"type": "object"}}]},
            {"isError": True, "content": [{"type": "text", "text": "invalid input"}]}])
        changed = client.discover()
        self.assertEqual(client.request.call_args.args[1], {"cursor": "next"})
        with self.assertRaisesRegex(ToolError, "invalid input"):
            client.call("add", {})
        with patch.object(Client, "discover", return_value=changed), patch.object(Client, "call") as call:
            with closing(self.agent(self.db)) as agent:
                result = agent.run('/mcp mcp__demo__add {"a":1,"b":2}')
                self.assertIn("定义已变化", result.answer)
            call.assert_not_called()
