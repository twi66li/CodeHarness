from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from codeharness.cli import main as cli
from codeharness.context import Context
from codeharness.demo import DemoModel, create_demo
from codeharness.models import ModelError
from codeharness.runtime import Agent, Limits
from codeharness.store import Store
from codeharness.tokens import estimate_json
from codeharness.tools import Policy, Registry, Tool, ToolError, Workspace, digest, parameters, register_workspace_tools


class ScriptModel:
    name = "script-test"

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []
        self.timeouts = []

    def complete(self, messages, tools, max_tokens, *, timeout=None):
        self.requests.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        self.timeouts.append(timeout)
        step = next(self.steps)
        return step(messages, tools) if callable(step) else step


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.workspace = Workspace(self.root)
        self.registry = Registry(self.workspace, Policy(allow_write=True, allow_exec=True))
        register_workspace_tools(self.registry)

    def tearDown(self):
        self.temp.cleanup()

    def test_navigation_uses_qualified_names_and_real_references(self):
        source = ("class Order:\n    @staticmethod\n    async def total(amount: int):\n        return amount\n"
                  "def total(): pass\n# total()\ntext = 'total'\nOrder.total(1)\ntotal()\n")
        (self.root / "orders.py").write_text(source, encoding="utf-8-sig", newline="\r\n")
        (self.root / "broken.py").write_text("total(", encoding="utf-8")
        (self.root / ".env.py").write_text("total()", encoding="utf-8")
        invoke = self.registry.invoke
        args = {"path": "orders.py"}
        outline = invoke("outline_file", args)
        self.assertEqual([s["symbol"] for s in outline["symbols"]], ["Order", "Order.total", "total"])
        method = invoke("read_symbol", {**args, "symbol": "Order.total"})
        self.assertEqual((method["line"], method["end_line"]), (2, 4))
        self.assertTrue(method["content"].startswith("    @staticmethod"))
        self.assertEqual(method["sha256"], invoke("read_file", args)["sha256"])
        refs = invoke("find_references", {"symbol": "total"})
        self.assertEqual(refs["matches"], [{"path": "orders.py", "line": i} for i in (8, 9)])
        self.assertEqual(refs["skipped"], 1)
        for tool in ("read_symbol", "outline_file", "find_references"):
            params = {} if tool == "outline_file" else {"symbol": "total"}
            with self.assertRaises(ToolError):
                invoke(tool, {**params, "path": ".env.py"})
        (self.root / "overload.py").write_text("def f(): pass\ndef f(): pass", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "匹配 2 处"):
            invoke("read_symbol", {"path": "overload.py", "symbol": "f"})

    def test_cannot_read_outside_workspace(self):
        (self.root.parent / "secret.txt").write_text("private", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "超出"):
            self.registry.invoke("read_file", {"path": "../secret.txt"})

    def test_hidden_credentials_are_not_searchable(self):
        (self.root / ".env").write_text("SECRET=value", encoding="utf-8")
        self.assertEqual(self.registry.invoke("search", {"query": "SECRET"})["matches"], [])
        with self.assertRaisesRegex(ToolError, "保护"):
            self.workspace.path(".env")

    def test_symlink_cannot_escape_workspace(self):
        outside = self.root.parent / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        try:
            (self.root / "link.txt").symlink_to(outside)
        except OSError:
            self.skipTest("本机未授权创建符号链接")
        with self.assertRaises(ToolError):
            self.registry.invoke("read_file", {"path": "link.txt"})

    def test_stale_edit_rejected_without_touching_file(self):
        file = self.root / "a.py"
        file.write_text("old", encoding="utf-8")
        expected = self.registry.invoke("read_file", {"path": "a.py"})["sha256"]
        file.write_text("new external content", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "已变化"):
            self.registry.invoke("edit_file", {"path": "a.py", "old_text": "old", "new_text": "fixed",
                                                "expected_sha256": expected})
        self.assertEqual(file.read_text(encoding="utf-8"), "new external content")

    def test_denied_write_does_not_create_file(self):
        self.registry.policy = Policy()
        with self.assertRaisesRegex(ToolError, "权限被拒绝"):
            self.registry.invoke("write_file", {"path": "a.py", "content": "changed"})
        self.assertFalse((self.root / "a.py").exists())

    def test_readonly_policy_still_denies_registered_write(self):
        self.registry.policy = Policy(allow_write=True, allow_exec=True, readonly=True)
        with self.assertRaisesRegex(ToolError, "只读"):
            self.registry.invoke("write_file", {"path": "a.py", "content": "changed"})

    def test_hooks_can_block_and_observe(self):
        self.registry.before.append(lambda name, args: "blocked by hook" if name == "write_file" else None)
        with self.assertRaisesRegex(ToolError, "blocked by hook"):
            self.registry.invoke("write_file", {"path": "a.py", "content": "x"})
        observed = []
        self.registry.after.append(lambda name, args, result: observed.append(name))
        self.registry.invoke("list_files", {})
        self.assertEqual(observed, ["list_files"])

    def test_empty_test_suite_cannot_verify_task(self):
        (self.root / "tests").mkdir()
        result = self.registry.invoke("run_tests", {})
        self.assertFalse(result["passed"])

    def test_create_does_not_overwrite_existing_file(self):
        (self.root / "a.py").write_text("original", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "edit_file") as caught:
            self.registry.invoke("write_file", {"path": "a.py", "content": "changed"})
        self.assertNotIn(str(self.root), str(caught.exception))
        self.assertEqual((self.root / "a.py").read_text(encoding="utf-8"), "original")

    def test_write_and_edit_report_nonblocking_python_syntax_feedback(self):
        created = self.registry.invoke("write_file", {"path": "broken.py", "content": "def f(:\n    pass\n"})
        self.assertFalse(created["syntax_valid"])
        self.assertEqual(created["syntax_error"]["line"], 1)
        fixed = self.registry.invoke("edit_file", {
            "path": "broken.py", "old_text": "def f(:", "new_text": "def f():",
            "expected_sha256": created["sha256"],
        })
        self.assertTrue(fixed["syntax_valid"])

    def test_search_glob_supports_zero_depth_double_star(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "main.py").write_text("needle = 1\n", encoding="utf-8")
        (self.root / "src" / "sub").mkdir()
        (self.root / "src" / "sub" / "mod.py").write_text("needle = 2\n", encoding="utf-8")
        res = self.registry.invoke("search", {"query": "needle", "glob": "src/**/*.py"})
        self.assertEqual([m["path"] for m in res["matches"]], ["src/main.py", "src/sub/mod.py"])

    def test_edit_file_supports_crlf_and_bom_multiline(self):
        file = self.root / "win.py"
        original = "\ufeffdef f():\r\n    a = 1\r\n    return a\r\n".encode("utf-8")
        file.write_bytes(original)
        read = self.registry.invoke("read_file", {"path": "win.py"})
        self.registry.invoke("edit_file", {
            "path": "win.py",
            "old_text": "def f():\n    a = 1",
            "new_text": "def f():\n    a = 2",
            "expected_sha256": read["sha256"],
        })
        updated = file.read_bytes()
        self.assertTrue(updated.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"    a = 2\r\n", updated)
        self.assertNotIn(b"\n", updated.replace(b"\r\n", b""))

    def test_read_file_rejects_directory_and_missing_file(self):
        (self.root / "sub").mkdir()
        with self.assertRaisesRegex(ToolError, "不是文件"):
            self.registry.invoke("read_file", {"path": "sub"})
        with self.assertRaisesRegex(ToolError, "不存在"):
            self.registry.invoke("read_file", {"path": "missing.py"})

    def test_registry_validates_extended_json_schema_types(self):
        self.registry.register(Tool("ext", "扩展参数测试", parameters({
            "flag": {"type": "boolean"},
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "items": {"type": "array"},
            "meta": {"type": "object"},
        }, ["flag", "count", "ratio", "items", "meta"]), lambda **kw: kw))
        out = self.registry.invoke("ext", {
            "flag": True, "count": 2, "ratio": 0.5, "items": ["a"], "meta": {"k": 1}})
        self.assertTrue(out["flag"])
        with self.assertRaisesRegex(ToolError, "count"):
            self.registry.invoke("ext", {
                "flag": True, "count": True, "ratio": 0.5, "items": [], "meta": {}})
        with self.assertRaisesRegex(ToolError, "ratio"):
            self.registry.invoke("ext", {
                "flag": True, "count": 1, "ratio": False, "items": [], "meta": {}})

    def test_snapshot_cache_tracks_write_and_delete(self):
        self.registry.invoke("write_file", {"path": "a.py", "content": "one"})
        first = self.workspace.snapshot()
        self.assertEqual(first["a.py"], digest(b"one"))
        self.registry.invoke("edit_file", {
            "path": "a.py", "old_text": "one", "new_text": "two", "expected_sha256": first["a.py"]})
        second = self.workspace.snapshot()
        self.assertEqual(second["a.py"], digest(b"two"))
        (self.root / "a.py").unlink()
        self.assertEqual(self.workspace.snapshot(), {})
        self.assertEqual(self.workspace._digest_cache, {})

    def test_search_glob_and_syntax_diagnostics(self):
        (self.root / "sub").mkdir()
        (self.root / "sub" / "a.py").write_text("value = 1\n", encoding="utf-8")
        (self.root / "a.py").write_text("value =\n", encoding="utf-8")
        (self.root / "a.txt").write_text("value", encoding="utf-8")
        matches = self.registry.invoke("search", {"query": "value", "glob": "**/*.py"})["matches"]
        self.assertEqual({m["path"] for m in matches}, {"a.py", "sub/a.py"})
        self.assertTrue(self.registry.invoke("check_syntax", {"path": "sub/a.py"})["valid"])
        invalid = self.registry.invoke("check_syntax", {"path": "a.py"})
        self.assertFalse(invalid["valid"])
        self.assertEqual(invalid["line"], 1)

    def test_unittest_single_file(self):
        (self.root / "tests").mkdir()
        for name, value in (("test_ok.py", "True"), ("test_fail.py", "False")):
            (self.root / "tests" / name).write_text(
                f"import unittest\nclass T(unittest.TestCase):\n def test_value(self): self.assertTrue({value})\n",
                encoding="utf-8")
        selected = self.registry.invoke("run_tests", {"path": "tests/test_ok.py"})
        self.assertTrue(selected["passed"])
        self.assertFalse(self.registry.invoke("run_tests", {"path": "tests"})["passed"])

    def test_tests_use_remaining_deadline(self):
        (self.root / "tests").mkdir()
        registry = Registry(self.workspace, Policy(allow_exec=True))
        register_workspace_tools(registry, deadline=12.0)
        with patch("os.environ", {**os.environ, "DASHSCOPE_API_KEY": "FAKE_FIXTURE_KEY"}), \
                patch("codeharness.tools.time.monotonic", return_value=10.0), \
                patch("codeharness.tools.subprocess.Popen") as launch:
            process = launch.return_value
            process.returncode = 0
            process.communicate.return_value = (b"Ran 1 test\nOK\n", None)
            self.assertTrue(registry.invoke("run_tests", {})["passed"])
            process.communicate.assert_called_once_with(timeout=2.0)
            self.assertNotIn("DASHSCOPE_API_KEY", launch.call_args.kwargs["env"])

    def test_git_tools_are_unavailable_in_plain_directories(self):
        self.assertTrue({"git_status", "git_diff"}.isdisjoint(self.registry.tools))

    def test_git_evidence_is_read_only_and_excludes_protected_paths(self):
        (self.root / "a.py").write_text("before = 1\n", encoding="utf-8")
        (self.root / ".env").write_text("FIXTURE_ONLY=before\n", encoding="utf-8")
        commands = [["git", "init", "-q"], ["git", "add", "-f", "a.py", ".env"],
                    ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"]]
        for command in commands:
            subprocess.run(command, cwd=self.root, check=True, capture_output=True)
        (self.root / "a.py").write_text("after = 2\n", encoding="utf-8")
        (self.root / ".env").write_text("FIXTURE_ONLY=after\n", encoding="utf-8")
        (self.root / "new.py").write_text("pass\n", encoding="utf-8")
        registry = Registry(self.workspace, Policy(readonly=True))
        register_workspace_tools(registry)
        status = registry.invoke("git_status", {})
        self.assertEqual({e["path"] for e in status["entries"]}, {"a.py", "new.py"})
        diff = registry.invoke("git_diff", {})
        self.assertEqual(diff["files"], ["a.py"])
        self.assertIn("after = 2", diff["diff"])
        self.assertNotIn("FIXTURE_ONLY", diff["diff"])
        self.assertEqual((self.root / "a.py").read_text(encoding="utf-8"), "after = 2\n")


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.store_path = Path(self.temp.name) / "state.sqlite3"
        self.store = Store(self.store_path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def agent(self, model, **kwargs):
        return Agent(model, self.root, self.store, Policy(allow_write=True, allow_exec=True), **kwargs)

    def test_demo_executes_real_patch_and_real_tests(self):
        workspace = self.root / "demo"
        create_demo(workspace)
        result = Agent(DemoModel(), workspace, self.store, Policy(True, True)).run("修复折扣")
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.changed_files, ["basket.py"])
        self.assertIn("* (1 - discount)", (workspace / "basket.py").read_text(encoding="utf-8"))
        self.assertEqual(result.usage["requests"], 8)
        children = [s for s in self.store.sessions() if s["parent_id"] == result.session_id]
        self.assertEqual(len(children), 1)
        checks = [e["data"]["passed"] for e in self.store.events(result.session_id) if e["kind"] == "verification"]
        self.assertEqual(checks, [False, True])

    def test_demo_without_delegate_has_same_result_with_no_child(self):
        workspace = self.root / "demo"
        create_demo(workspace)
        result = Agent(DemoModel(), workspace, self.store, Policy(True, True), enable_delegate=False).run("修复折扣")
        self.assertEqual((result.status, result.changed_files), ("verified", ["basket.py"]))
        self.assertEqual(result.usage["requests"], 5)
        self.assertEqual(len(self.store.sessions()), 1)

    def test_unverified_changes_cannot_be_reported_as_verified(self):
        model = ScriptModel(DemoModel.call("write_file", {"path": "a.py", "content": "pass"}),
                            DemoModel.text("全部验证通过"))
        result = self.agent(model).run("实现功能")
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.verification, "not_run")

    def test_ignored_write_invalidates_verification_and_survives_resume(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("*.json\n", encoding="utf-8")
        (self.root / "other.json").write_text("{}", encoding="utf-8")
        test = "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n"
        model = ScriptModel(DemoModel.call("write_file", {"path": "test_ok.py", "content": test}),
                            DemoModel.call("run_tests", {"path": "test_ok.py"}),
                            DemoModel.call("write_file", {"path": "local.json", "content": "{}"}),
                            DemoModel.text("完成"))
        result = self.agent(model).run("测试后写入本地配置")
        self.assertEqual((result.status, result.verification), ("unverified", "stale"))
        self.assertEqual(result.changed_files, ["local.json", "test_ok.py"])
        sid = result.session_id
        checked = self.agent(None).run("/test run test_ok.py", session_id=sid)
        self.assertEqual((checked.status, checked.verification), ("verified", "passed"))
        (self.root / "local.json").write_text('{"rate":2}', encoding="utf-8")
        resumed = self.agent(ScriptModel(DemoModel.text("完成"))).run("继续", session_id=sid)
        self.assertEqual((resumed.status, resumed.verification), ("unverified", "stale"))

    def test_ignored_edit_and_patch_retain_original_content_for_comparison(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("local.json\n", encoding="utf-8")
        (self.root / "local.json").write_bytes(b"{}\n")
        edit = DemoModel.call("edit_file", {"path": "local.json", "old_text": "{}", "new_text": "[]",
                                            "expected_sha256": digest(b"{}\n")})
        result = self.agent(ScriptModel(edit, DemoModel.text("完成"))).run("修改本地配置")
        self.assertEqual(result.changed_files, ["local.json"])
        revert = DemoModel.call("apply_patch", {"patch": "--- a/local.json\n+++ b/local.json\n@@\n-[]\n+{}\n"})
        restored = self.agent(ScriptModel(revert, DemoModel.text("完成"))).run("还原", session_id=result.session_id)
        self.assertEqual(restored.changed_files, [])

    def test_deleting_ignored_file_after_test_requires_reverification(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("local.json\n", encoding="utf-8")
        (self.root / "local.json").write_bytes(b"{}\n")
        (self.root / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n", encoding="utf-8")
        remove = DemoModel.call("apply_patch", {"patch": "*** Begin Patch\n*** Delete File: local.json\n*** End Patch"})
        model = ScriptModel(DemoModel.call("run_tests", {"path": "test_ok.py"}), remove, DemoModel.text("完成"))
        result = self.agent(model).run("测试后删除本地配置")
        self.assertEqual(result.changed_files, ["local.json"])
        self.assertEqual((result.status, result.verification), ("unverified", "stale"))
        self.assertEqual(self.agent(None).run("/test run test_ok.py", session_id=result.session_id).status, "verified")

    def test_truncation_discards_reply_and_retries_with_more_output_budget(self):
        def truncate(messages, tools):
            raise ModelError("truncated reply", truncated=True, usage=(120, 40))

        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
        model = ScriptModel(truncate, DemoModel.call("write_file", {"path": "a.py", "content": "pass"}),
                            DemoModel.call("run_tests", {}), DemoModel.text("完成"))
        result = self.agent(model, limits=Limits(max_requests=4, model_attempts=1)).run("实现功能")
        self.assertEqual((result.status, result.usage["requests"]), ("verified", 4))
        self.assertEqual([r["max_tokens"] for r in model.requests], [2048, 4096, 2048, 2048])
        self.assertIn("截断", model.requests[1]["messages"][-1]["content"])
        events = self.store.events(result.session_id)
        truncated = [e["data"] for e in events if e["kind"] == "model_truncated"]
        first_usage = next(e["data"] for e in events if e["kind"] == "usage")
        self.assertEqual(len(truncated), 1)
        self.assertEqual((truncated[0]["turn"], truncated[0]["attempt"], truncated[0]["max_tokens"]), (1, 1, 2048))
        self.assertIsInstance(truncated[0]["duration_ms"], int)
        self.assertEqual((first_usage["input_tokens"], first_usage["output_tokens"], first_usage["estimated"]),
                         (120, 40, False))

    def test_repeated_truncation_stops_and_records_each_usage_once(self):
        def truncate(messages, tools):
            raise ModelError("truncated reply", truncated=True, usage=(10, 5))

        model = ScriptModel(truncate, truncate, truncate)
        result = self.agent(model).run("实现功能")
        self.assertEqual((result.status, result.answer), ("error", "模型输出连续被截断"))
        self.assertEqual((result.usage["requests"], result.usage["input_tokens"], result.usage["output_tokens"]),
                         (3, 30, 15))

    def test_successful_replies_reset_truncation_streak(self):
        def truncate(messages, tools):
            raise ModelError("truncated reply", truncated=True, usage=(10, 5))

        read = DemoModel.call("list_files", {})
        model = ScriptModel(truncate, read, truncate, read, truncate, DemoModel.text("完成"))
        result = self.agent(model).run("检查仓库")
        self.assertEqual((result.status, result.usage["requests"]), ("completed", 6))
        self.assertEqual([r["max_tokens"] for r in model.requests], [2048, 4096] * 3)

    def test_resume_restores_only_trailing_truncation_streak(self):
        sid = self.store.create(self.root, "script-test")
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": "project rules"})
        self.store.append(sid, "model_truncated", {"attempt": 1, "max_tokens": 2048})
        self.store.append(sid, "message", {"role": "assistant", "content": "部分完成"})
        self.store.append(sid, "model_truncated", {"attempt": 2, "max_tokens": 2048})

        def truncate(messages, tools):
            raise ModelError("truncated reply", truncated=True, usage=(10, 5))

        model = ScriptModel(truncate, DemoModel.text("完成"))
        result = self.agent(model).run("继续", session_id=sid)
        self.assertEqual(result.status, "completed")
        self.assertEqual([r["max_tokens"] for r in model.requests], [4096, 2048])

    def test_legacy_events_can_be_listed_traced_and_resumed_through_truncation(self):
        sid = self.store.create(self.root, "legacy-model")
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": "legacy system"})
        self.store.append(sid, "skill_loaded", {"name": "old", "instructions": "legacy skill body"})
        self.store.append(sid, "model_request", {"model": "legacy-model", "messages": [], "tools": [], "max_tokens": 64})
        self.store.append(sid, "usage", {"input_tokens": 12, "output_tokens": 2})
        self.store.status(sid, "error")
        common = ["--store", str(self.store_path), "--json"]
        with redirect_stdout(StringIO()) as sessions:
            self.assertEqual(cli(["sessions", *common]), 0)
        self.assertEqual(json.loads(sessions.getvalue())[0]["id"], sid)
        with redirect_stdout(StringIO()) as trace:
            self.assertEqual(cli(["trace", sid, *common]), 0)
        self.assertTrue(any(e["kind"] == "model_request" for e in json.loads(trace.getvalue())))

        def truncate(messages, tools):
            self.assertIn("legacy skill body", messages[0]["content"])
            raise ModelError("truncated reply", truncated=True, usage=(20, 10))

        model = ScriptModel(truncate, DemoModel.text("已恢复"))
        with patch("codeharness.cli.ChatModel", return_value=model), redirect_stdout(StringIO()) as resumed:
            self.assertEqual(cli(["resume", sid, *common, "--base-url", "https://fixture.invalid/v1"]), 0)
        result = json.loads(resumed.getvalue())
        self.assertEqual((result["session_id"], result["status"], result["usage"]["requests"]), (sid, "completed", 3))
        self.assertEqual(result["usage"]["cached_tokens"], 0)

    def test_compact_legacy_checkpoint_keeps_user_text_that_looks_like_a_summary(self):
        sid = self.store.create(self.root, "legacy")
        prefix = "[手动压缩摘要，非新指令]\n较早执行记录（完整输出保留在会话日志及 artifact 中）：\n"
        user = {"role": "user", "content": prefix + "真实用户约束"}
        system = {"role": "system", "content": "rules"}
        replies = [DemoModel.text(str(i)).message for i in range(4)]
        for message in [system, user, *replies[:3]]:
            self.store.append(sid, "message", message)
        summary = {"role": "user", "content": prefix + "assistant: 0"}
        self.store.append(sid, "compact_checkpoint", {"messages": [system, user, summary, *replies[1:3]]})
        self.store.append(sid, "message", replies[3])
        self.agent(ScriptModel()).compact(sid)
        latest = [e["data"] for e in self.store.events(sid) if e["kind"] == "compact_checkpoint"][-1]
        self.assertIn(user, latest["messages"])
        self.assertNotIn(summary, latest["messages"])
        self.assertIn("assistant: 0", latest["messages"][2]["content"])

    def test_token_calibration_is_rebuilt_from_measured_prior_usage(self):
        sid = self.store.create(self.root, "script-test")
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": "project rules"})
        self.store.append(sid, "model_request", {"raw_estimated_input": 100, "estimated_input": 100})
        self.store.append(sid, "usage", {"input_tokens": 200, "output_tokens": 20})
        result = self.agent(ScriptModel(DemoModel.text("已恢复"))).run("继续", session_id=sid)
        self.assertEqual(result.status, "completed")
        latest = [e["data"] for e in self.store.events(sid) if e["kind"] == "model_request"][-1]
        self.assertEqual(latest["estimated_input"], (latest["raw_estimated_input"] * 13 + 9) // 10)

    def test_reopened_trace_reconstructs_model_requests_and_incremental_checkpoints(self):
        sid = self.store.create(self.root, "fixture")
        request = {"model": "fixture", "messages": [{"role": "system", "content": "shared context"}], "tools": []}
        snapshots = [{"a.py": str(index), **({"b.py": "fixed"} if index < 5 else {})} for index in range(23)]
        for snapshot in snapshots:
            self.store.append(sid, "model_request", request)
            self.store.append(sid, "checkpoint", {"files": snapshot})
        self.store.close()
        self.store = Store(self.store_path)
        self.assertEqual(self.store.files_at(sid), snapshots[-1])
        events = self.store.events(sid)
        self.assertEqual([e["data"] for e in events if e["kind"] == "model_request"], [request] * 23)
        self.assertEqual([e["data"]["files"] for e in events if e["kind"] == "checkpoint"], snapshots)
        raw = self.store.events(sid, expand=False)
        self.assertEqual(sum("base" in e["data"] for e in raw if e["kind"] == "checkpoint"), 21)
        self.assertEqual(self.store.usage(sid)["requests"], 23)

    def test_large_snapshot_writes_a_workspace_warning(self):
        agent = self.agent(ScriptModel(DemoModel.text("完成")))
        files = {f"file_{index}.py": "fixture" for index in range(20001)}
        with patch.object(agent.workspace, "snapshot", return_value=files):
            result = agent.run("检查仓库")
        warnings = [event["data"] for event in self.store.events(result.session_id) if event["kind"] == "workspace_warning"]
        self.assertTrue(warnings)
        self.assertTrue(all(item["files"] == 20001 and ".gitignore" in item["message"] for item in warnings))

    def test_legacy_database_usage_backfills_once_and_stays_shared(self):
        sid = self.store.create(self.root, "fixture")
        child = self.store.create(self.root, "fixture", sid)
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": "legacy system"})
        with self.store.db:
            self.store.db.execute("DROP TABLE IF EXISTS usage_totals")
            for session, kind, data in (
                (sid, "model_request", {"model": "fixture", "messages": [], "tools": []}),
                (child, "usage", {"input_tokens": 10, "output_tokens": 2}),
            ):
                self.store.db.execute("INSERT INTO events(session_id,time,kind,data) VALUES (?,?,?,?)",
                                      (session, "2026-01-01T00:00:00+00:00", kind, json.dumps(data)))
        self.store.close()
        self.store = Store(self.store_path)
        self.assertEqual(self.store.usage(child)["input_tokens"], 10)
        self.store.append(child, "usage", {"input_tokens": 5, "output_tokens": 1, "cached_tokens": 2})
        self.store.close()
        self.store = Store(self.store_path)
        self.assertEqual(self.store.usage(sid), {"requests": 1, "input_tokens": 15, "output_tokens": 3,
                                                "cached_tokens": 2, "estimated": False})
        common = ["--store", str(self.store_path), "--json"]
        with redirect_stdout(StringIO()) as sessions:
            self.assertEqual(cli(["sessions", *common]), 0)
        self.assertIn(sid, {row["id"] for row in json.loads(sessions.getvalue())})
        with redirect_stdout(StringIO()) as trace:
            self.assertEqual(cli(["trace", sid, *common]), 0)
        self.assertIn({"model": "fixture", "messages": [], "tools": []},
                      [event["data"] for event in json.loads(trace.getvalue()) if event["kind"] == "model_request"])
        with patch("codeharness.cli.ChatModel", return_value=ScriptModel(DemoModel.text("已恢复"))), \
                redirect_stdout(StringIO()) as output:
            self.assertEqual(cli(["resume", sid, *common, "--base-url", "https://fixture.invalid/v1"]), 0)
        self.assertEqual(json.loads(output.getvalue())["usage"]["requests"], 2)

    def test_repeated_read_cycle_warns_then_stops(self):
        for width in (2, 3, 4):
            with self.subTest(width=width):
                calls = [DemoModel.call("search", {"query": str(i)}) for _ in range(3) for i in range(width)]
                model = ScriptModel(*calls)
                result = self.agent(model, limits=Limits(max_tokens=200000)).run("调查")
                self.assertEqual((result.status, result.usage["requests"]), ("stalled", width * 3))
                self.assertIn("反复出现", model.requests[2 * width]["messages"][-1]["content"])

    def test_budget_advice_and_unchanged_failures(self):
        model = ScriptModel(DemoModel.call("run_tests", {}), DemoModel.call("run_tests", {}), DemoModel.text("阻塞"))
        output = {"passed": False, "failure_lines": ["FAIL: cart"], "output": "x" * 7500}
        with patch.object(Agent, "_invoke_call", return_value=({}, {"ok": True, "output": output}, 1)):
            result = self.agent(model, limits=Limits(max_requests=3)).run("验证")
        self.assertEqual(result.verification, "failed")
        self.assertIn("优先验证", model.requests[1]["messages"][-1]["content"])
        self.assertIn("直接总结", model.requests[2]["messages"][-1]["content"])
        self.assertTrue(any("测试失败信息未改变" in m["content"] for m in self.store.messages(result.session_id)))
        self.assertFalse(any("[预算提醒]" in m["content"] for m in self.store.messages(result.session_id)))

    def test_consecutive_identical_reads_warn_then_stall(self):
        (self.root / "a.py").write_text("x = 1", encoding="utf-8")
        model = ScriptModel(*(DemoModel.call("read_file", {"path": "a.py"}) for _ in range(5)))
        result = self.agent(model).run("调查文件")
        self.assertEqual((result.status, result.usage["requests"]), ("stalled", 5))
        self.assertIn("重复相同操作 3 次", model.requests[3]["messages"][-1]["content"])
        warnings = [e for e in self.store.events(result.session_id) if e["kind"] == "tool_stall_warning"]
        self.assertEqual(len(warnings), 1)

    def test_stall_counter_continues_on_resume_without_duplicate_warning(self):
        (self.root / "a.py").write_text("x = 1", encoding="utf-8")
        first = ScriptModel(*(DemoModel.call("read_file", {"path": "a.py"}) for _ in range(3)))
        initial = self.agent(first, limits=Limits(max_requests=3)).run("调查文件")
        again = ScriptModel(*(DemoModel.call("read_file", {"path": "a.py"}) for _ in range(2)))
        resumed = self.agent(again).run("继续调查", session_id=initial.session_id)
        self.assertEqual((resumed.status, resumed.usage["requests"]), ("stalled", 5))
        warnings = [e for e in self.store.events(initial.session_id) if e["kind"] == "tool_stall_warning"]
        self.assertEqual(len(warnings), 1)

    def test_stall_warning_for_identical_errors_from_different_tools(self):
        model = ScriptModel(
            DemoModel.call("read_file", {"path": "../private.py"}),
            DemoModel.call("list_files", {"path": "../private.py"}),
            DemoModel.call("read_file", {"path": "../private.py"}),
            DemoModel.call("list_files", {"path": "../private.py"}),
            DemoModel.text("已定位原因"),
        )
        result = self.agent(model).run("调查文件")
        self.assertEqual(result.status, "completed")
        self.assertIn("连续 4 次返回相同错误", model.requests[4]["messages"][-1]["content"])

    def test_changed_file_and_intervening_edits_reset_stall_detection(self):
        path = self.root / "a.py"
        path.write_text("x = 1", encoding="utf-8")

        def edit(messages, tools):
            previous = json.loads(messages[-1]["content"])["output"]
            return DemoModel.call("edit_file", {"path": "a.py", "old_text": "x = 1", "new_text": "x = 2",
                                                "expected_sha256": previous["sha256"]})

        reads = [DemoModel.call("read_file", {"path": "a.py"}) for _ in range(4)]
        model = ScriptModel(*reads[:2], edit, *reads[2:], DemoModel.text("完成"))
        result = self.agent(model).run("修改文件")
        self.assertEqual(result.status, "unverified")
        self.assertEqual(path.read_text(encoding="utf-8"), "x = 2")
        self.assertFalse(any(e["kind"] == "tool_stall_warning" for e in self.store.events(result.session_id)))

    def test_failed_tests_are_authoritative_even_when_model_claims_success(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_failure.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_fail(self): self.fail('broken')\n", encoding="utf-8")
        model = ScriptModel(DemoModel.call("write_file", {"path": "a.py", "content": "pass"}),
                            DemoModel.call("run_tests", {}), DemoModel.text("成功"))
        result = self.agent(model).run("实现功能")
        self.assertEqual((result.status, result.verification), ("unverified", "failed"))

    def test_change_while_testing_marks_success_stale(self):
        def test_and_change(*args, **kwargs):
            (self.root / "changed.py").write_text("changed = True", encoding="utf-8")
            return {}, {"ok": True, "output": {"passed": True, "output": "OK"}}, 1

        model = ScriptModel(DemoModel.call("run_tests", {}), DemoModel.text("完成"))
        with patch.object(Agent, "_invoke_call", side_effect=test_and_change):
            result = self.agent(model).run("测试")
        self.assertEqual((result.status, result.verification), ("unverified", "stale"))
        self.assertTrue(json.loads(model.requests[1]["messages"][-1]["content"])["output"]["stale"])

    def test_verification_checks_current_content_even_if_metadata_is_unchanged(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8")
        file = self.root / "large_data.txt"
        file.write_bytes(b"a" * 2_000_001)

        def finish(messages, tools):
            stat = file.stat()
            file.write_bytes(b"b" * 2_000_001)
            os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return DemoModel.text("完成")

        model = ScriptModel(DemoModel.call("write_file", {"path": "a.py", "content": "x = 1\n"}),
                            DemoModel.call("run_tests", {}), finish)
        result = self.agent(model).run("实现功能")
        self.assertEqual((result.status, result.verification), ("unverified", "stale"))
        self.assertIn("large_data.txt", result.changed_files)

    def test_streaming_child_deltas_do_not_reach_main_session(self):
        class StreamingModel(ScriptModel):
            supports_stream = True

            def complete(self, messages, tools, max_tokens, *, timeout=None, on_delta=None):
                on_delta("text", str(len(self.requests)))
                return super().complete(messages, tools, max_tokens, timeout=timeout)

        model = StreamingModel(DemoModel.call("delegate", {"task": "检查"}), DemoModel.text("内部结果"),
                               DemoModel.text("完成"))
        received = []
        result = self.agent(model, on_delta=lambda _, text: received.append(text)).run("调查")
        self.assertEqual(result.status, "completed")
        self.assertEqual(received, ["0", "2"])

    def test_budget_is_shared_with_readonly_child(self):
        model = ScriptModel(DemoModel.call("delegate", {"task": "列出文件"}),
                            DemoModel.call("list_files", {}), DemoModel.text("没有文件"))
        result = self.agent(model, limits=Limits(max_requests=3)).run("检查仓库")
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(result.usage["requests"], 3)

    def test_child_has_no_write_execute_or_recursive_delegate_tools(self):
        def inspect(messages, tools):
            names = {tool["function"]["name"] for tool in tools}
            self.assertFalse({"write_file", "edit_file", "apply_patch", "run_tests", "delegate"} & names)
            return DemoModel.call("write_file", {"path": "illegal.py", "content": "x"})
        model = ScriptModel(DemoModel.call("delegate", {"task": "尝试写入"}), inspect,
                            DemoModel.text("权限已阻止"), DemoModel.text("结束"))
        result = self.agent(model).run("检查权限")
        self.assertEqual(result.status, "completed")
        self.assertFalse((self.root / "illegal.py").exists())
        children = [s for s in self.store.sessions() if s["parent_id"] == result.session_id]
        self.assertEqual([s["status"] for s in children], ["completed"])

    def test_actual_model_inputs_can_be_reconstructed(self):
        model = ScriptModel(DemoModel.call("list_files", {}), DemoModel.text("完成"))
        result = self.agent(model).run("列出文件")
        self.assertEqual(result.status, "completed")
        requests = [e["data"] for e in self.store.events(result.session_id) if e["kind"] == "model_request"]
        self.assertEqual(len(requests), len(model.requests))
        for sent, saved in zip(model.requests, requests):
            self.assertEqual(sent, {k: saved[k] for k in ("messages", "tools", "max_tokens")})

    def test_resume_does_not_replay_uncertain_write(self):
        sid = self.store.create(self.root, "script-test")
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "checkpoint", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": Context(self.root).system()})
        self.store.append(sid, "message", {"role": "user", "content": "创建文件一次"})
        call = DemoModel.call("write_file", {"path": "once.py", "content": "once"}).message
        self.store.append(sid, "message", call)
        self.store.append(sid, "tool_started", {"call_id": call["tool_calls"][0]["id"], "name": "write_file"})
        (self.root / "once.py").write_text("once", encoding="utf-8")
        self.store.close()
        self.store = Store(self.store_path)

        def check_recovery(messages, tools):
            self.assertTrue(any(m["role"] == "tool" and "不确定" in m["content"] for m in messages))
            self.assertTrue(any(m["role"] == "user" and "once.py" in m["content"] for m in messages))
            return DemoModel.text("检查后保留已有文件")
        result = self.agent(ScriptModel(check_recovery)).run("继续", session_id=sid)
        self.assertEqual(result.status, "unverified")
        self.assertEqual((self.root / "once.py").read_text(encoding="utf-8"), "once")
        self.assertEqual(result.changed_files, ["once.py"])

    def test_repair_reused_call_id_only_uses_current_batch_evidence(self):
        for with_turn in (False, True):
            with self.subTest(with_turn=with_turn):
                sid = self.store.create(self.root, "script-test")
                for turn in (1, 2):
                    call = DemoModel.call("write_file", {"path": f"{turn}.py", "content": "pass"}).message
                    call["tool_calls"][0]["id"] = "same"
                    self.store.append(sid, "message", call)
                    event = {"call_id": "same", "name": "write_file", "effect": "write"}
                    if with_turn:
                        event["turn"] = turn
                    self.store.append(sid, "tool_started", event)
                    if turn == 1:
                        self.store.append(sid, "tool_finished", {**event, "result": {"ok": True}})
                        self.store.append(sid, "message", {"role": "tool", "tool_call_id": "same",
                                                          "content": '{"ok": true}'})
                self.store.repair_pending(sid)
                self.store.repair_pending(sid)
                replies = [json.loads(m["content"]) for m in self.store.messages(sid) if m["role"] == "tool"]
                self.assertEqual(len(replies), 2)
                self.assertIn("不确定", replies[1]["error"])

    def test_recorded_tool_result_repaired_without_running_tool_again(self):
        sid = self.store.create(self.root, "script-test")
        call = DemoModel.call("write_file", {"path": "never.py", "content": "never"}).message
        self.store.append(sid, "message", call)
        cid = call["tool_calls"][0]["id"]
        result = {"ok": True, "output": {"path": "already.py"}}
        self.store.append(sid, "tool_finished", {"call_id": cid, "result": result})
        self.store.repair_pending(sid)
        self.store.repair_pending(sid)
        tools = [m for m in self.store.messages(sid) if m["role"] == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(json.loads(tools[0]["content"]), result)
        self.assertFalse((self.root / "never.py").exists())

    def test_model_failure_is_persisted_and_resumable(self):
        def fail(messages, tools):
            raise ModelError("test transport failed")
        result = self.agent(ScriptModel(fail)).run("检查仓库")
        self.assertEqual(result.status, "error")
        resumed = self.agent(ScriptModel(DemoModel.text("已恢复"))).run("继续", session_id=result.session_id)
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(resumed.usage["requests"], 2)

    def test_model_retry_counts_attempts_and_unknown_usage(self):
        def transient(messages, tools):
            raise ModelError("HTTP 429", retryable=True, retry_after=0)
        model = ScriptModel(transient, DemoModel.text("恢复"))
        with patch("codeharness.runtime.time.sleep") as sleep:
            result = self.agent(model, limits=Limits(max_seconds=5)).run("检查")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.usage["requests"], 2)
        self.assertTrue(result.usage["estimated"])
        self.assertTrue(all(0 < value <= 5 for value in model.timeouts))
        sleep.assert_called_once_with(0)
        events = self.store.events(result.session_id)
        self.assertEqual(len([e for e in events if e["kind"] == "model_retry"]), 1)
        self.assertEqual(len([e for e in events if e["kind"] == "usage" and e["data"].get("failed_attempt")]), 1)

    def test_retry_never_exceeds_request_budget(self):
        def transient(messages, tools):
            raise ModelError("HTTP 503", retryable=True, retry_after=0)
        model = ScriptModel(transient, DemoModel.text("不应发送"))
        with patch("codeharness.runtime.time.sleep") as sleep:
            result = self.agent(model, limits=Limits(max_requests=1)).run("检查")
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.usage["requests"], 1)
        sleep.assert_not_called()

    def test_rate_limit_retry_does_not_burn_output_token_budget(self):
        def limited(messages, tools):
            raise ModelError("HTTP 429", retryable=True, retry_after=0, consume_output_budget=False)
        model = ScriptModel(limited, limited, DemoModel.text("恢复成功"))
        limits = Limits(max_requests=4, output_tokens=1500)
        agent = self.agent(model, limits=limits)
        context = Context(self.root, limits.context_chars)
        messages = [{"role": "system", "content": context.system()}, {"role": "user", "content": "检查"}]
        schemas = agent._registry("unused", context, False, 0).schemas()
        limits.max_tokens = estimate_json([messages, schemas]) + 256
        with patch("codeharness.runtime.time.sleep"):
            result = agent.run("检查")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.usage["requests"], 3)
        self.assertEqual([r["max_tokens"] for r in model.requests], [256, 256, 256])
        self.assertEqual(result.usage["output_tokens"], 30)

    def test_retry_never_exceeds_estimated_token_budget(self):
        def transient(messages, tools):
            raise ModelError("HTTP 503", retryable=True, retry_after=0)
        model = ScriptModel(transient, DemoModel.text("不应发送"))
        limits = Limits(output_tokens=256)
        agent = self.agent(model, limits=limits)
        context = Context(self.root, limits.context_chars)
        messages = [{"role": "system", "content": context.system()}, {"role": "user", "content": "检查"}]
        schemas = agent._registry("unused", context, False, 0).schemas()
        limits.max_tokens = estimate_json([messages, schemas]) + 256
        with patch("codeharness.runtime.time.sleep") as sleep:
            result = agent.run("检查")
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.usage["requests"], 1)
        self.assertEqual(result.usage["input_tokens"] + result.usage["output_tokens"], limits.max_tokens)
        sleep.assert_not_called()

    def test_retry_does_not_wait_past_deadline(self):
        def transient(messages, tools):
            raise ModelError("HTTP 429", retryable=True, retry_after=60)
        with patch("codeharness.runtime.time.sleep") as sleep:
            result = self.agent(ScriptModel(transient), limits=Limits(max_seconds=5)).run("检查")
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.usage["requests"], 1)
        sleep.assert_not_called()

    def test_mixed_retries_use_physical_attempt_numbers(self):
        def truncate(messages, tools):
            raise ModelError("length", truncated=True, usage=(10, 5))

        def transient(messages, tools):
            raise ModelError("HTTP 502", retryable=True, retry_after=0)

        model = ScriptModel(truncate, transient, truncate, DemoModel.text("完成"))
        result = self.agent(model, limits=Limits(model_attempts=2, max_requests=4)).run("检查")
        self.assertEqual((result.status, result.usage["requests"]), ("completed", 4))
        events = self.store.events(result.session_id, expand=False)
        attempts = [(e["kind"], e["data"]["attempt"]) for e in events
                    if e["kind"] in ("model_truncated", "model_error")]
        self.assertEqual(attempts, [("model_truncated", 1), ("model_error", 2), ("model_truncated", 3)])
        self.assertEqual([e["data"]["next_attempt"] for e in events if e["kind"] == "model_retry"], [3])
        self.assertEqual([e["data"]["attempt"] for e in events if e["kind"] == "usage"], [1, 2, 3, 4])

    def test_retry_attempt_limit(self):
        def transient(messages, tools):
            raise ModelError("HTTP 502", retryable=True, retry_after=0)
        with patch("codeharness.runtime.time.sleep") as sleep:
            result = self.agent(ScriptModel(transient, transient), limits=Limits(model_attempts=2)).run("检查")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.usage["requests"], 2)
        sleep.assert_called_once()

    def test_access_denied_in_child_stops_root_tool_batch(self):
        delegated = DemoModel.call("delegate", {"task": "检查项目"})
        delegated.message["tool_calls"] += DemoModel.call("write_file", {"path": "later.py", "content": "pass"}).message["tool_calls"]

        def denied(messages, tools):
            raise ModelError("HTTP 401", access_denied=True)

        model = ScriptModel(delegated, denied, DemoModel.text("不应发送"))
        result = self.agent(model).run("检查项目")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.usage["requests"], 2)
        self.assertFalse((self.root / "later.py").exists())

    def test_failed_test_invocation_invalidates_previous_verification(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
        model = ScriptModel(DemoModel.call("write_file", {"path": "a.py", "content": "pass\n"}),
                            DemoModel.call("run_tests", {}), DemoModel.call("run_tests", {"path": "missing"}),
                            DemoModel.text("完成"))
        result = self.agent(model).run("实现功能")
        self.assertEqual((result.status, result.verification), ("unverified", "failed"))

    def test_workspace_without_skills_omits_skill_tool_and_system_section(self):
        model = ScriptModel(DemoModel.text("完成"))
        self.agent(model).run("检查仓库")
        request = model.requests[0]
        self.assertNotIn("load_skill", {tool["function"]["name"] for tool in request["tools"]})
        self.assertNotIn("Skills", request["messages"][0]["content"])

    def test_skill_body_is_loaded_only_when_requested(self):
        directory = self.root / ".codeharness" / "skills" / "verify"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_bytes(
            "\ufeff---\ndescription: 验证方法\n---\nUNIQUE_SKILL_BODY".encode("utf-8"))
        systems = []

        def first(messages, tools):
            self.assertIn("load_skill", {tool["function"]["name"] for tool in tools})
            self.assertNotIn("UNIQUE_SKILL_BODY", messages[0]["content"])
            self.assertIn("验证方法", messages[0]["content"])
            systems.append(messages[0])
            reply = DemoModel.call("load_skill", {"name": "verify"})
            reply.message["tool_calls"].extend(DemoModel.call("list_files", {}).message["tool_calls"])
            return reply
        def second(messages, tools):
            self.assertEqual(messages[0], systems[0])
            self.assertEqual([message["role"] for message in messages[-3:]], ["tool", "tool", "user"])
            self.assertNotIn("UNIQUE_SKILL_BODY", messages[-3]["content"])
            self.assertIn("UNIQUE_SKILL_BODY", messages[-1]["content"])
            return DemoModel.text("完成")
        result = self.agent(ScriptModel(first, second)).run("检查仓库")
        self.assertEqual(result.status, "completed", result.answer)

    def test_readonly_tools_do_not_write_intermediate_checkpoints(self):
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        model = ScriptModel(DemoModel.call("list_files", {}),
                            DemoModel.call("read_file", {"path": "a.py"}),
                            DemoModel.text("完成"))
        result = self.agent(model).run("只读检查")
        checkpoints = [e for e in self.store.events(result.session_id) if e["kind"] == "checkpoint"]
        self.assertEqual(len(checkpoints), 1)

    def test_parallel_reads_overlap_and_are_recorded_in_model_call_order(self):
        batch = DemoModel.call("read_file", {"path": "slow.py"})
        batch.message["tool_calls"].extend(DemoModel.call("read_file", {"path": "fast.py"}).message["tool_calls"])
        agent = self.agent(ScriptModel(batch, DemoModel.text("完成")))
        create_registry = agent._registry
        barrier = Barrier(2, timeout=1)
        finished = []

        def read(path):
            barrier.wait()
            time.sleep(0.04 if path == "slow.py" else 0.01)
            finished.append(path)
            return {"path": path}

        def with_slow_read(*args):
            registry = create_registry(*args)
            registry.tools["read_file"].execute = read
            return registry

        with patch.object(agent, "_registry", side_effect=with_slow_read):
            result = agent.run("读取两个文件")
        self.assertEqual(result.status, "completed")
        self.assertEqual(finished, ["fast.py", "slow.py"])
        events = [e for e in self.store.events(result.session_id) if e["kind"] in {"tool_started", "tool_finished"}]
        self.assertEqual([e["kind"] for e in events], ["tool_started"] * 2 + ["tool_finished"] * 2)
        self.assertEqual([e["data"]["result"]["output"]["path"] for e in events[2:]], ["slow.py", "fast.py"])

    def test_mixed_write_and_read_in_a_batch_remain_serial(self):
        batch = DemoModel.call("write_file", {"path": "new.py", "content": "made = True"})
        batch.message["tool_calls"].extend(DemoModel.call("read_file", {"path": "new.py"}).message["tool_calls"])
        result = self.agent(ScriptModel(batch, DemoModel.text("完成"))).run("先写再读")
        events = [e for e in self.store.events(result.session_id) if e["kind"] in {"tool_started", "tool_finished"}]
        self.assertEqual([e["kind"] for e in events], ["tool_started", "tool_finished"] * 2)
        self.assertIn("made = True", events[-1]["data"]["result"]["output"]["content"])

    def test_repair_pending_distinguishes_unstarted_and_interrupted_calls(self):
        sid = self.store.create(self.root, "script-test")
        c1 = DemoModel.call("write_file", {"path": "a.py", "content": "1"}).message["tool_calls"][0]
        c2 = DemoModel.call("write_file", {"path": "b.py", "content": "2"}).message["tool_calls"][0]
        self.store.append(sid, "message", {"role": "assistant", "content": "", "tool_calls": [c1, c2]})
        self.store.append(sid, "tool_started", {"call_id": c1["id"], "name": "write_file"})
        self.store.repair_pending(sid)
        tools = {m["tool_call_id"]: json.loads(m["content"]) for m in self.store.messages(sid) if m["role"] == "tool"}
        self.assertIn("不确定", tools[c1["id"]]["error"])
        self.assertIn("尚未执行", tools[c2["id"]]["error"])
        reconciled = {e["data"]["call_id"]: e["data"] for e in self.store.events(sid) if e["kind"] == "tool_reconciled"}
        self.assertTrue(reconciled[c1["id"]]["started"])
        self.assertFalse(reconciled[c2["id"]]["started"])

    def test_resume_without_checkpoint_falls_back_to_baseline(self):
        sid = self.store.create(self.root, "script-test")
        self.store.append(sid, "baseline", {"files": {}})
        self.store.append(sid, "message", {"role": "system", "content": Context(self.root).system()})
        self.store.append(sid, "message", {"role": "user", "content": "检查"})
        (self.root / "external.py").write_text("added", encoding="utf-8")
        def check(messages, tools):
            self.assertTrue(any(m["role"] == "user" and "external.py" in m["content"] for m in messages))
            return DemoModel.text("已感知外部改动")
        result = self.agent(ScriptModel(check)).run("继续", session_id=sid)
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.changed_files, ["external.py"])

    def test_low_remaining_token_budget_stops_as_budget_exhausted(self):
        model = ScriptModel(DemoModel.text("不应调用"))
        result = self.agent(model, limits=Limits(max_tokens=300, output_tokens=2048)).run("检查")
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(len(model.requests), 0)

    def test_timeout_inside_tool_loop_reports_timeout_status(self):
        c1 = DemoModel.call("list_files", {}).message["tool_calls"][0]
        c2 = DemoModel.call("list_files", {}).message["tool_calls"][0]
        batch = DemoModel.text("")
        batch.message = {"role": "assistant", "content": "", "tool_calls": [c1, c2]}
        clock = [0.0]
        def observe(kind, data):
            if kind == "tool":
                clock[0] = 11.0
        with patch("codeharness.runtime.time.monotonic", side_effect=lambda: clock[0]):
            result = self.agent(ScriptModel(batch), limits=Limits(max_seconds=10), observe=observe).run("批量读取")
        self.assertEqual(result.status, "timeout")
        started = [e["data"]["call_id"] for e in self.store.events(result.session_id) if e["kind"] == "tool_started"]
        self.assertEqual(started, [c1["id"]])

    def test_plugin_unexpected_error_does_not_leave_session_running(self):
        bad_runtime = Path(self.temp.name) / "boom_plugin.py"
        bad_runtime.write_text(
            "from codeharness.tools import Tool, parameters\n"
            "def register(r):\n"
            "    r.register(Tool('boom', 'boom', parameters({}), lambda: (_ for _ in ()).throw(RuntimeError('kapow'))))\n",
            encoding="utf-8",
        )
        def after_boom(messages, tools):
            payload = json.loads(messages[-1]["content"])
            self.assertFalse(payload["ok"])
            self.assertIn("RuntimeError: kapow", payload["error"])
            return DemoModel.text("已处理插件异常")
        result = self.agent(ScriptModel(DemoModel.call("boom", {}), after_boom), plugins=[bad_runtime]).run("调用插件")
        self.assertEqual(result.status, "completed")

        bad_load = Path(self.temp.name) / "broken_load.py"
        bad_load.write_text("def not_register(): pass\n", encoding="utf-8")
        failed = self.agent(ScriptModel(), plugins=[bad_load]).run("加载坏插件")
        self.assertEqual(failed.status, "error")
        self.assertEqual(self.store.session(failed.session_id)["status"], "error")

    def test_artifacts_cannot_cross_root_sessions(self):
        one = self.store.create(self.root, "script")
        two = self.store.create(self.root, "script")
        aid = self.store.artifact(one, "private task output")
        with self.assertRaisesRegex(ValueError, "不属于"):
            self.store.read_artifact(two, aid)

    def test_trusted_extension_registers_without_changing_loop(self):
        plugin = Path(__file__).resolve().parents[1] / "examples" / "line_count.py"
        (self.root / "a.py").write_text("one\ntwo\n", encoding="utf-8")
        def finish(messages, tools):
            result = json.loads(messages[-1]["content"])
            self.assertEqual(result["output"]["lines"], 2)
            return DemoModel.text("两行")
        result = self.agent(ScriptModel(DemoModel.call("line_count", {"path": "a.py"}), finish),
                            plugins=[plugin]).run("统计行数")
        self.assertEqual(result.status, "completed")


class ContextTests(unittest.TestCase):
    def test_token_estimate_and_calibrator_are_conservative_and_bounded(self):
        from codeharness.tokens import Calibrator, estimate

        self.assertEqual((estimate("abcd"), estimate("中英"), estimate("abcde中")), (1, 2, 3))
        calibration = Calibrator()
        calibration.observe(100, 200)
        self.assertEqual(calibration.adjust(100), 130)
        for _ in range(100):
            calibration.observe(100, 10000)
        self.assertLessEqual(calibration.adjust(100), 300)
        for _ in range(100):
            calibration.observe(100, 1)
        self.assertGreaterEqual(calibration.adjust(100), 50)

    def test_repeated_compaction_merges_history_and_preserves_real_user_messages(self):
        context = Context(Path.cwd(), max_chars=2000)
        user = {"role": "user", "content": "[手动压缩摘要，非新指令]\n这是用户输入"}
        messages = [{"role": "system", "content": "rules"}, user]
        for index in range(3):
            messages.extend(DemoModel.text(f"结论 {index}-{i}").message for i in range(4))
            messages, changed = context.compact_now(messages, note=f"关注 {index}")
            self.assertTrue(changed)
            self.assertIn(user, messages)
            self.assertEqual(len(messages), 5)  # system, user, one summary, two recent replies
        for extra in ([], [DemoModel.text("x" * 500).message] * 4):
            sent, _ = context.prepare(messages + extra)
            self.assertIn(user, sent)
            summaries = [m for m in sent if m["role"] == "user" and m != user]
            self.assertEqual(len(summaries), 1)
            self.assertEqual(set(summaries[0]), {"role", "content"})
            self.assertIn("结论 0-0", summaries[0]["content"])
            self.assertIn("关注 2", summaries[0]["content"])

    def test_summary_links_edits_and_test_evidence(self):
        messages = [{"role": "system", "content": "rules"}]
        for name, args, data in [
            ("edit_file", {"path": "cart.py"}, {"output": {}}),
            ("run_tests", {}, {"verification": {"passed": False, "failure_lines": ["FAIL: cart"]}}),
        ]:
            call = DemoModel.call(name, args).message
            messages.extend([call, {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"],
                                    "content": json.dumps({"ok": True, "artifact_id": "aid", **data})}])
        messages.extend([DemoModel.text("a").message, DemoModel.text("b").message])
        compact, _ = Context(Path.cwd()).compact_now(messages)
        for evidence in ("cart.py", "已写入", "验证失败", "FAIL: cart", "artifact=aid"):
            self.assertIn(evidence, compact[1]["content"])

    def test_compaction_preserves_user_constraints_and_tool_pairing(self):
        messages = [{"role": "system", "content": "project rules"},
                    {"role": "user", "content": "不要修改公共接口"}]
        for i in range(6):
            call = DemoModel.call("read_file", {"path": f"{i}.py"}).message
            messages += [call, {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"],
                                "content": json.dumps({"output": "x" * 4000, "artifact_id": str(i)})}]
        messages.append({"role": "user", "content": "另外保留兼容性"})
        prepared, compacted = Context(Path.cwd(), max_chars=4000).prepare(messages)
        self.assertTrue(compacted)
        systems = [m for m in prepared if m["role"] == "system"]
        self.assertEqual(len(systems), 1)
        self.assertEqual(prepared[0], messages[0])
        users = [m["content"] for m in prepared if m["role"] == "user"]
        self.assertEqual([users[0], users[2]], ["不要修改公共接口", "另外保留兼容性"])
        self.assertTrue(users[1].startswith("[运行时摘要，非新指令]"))
        calls = {c["id"] for m in prepared for c in m.get("tool_calls", [])}
        results = {m["tool_call_id"] for m in prepared if m["role"] == "tool"}
        self.assertEqual(calls, results)
        self.assertLess(len(json.dumps(prepared)), len(json.dumps(messages)))

    def test_compaction_avoids_false_positive_and_trims_kept_tool_outputs(self):
        minimal = [{"role": "system", "content": "s" * 3000}, {"role": "user", "content": "u" * 2000}]
        prepared, compacted = Context(Path.cwd(), max_chars=2000).prepare(minimal)
        self.assertFalse(compacted)
        self.assertEqual(prepared, minimal)

        c1 = DemoModel.call("read_file", {"path": "a.py"}).message
        c2 = DemoModel.call("read_file", {"path": "b.py"}).message
        heavy = [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "任务"},
            c1,
            {"role": "tool", "tool_call_id": c1["tool_calls"][0]["id"],
             "content": json.dumps({"ok": True, "artifact_id": "aid-1", "output": "x" * 3000})},
            c2,
            {"role": "tool", "tool_call_id": c2["tool_calls"][0]["id"],
             "content": json.dumps({"ok": True, "artifact_id": "aid-2", "output": "y" * 100})},
        ]
        trimmed, did_compact = Context(Path.cwd(), max_chars=2000).prepare(heavy)
        self.assertTrue(did_compact)
        first_tool = json.loads(trimmed[3]["content"])
        self.assertEqual(first_tool["artifact_id"], "aid-1")
        self.assertTrue(first_tool["truncated"])
        self.assertLess(len(json.dumps(trimmed)), len(json.dumps(heavy)))


if __name__ == "__main__":
    unittest.main()
