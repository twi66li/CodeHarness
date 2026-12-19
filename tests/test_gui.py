from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from codeharness.demo import DemoModel
from codeharness.gui import Handler, Workbench, replay, sessions
from codeharness.runtime import Agent, Limits
from codeharness.store import Store
from codeharness.tools import Policy


class GuiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.database = self.root / ".codeharness/state.sqlite3"
        self.model = DemoModel()
        self.policy = Policy()
        self.app = Workbench(self.root, self.database, self.model.name, self.policy, Limits(), self.make_agent)

    def make_agent(self, db, sid, **callbacks):
        return Agent(self.model, self.root, db, self.policy, **callbacks)

    def queue(self, action, **params):
        return self.app.action("/api/queue", {"action": action, **params})

    def test_instances_share_queue_pause_and_exclusive_execution(self):
        other = Workbench(self.root, self.database, self.model.name, self.policy, Limits(), self.make_agent)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def reply(messages, *args, **kw):
            calls.append(messages[-1]["content"])
            entered.set()
            release.wait(5)
            return DemoModel.text("完成")

        self.model.complete = reply
        self.queue("pause")
        self.queue("add", text="A")
        other.action("/api/queue", {"action": "add", "text": "B"})
        self.assertIsNone(other.worker)
        self.assertTrue(other.state()["paused"])
        self.queue("resume")
        try:
            self.assertTrue(entered.wait(3))
            self.assertEqual(other.state()["job"]["task"], "A")
            other.action("/api/queue", {"action": "resume"})
            self.assertIsNone(other.worker)
            with self.assertRaises(ValueError):
                other.action("/api/run", {"text": "抢占"})
            other.action("/api/queue", {"action": "pause"})
        finally:
            release.set()
            self.app.worker.join(5)
        self.assertEqual(calls, ["A"])
        other.action("/api/queue", {"action": "resume"})
        other.worker.join(5)
        self.assertEqual(calls, ["A", "B"])

    def test_startup_failure_keeps_task_for_explicit_resume(self):
        def broken(*args, **kw):
            raise RuntimeError("fixture")

        self.app.make_agent = broken
        self.queue("add", text="保留原任务", investigation="保留调查")
        self.app.worker.join(5)
        other = Workbench(self.root, self.database, self.model.name, self.policy, Limits(), self.make_agent)
        state = other.state()
        self.assertTrue(state["paused"])
        self.assertFalse(state["sessions"])
        item, = state["queue"]
        self.assertEqual((item["task"], item["investigation"]), ("保留原任务", "保留调查"))
        self.model.complete = lambda *a, **kw: DemoModel.text("已恢复")
        other.action("/api/queue", {"action": "resume"})
        other.worker.join(5)
        self.assertEqual(other.job["status"], "completed")
        self.assertFalse(other.state()["queue"])

    def test_process_exit_after_session_start_never_requeues_active_work(self):
        script = """
import os, sys
from pathlib import Path
from codeharness.demo import DemoModel
from codeharness.gui import Workbench
from codeharness.runtime import Agent, Limits
from codeharness.tools import Policy

root, database = map(Path, sys.argv[1:])
model = DemoModel()
model.complete = lambda *args, **kwargs: os._exit(23)
app = Workbench(root, database, model.name, Policy(), Limits(),
                lambda db, sid, **kw: Agent(model, root, db, **kw))
app.action('/api/queue', {'action': 'resume'})
app.worker.join()
"""
        self.queue("pause")
        self.queue("add", text="已启动")
        self.queue("add", text="等待中")
        process = subprocess.run([sys.executable, "-B", "-c", script, str(self.root), str(self.database)],
                                 cwd=Path(__file__).resolve().parents[1], timeout=15)
        self.assertEqual(process.returncode, 23)
        state = self.app.state()
        self.assertTrue(state["paused"])
        self.assertEqual([t["task"] for t in state["queue"]], ["等待中"])
        session, = state["sessions"]
        self.assertEqual((session["title"], session["status"]), ("已启动", "interrupted"))
        with closing(Store(self.database)) as db:
            self.assertEqual(db.latest_data(session["id"], "status")["status"], "interrupted")

    def test_queue_persists_isolated_paused_and_executes_in_selected_order(self):
        self.queue("pause")
        for task in ("第一", "第二", "取消"):
            self.queue("add", text=task)
        first, second, last = self.app.state()["queue"]
        self.queue("up", key=second["id"])
        self.queue("cancel", key=last["id"])
        other = Workbench(self.root.parent, self.database, "model", self.policy, Limits(), self.make_agent)
        self.assertEqual(other.state()["queue"], [])
        with self.assertRaises(ValueError):
            other.action("/api/queue", {"action": "cancel", "key": first["id"]})
        self.app = Workbench(self.root, self.database, self.model.name, self.policy, Limits(), self.make_agent)
        self.assertTrue(self.app.state()["paused"])
        self.assertIsNone(self.app.worker)
        order = []

        def reply(messages, *args, **kwargs):
            order.append(messages[-1]["content"])
            return DemoModel.text("完成")

        self.model.complete = reply
        self.queue("resume")
        for _ in range(2):
            self.app.worker.join(5)
        self.assertEqual(order, ["第二", "第一"])
        self.assertFalse(self.app.state()["queue"])
        self.assertEqual(len(self.app.state()["sessions"]), 2)

    def test_investigation_is_readonly_with_own_usage_and_shared_budget(self):
        seen = []

        def reply(messages, tools, *args, **kwargs):
            seen.append({t["function"]["name"] for t in tools})
            return DemoModel.text("调查结论")

        self.policy.allow_exec = self.policy.allow_write = True
        self.model.complete = reply
        self.queue("add", text="汇总证据", investigation="定位调用方")
        self.app.worker.join(5)
        self.assertEqual(len(seen), 2)
        self.assertFalse(seen[0] & {"write_file", "run_tests", "delegate", "edit_file"})
        self.assertIn("delegate", seen[1])
        with closing(Store(self.database)) as db:
            result = replay(db, self.app.job["id"])
            root, child = result["agents"]
            delegate, = [s for s in result["steps"] if s.get("name") == "delegate"]
            self.assertEqual((delegate["child"], delegate["details"]), (child["id"], "调查结论"))
            self.assertEqual(child["task"], "定位调用方")
            self.assertEqual(child["parent_id"], root["id"])
            self.assertEqual(replay(db, child["id"])["agents"], result["agents"])
            self.assertEqual((root["requests"], child["requests"]), (1, 1))
            self.assertEqual(root["tokens"] + child["tokens"], 260)
            self.assertEqual(result["usage"]["requests"], 2)

    def test_recheck_delegate_on_restart_before_claim(self):
        with self.assertRaises(ValueError):
            self.queue("add", text="/impact", investigation="调查")
        self.queue("pause")
        self.queue("add", text="普通任务", investigation="调查")
        self.app = Workbench(self.root, self.database, self.model.name, self.policy, Limits(),
                             self.make_agent, enable_delegate=False)
        self.queue("resume")
        self.assertTrue(self.app.paused)
        self.assertIn("委派", self.app.job["error"])
        self.assertEqual(len(self.app.state()["queue"]), 1)
        self.assertIsNone(self.app.worker)

    def test_fork_keeps_prior_investigations_without_copying_usage_or_future_work(self):
        replies = iter([DemoModel.text("调查结果"), DemoModel.text("首次总结"),
                        DemoModel.call("delegate", {"task": "后续调查"}), DemoModel.text("补充结果"),
                        DemoModel.text("再次总结")])
        self.model.complete = lambda *args, **kw: next(replies)
        with closing(Store(self.database)) as db, closing(self.make_agent(db, None)) as agent:
            root = agent.run("主任务", initial_investigation="首次调查").session_id
            agent.run("继续", session_id=root)
            first = db.turns(root)[0]["event_id"]
            branch = db.fork(root)
            view = replay(db, branch)
            self.assertEqual([a["task"] for a in view["agents"]], ["主任务", "首次调查", "后续调查"])
            self.assertTrue(all(a["inherited"] for a in view["agents"][1:]))
            self.assertEqual(view["usage"]["requests"], 0)
            for sid in (db.fork(root, first), db.fork(branch, db.turns(branch)[0]["event_id"])):
                view = replay(db, sid)
                main, child = view["agents"]
                self.assertEqual(main["id"], sid)
                self.assertEqual(child["task"], "首次调查")
                self.assertEqual([s["text"] for s in view["steps"] if s["kind"] == "user"], ["主任务"])
                self.assertEqual([s["child"] for s in view["steps"] if s.get("child")], [child["id"]])

    def test_session_list_loads_metadata_in_one_query(self):
        with closing(Store(self.database)) as db:
            for i in range(100):
                sid = db.create(self.root, "demo")
                db.append(sid, "message", {"role": "user", "content": f"任务{i}\n正文"})
            db.append(sid, "gui_meta", {"title": "旧标题"})
            db.append(sid, "gui_meta", {"title": "新标题", "archived": True})
            queries = []
            db.db.set_trace_callback(queries.append)
            rows = sessions(db, self.root)
            self.assertEqual(len(queries), 1)
            self.assertEqual(len(rows), 100)
            row = next(r for r in rows if r["id"] == sid)
            self.assertTrue(row["archived"])
            self.assertEqual(row["title"], "新标题")
            self.assertIn("任务0", {r["title"] for r in rows})

    def test_replay_uses_recorded_edit_not_current_file_or_private_messages(self):
        with closing(Store(self.database)) as db:
            sid = db.create(self.root, "example")
            db.append(sid, "message", {"role": "system", "content": "private"})
            db.append(sid, "message", {"role": "assistant", "reasoning_content": "private",
                "tool_calls": [{"id": "1", "function": {"name": "edit_file", "arguments": json.dumps({
                    "path": "example.py", "old_text": "before", "new_text": "after", "secret": "private"})}}]})
            db.append(sid, "tool_started", {"call_id": "1", "name": "edit_file"})
            db.append(sid, "tool_finished", {"call_id": "1", "name": "edit_file", "result": {"ok": True}})
            db.append(sid, "tool_finished", {"call_id": "2", "name": "run_tests",
                                             "result": {"ok": True, "verification": {"passed": False}}})
            events = db.events(sid)
            result = replay(db, sid)
            self.assertEqual(db.events(sid), events)
            self.assertNotIn("private", json.dumps(result))
            edit, test = result["steps"]
            self.assertIn("-before\n+after", edit["diff"])
            self.assertFalse(test["passed"])

    def test_session_lifecycle_and_bounded_fork(self):
        self.model.complete = lambda *a, **kw: DemoModel.text("回答")
        sid = None
        for text in ("第一轮", "第二轮"):
            self.app.action("/api/run", {"text": text, "id": sid})
            self.app.worker.join(5)
            self.assertFalse(self.app.job["running"])
            self.assertNotIn("error", self.app.job)
            sid = self.app.job["id"]
        self.app.action("/api/meta", {"id": sid, "title": "修改标题", "archived": True})
        item, = self.app.state()["sessions"]
        self.assertEqual(item["title"], "修改标题")
        self.assertTrue(item["archived"])
        self.app.action("/api/meta", {"id": sid, "archived": False})
        with closing(Store(self.database)) as db:
            first, second = db.turns(sid)
            with self.assertRaises(ValueError):
                self.app.action("/api/fork", {"id": sid, "turn": -1})
            branch = self.app.action("/api/fork", {"id": sid, "turn": first["event_id"], "title": "方案 B"})
            self.assertEqual(db.branch_origin(branch["id"])["from_session"], sid)
            self.assertNotIn(second["user"], str(replay(db, branch["id"])))
            child = db.create(self.root, "example", sid)
            other = db.create(self.root.parent, "example")
            for forbidden in (child, other):
                for path in ("/api/run", "/api/fork"):
                    with self.assertRaises(ValueError):
                        self.app.action(path, {"id": forbidden, "text": "禁止操作"})

    def test_stop_after_model_return_blocks_pending_tool(self):
        entered, release = threading.Event(), threading.Event()

        def reply(*args, **kw):
            entered.set()
            release.wait(4)
            return DemoModel.call("write_file", {"path": "unexpected.txt", "content": "x"})

        self.model.complete = reply
        self.policy.allow_write = True
        self.app.action("/api/run", {"text": "检查"})
        try:
            self.assertTrue(entered.wait(3))
            with self.assertRaises(ValueError):
                self.app.action("/api/run", {"text": "重复请求"})
            sid = self.app.job["id"]
            self.queue("add", text="保留待执行任务")
            self.app.action("/api/stop", {"id": sid})
        finally:
            release.set()
            self.app.worker.join(5)
        self.assertFalse((self.root / "unexpected.txt").exists())
        self.assertEqual(self.app.state()["sessions"][0]["status"], "cancelled")
        self.assertTrue(self.app.paused)
        self.assertEqual(len(self.app.state()["queue"]), 1)

    def test_loopback_origin_and_api_guard(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.app = self.app
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for headers, code in (({}, 403), ({"X-CodeHarness": "1"}, 200),
                                      ({"X-CodeHarness": "1", "Origin": "https://example.org"}, 403),
                                      ({"X-CodeHarness": "1", "Host": "example.org"}, 403)):
                    with closing(HTTPConnection(*server.server_address, timeout=3)) as conn:
                        conn.request("GET", "/api/state", headers=headers)
                        response = conn.getresponse()
                        response.read()
                        self.assertEqual(response.status, code)
            finally:
                server.shutdown()
                thread.join()
