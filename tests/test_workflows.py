import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from codeharness.demo import DemoModel
from codeharness.gui import replay
from codeharness.runtime import Agent
from codeharness.store import Store
from codeharness.tools import Policy


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = Store(self.root / ".codeharness/state.sqlite3")
        self.addCleanup(self.db.close)
        self.agent = Agent(None, self.root, self.db, Policy(allow_exec=True))
        self.addCleanup(self.agent.close)
        (self.root / "tests").mkdir()
        (self.root / "cart.py").write_text("def total(): return 0\n", encoding="utf-8")
        self.test_file = self.root / "tests/test_cart.py"
        self.test_file.write_text("import unittest\nfrom cart import total\n"
                                  "class Cart(unittest.TestCase):\n"
                                  "    def test_total(self): self.assertEqual(total(), 1)\n", encoding="utf-8")

    def test_impact_selection_preview_run_and_replay(self):
        for args in (["init", "-q"], ["add", "tests", "cart.py"], ["-c", "user.name=Test",
                     "-c", "user.email=test@example.org", "commit", "-qm", "base"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        (self.root / "cart.py").write_text("def total(): return 1\n", encoding="utf-8")
        preview = self.agent.run("/test")
        sid = preview.session_id
        self.assertEqual(preview.verification, "not_run")
        self.assertEqual(self.db.latest_data(sid, "analysis")["targets"], ["tests/test_cart.py"])
        result = self.agent.run("/test run", session_id=sid)
        self.assertEqual(result.verification, "passed", result.answer)
        self.assertEqual(result.usage["requests"], 0)
        self.test_file.write_text("raise RuntimeError()", encoding="utf-8")
        recorded = replay(self.db, sid)["steps"]
        test, = [s for s in recorded if s["kind"] == "tool_finished"]
        self.assertTrue(test["passed"])
        self.assertEqual(test["path"], "tests/test_cart.py")
        self.assertEqual(len(self.db.turns(sid)), 2)

    def test_failure_stops_batch_and_retains_error(self):
        result = self.agent.run("/test run tests/test_cart.py\ntests")
        self.assertEqual((result.status, result.verification), ("error", "failed"))
        self.assertIn("AssertionError", result.answer)
        report = self.db.latest_data(result.session_id, "analysis")
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(len(self.db.events(result.session_id, kinds=("tool_started",))), 1)

    def test_impact_display_limit_does_not_limit_selected_tests(self):
        for i in range(31):
            (self.root / f"tests/test_{i:02}.py").write_text(
                "from cart import total\ndef test_price(): assert total() == 1\n", encoding="utf-8")
        self.test_file.write_text("import unittest\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "tests", "cart.py"], ["-c", "user.name=Test",
                     "-c", "user.email=test@example.org", "commit", "-qm", "base"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        (self.root / "cart.py").write_text("def total(): return 1\n", encoding="utf-8")
        impact = self.agent.run("/impact")
        self.assertNotIn("test_30.py", impact.answer.split("建议测试 ")[-1])
        preview = self.agent.run("/test")
        targets = self.db.latest_data(preview.session_id, "analysis")["targets"]
        self.assertEqual(len(targets), 31)
        self.agent.run_selected_test = Mock(side_effect=lambda state, registry, runner, path, initial:
                                            {"output": {"passed": path != "tests/test_30.py"}})
        result = self.agent.run("/test run")
        self.assertEqual(result.status, "error")
        self.assertEqual([call.args[3] for call in self.agent.run_selected_test.call_args_list], targets)

    def test_permission_disabled_tool_and_unsafe_target(self):
        self.agent.policy = Policy()
        self.agent.executor = Mock()
        denied = self.agent.run("/test run tests")
        self.assertIn("权限被拒绝", denied.answer)
        self.assertEqual(self.agent.run("/test run ../tests").status, "error")
        self.agent.disabled_tools = {"run_tests"}
        self.assertIn("未启用", self.agent.run("/test run tests").answer)
        self.agent.executor.run_argv.assert_not_called()

    def test_workspace_change_invalidates_success(self):
        with self.test_file.open("a", encoding="utf-8") as f:
            f.write("from pathlib import Path\nPath('marker.py').touch()\n")
        (self.root / "cart.py").write_text("def total(): return 1\n", encoding="utf-8")
        result = self.agent.run("/test run tests")
        self.assertEqual(result.verification, "stale")
        self.assertEqual(result.status, "error")

    def test_custom_store_does_not_invalidate_selected_tests(self):
        (self.root / "cart.py").write_text("def total(): return 1\n", encoding="utf-8")
        (self.root / "project.db").write_bytes(b"data")
        store = Store(self.root / "trace.db")
        self.addCleanup(store.close)
        agent = Agent(None, self.root, store, Policy(allow_exec=True))
        self.addCleanup(agent.close)
        result = agent.run("/test run tests/test_cart.py")
        self.assertEqual((result.status, result.verification), ("completed", "passed"), result.answer)
        self.assertEqual(result.changed_files, [])
        self.assertEqual(set(store.files_at(result.session_id)), {"cart.py", "tests/test_cart.py", "project.db"})

    def test_interrupted_second_test_invalidates_previous_pass_on_resume(self):
        sid = self.agent.run("/plan list 修复 | 测试").session_id
        (self.root / "cart.py").write_text("def total(): return 1\n", encoding="utf-8")
        outcomes = [Mock(exit_code=0, output="Ran 1 test\nOK"), KeyboardInterrupt()]
        with patch("codeharness.tools.LocalExecutor.run_argv", side_effect=outcomes):
            stopped = self.agent.run("/test run tests/test_cart.py\ntests", session_id=sid)
        self.assertEqual((stopped.status, stopped.verification), ("cancelled", "stale"))
        resumed = self.agent.run("/plan", session_id=sid)
        self.assertEqual((resumed.status, resumed.verification), ("unverified", "stale"))
        self.assertEqual(self.agent.run("/test run tests", session_id=sid).status, "verified")

    def test_manual_plan_history_resume_and_fork(self):
        result = self.agent.run("/plan 购物车\n定位计算\n修复\n测试")
        sid = result.session_id
        point = self.db.turns(sid)[0]["event_id"]
        self.agent.run("/plan start 1", session_id=sid)
        self.agent.run("/plan start 2", session_id=sid)
        self.agent.run("/plan done 2", session_id=sid)
        self.agent.run("/plan add 回归", session_id=sid)
        self.assertEqual(self.agent.run("/plan done 99", session_id=sid).status, "error")
        current = self.agent.run("/plan", session_id=sid)
        self.assertIn("1/4", current.answer)
        self.assertEqual(current.usage["requests"], 0)
        self.assertEqual(self.db.latest_data(sid, "plan")["items"][0]["state"], "todo")
        branch = self.db.fork(sid, point)
        self.assertIn("0/3", self.agent.run("/plan", session_id=branch).answer)
        self.assertIn("1/4", replay(self.db, sid)["steps"][-2]["text"])

    def test_model_planning_is_readonly_and_bad_response_preserves_plan(self):
        model = self.agent.model = DemoModel()
        model.complete = Mock(side_effect=[DemoModel.text(json.dumps(["定位", "验证"])), DemoModel.text("bad")])
        plan = self.agent.run("/plan 排查计算错误")
        self.assertEqual(plan.usage["requests"], 1)
        tools = {t["function"]["name"] for t in model.complete.call_args.args[1]}
        self.assertFalse({"run_tests", "edit_file", "bash", "delegate"} & tools)
        invalid = self.agent.run("/plan 新目标", session_id=plan.session_id)
        self.assertEqual(invalid.status, "error")
        self.assertIn("排查计算错误", self.agent.run("/plan", session_id=plan.session_id).answer)
