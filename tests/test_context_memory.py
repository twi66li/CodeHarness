from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from codeharness.demo import DemoModel
from codeharness.gui import Workbench, replay
from codeharness.runtime import Agent, Limits
from codeharness.store import Store
from codeharness.tools import Policy


class ContextMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = Store(self.root / ".codeharness/work.sqlite3")
        self.addCleanup(self.db.close)
        self.model = DemoModel()
        self.model.complete = Mock(return_value=DemoModel.text("回答" * 300))
        self.gui = Workbench(self.root, self.db.path, self.model.name, Policy(), Limits(),
                             self.make_agent, enable_memory=True)

    def make_agent(self, db, sid=None, **kw):
        return Agent(self.model, self.root, db, enable_memory=True, **kw)

    def test_auto_memory_only_credits_confirmed_writes_in_this_run(self):
        with closing(self.make_agent(self.db)) as agent:
            sid = agent.run("开始").session_id
            (self.root / "external.py").write_text("a=1", encoding="utf-8")
            agent.run("/plan list 调查 | 测试", session_id=sid)
            self.assertEqual(agent.memory_store().list_short(), [])
            agent.policy.allow_write = True
            self.model.complete.side_effect = [
                DemoModel.call("write_file", {"path": "own.py", "content": "b=2"}), DemoModel.text("已完成")]
            result = agent.run("新增模块", session_id=sid)
            self.assertEqual(result.changed_files, ["external.py", "own.py"])
            self.assertEqual(self.db.latest_data(sid, "result")["agent_changed_files"], ["own.py"])
            agent.run("/plan", session_id=sid)
            item, = agent.memory_store().list_short()
            self.assertIn("own.py", item["content"])
            self.assertNotIn("external.py", item["content"])

    def memory(self, sid=None, **body):
        return self.gui.action("/api/memory", {"id": sid, **body})

    def test_cross_session_recall_and_actual_request_sources(self):
        (self.root / "AGENTS.md").write_text("私有项目规则", encoding="utf-8")
        with closing(self.make_agent(self.db)) as agent:
            sid = agent.run("建立会话").session_id
        pin = self.memory(sid, action="save", scope="pin", content="分支专属")["pin"][0]
        short = self.memory(sid, action="save", scope="short", content="购物车 本周改动", ttl=2)["short"][0]
        long = self.memory(sid, action="save", scope="long", title="购物车", content="金额按分保存")["long"][0]
        with closing(self.make_agent(self.db)) as agent:
            agent.run("购物车", session_id=sid)
            other = agent.run("购物车").session_id
            self.assertIn("上次请求", agent.commands()["context"].handler("", {"agent": agent, "session_id": sid}))
        sent = self.model.complete.call_args.args[0]
        self.assertIn("金额按分保存", sent[-2]["content"])
        self.assertNotIn("分支专属", str(sent))
        self.assertEqual(self.memory(other)["pin"], [])
        self.assertEqual(self.memory(query="按分")["long"], [long])
        before = self.db.events(sid)
        report = self.gui.action("/api/context", {"id": sid})
        self.assertTrue(report["current"]["rules"])
        self.assertEqual(report["last"]["sources"], {"pin": [pin["id"]], "short": [short["id"]], "long": [long["id"]]})
        for private in ("私有项目规则", "分支专属", "金额按分保存", "本周改动", "回答回答"):
            self.assertNotIn(private, json.dumps(report, ensure_ascii=False))
        self.assertEqual(self.db.events(sid), before)
        self.assertEqual(self.model.complete.call_count, 3)

    def test_compact_preserves_history_and_memory_index(self):
        entry = self.memory(action="save", scope="long", title="billing", content="internal")["long"][0]
        with closing(self.make_agent(self.db)) as agent:
            sid = None
            for n in range(5):
                sid = agent.run(f"保留要求{n}", session_id=sid).session_id
        before = replay(self.db, sid)["steps"]
        compact = self.gui.action("/api/compact", {"id": sid, "note": "测试范围"})
        self.assertTrue(compact["compacted"])
        self.assertLess(compact["after_chars"], compact["before_chars"])
        report = self.gui.action("/api/context", {"id": sid})
        self.assertEqual(report["last"]["sources"], {"index": [entry["id"]]})
        self.assertEqual(report["current"]["roles"]["summary"]["count"], 1)
        self.assertEqual(report["current"]["roles"]["user"]["count"], 5)
        self.assertEqual(replay(self.db, sid)["steps"][:-1], before)
        self.assertEqual(self.model.complete.call_count, 5)

    def test_fork_independent_pins_and_single_removal(self):
        with closing(self.make_agent(self.db)) as agent:
            sid = agent.run("/plan list 定位 | 验证").session_id
        original = self.memory(sid, action="save", scope="pin", content="仅标准库")["pin"][0]
        fork = self.gui.action("/api/fork", {"id": sid})["id"]
        copied = self.memory(fork)["pin"][0]
        self.assertEqual(copied["content"], original["content"])
        with self.assertRaises(ValueError):
            self.memory(fork, action="remove", scope="pin", item=original["id"])
        self.assertFalse(self.memory(fork, action="remove", scope="pin", item=copied["id"])["pin"])
        self.assertEqual(self.memory(sid)["pin"], [original])
        self.model.complete.assert_not_called()

    def test_management_rejects_wrong_workspace_disabled_memory_and_chat_forwarding(self):
        foreign = self.db.create(self.root.parent, "local")
        for path in ("/api/memory", "/api/context", "/api/compact"):
            with self.assertRaises(ValueError):
                self.gui.action(path, {"id": foreign})
        with self.assertRaises(ValueError):
            self.memory(action="save", scope="pin", content="无会话")
        self.gui.config["memory"] = False
        with self.assertRaises(ValueError):
            self.memory(action="save", scope="short", content="已关闭")
        with self.assertRaises(ValueError):
            self.gui.action("/api/run", {"text": "/remember 不应发送"})
        self.model.complete.assert_not_called()
