import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from codeharness.cli import run_chat
from codeharness.demo import DemoModel
from codeharness.gui import Workbench, replay
from codeharness.runtime import Agent, Limits
from codeharness.store import Store
from codeharness.tools import Policy


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = Store(self.root / ".codeharness/state.sqlite3")
        self.addCleanup(self.db.close)
        self.model = DemoModel()
        self.agent = Agent(self.model, self.root, self.db, Policy(True, True))
        self.addCleanup(self.agent.close)
        self.finding = {"file": "src/shop/price.py", "line": 2, "severity": "high", "issue": "除数为零"}
        self.write("src/shop/price.py", "def ratio(a, b):\n    return a / b if b else 0\n\ndef other(): pass\n")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def change(self):
        for args in (["init", "-q"], ["add", "src"], ["-c", "user.name=Test", "-c", "user.email=t@example.org",
                                                       "commit", "-qm", "base"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        self.write(self.finding["file"], "def ratio(a, b):\n    return a / b\n\ndef other(): pass\n")

    def script(self, *responses):
        replies = iter(responses)
        self.schemas = []

        def complete(messages, tools, *args, **kwargs):
            self.schemas.append({t["function"]["name"] for t in tools})
            return DemoModel.text(next(replies))

        self.model.complete = complete

    def test_review_is_readonly_and_replayable(self):
        self.change()
        self.model.supports_stream = True
        self.agent.on_delta = lambda *args: None
        self.script(json.dumps([self.finding]), "KEEP", "继续")
        self.assertTrue({"review", "impact"} <= self.agent.commands().keys())
        result = self.agent.run("/review src/shop")
        self.assertEqual(result.status, "completed", result.answer)
        self.assertEqual(result.usage["requests"], 2)
        for schemas in self.schemas:
            self.assertFalse({"write_file", "run_tests", "delegate", "bash", "edit_file"} & schemas)
        self.assertIn("price.py:2", result.answer)
        self.assertFalse(result.changed_files)
        sid = result.session_id
        self.write(self.finding["file"], "pass")
        turn = self.db.turns(sid)[0]["event_id"]
        fork = self.db.fork(sid, turn)
        for session in (sid, fork):
            report, = [s["analysis"] for s in replay(self.db, session)["steps"] if "analysis" in s]
            self.assertIn("+    return a / b", report["findings"][0]["diff"])
            self.assertEqual(len(report["sessions"]), 2)
        self.assertEqual(len(self.schemas), 2)
        self.assertEqual(self.agent.run("继续", session_id=sid).answer, "继续")

    def test_review_rejects_invalid_or_unverified_results(self):
        self.change()
        for answers in (("bad",), (json.dumps([{**self.finding, "line": 5}]),),
                        (json.dumps([self.finding]), "maybe")):
            self.script(*answers)
            result = self.agent.run("/review")
            self.assertEqual(result.status, "error")
            self.assertEqual(len(self.schemas), len(answers))
        self.script(json.dumps([self.finding]), "DROP")
        self.assertIn("未发现", self.agent.run("/review").answer)
        self.agent.limits = Limits(max_requests=1)
        self.script(json.dumps([self.finding]))
        self.assertEqual(self.agent.run("/review").status, "budget_exhausted")
        self.assertEqual(len(self.schemas), 1)

    def test_empty_or_disabled_review_never_calls_model(self):
        self.change()
        self.script()
        self.assertIn("没有可审查", self.agent.run("/review no-change.py").answer)
        self.agent.disabled_tools = {"git_diff"}
        self.assertEqual(self.agent.run("/review").status, "error")
        self.assertFalse(self.schemas)

    def test_impact_follows_imports_and_only_changed_symbols(self):
        self.write("src/shop/cart.py", "from .price import ratio as calc\ndef total(): return calc(1, 0)\n")
        self.write("tests/test_cart.py", "import shop.cart as c\ndef test_total(): assert c.total() == 0\n")
        self.write("tests/test_other.py", "from shop.price import other\nfrom misc import ratio\nother()\nratio()\n")
        self.write("bad.py", "def broken(")
        self.change()
        self.script()
        result = self.agent.run("/impact")
        self.assertEqual(result.status, "completed", result.answer)
        self.assertFalse(self.schemas)
        report = self.db.latest_data(result.session_id, "analysis")
        self.assertEqual(report["tests"], ["tests/test_cart.py"])
        self.assertEqual([c["depth"] for c in report["calls"] if c["callee"].endswith(("ratio", "total"))], [1, 2])
        self.assertIn("bad.py", report["note"])

    def test_workbench_offline_and_workspace_boundary(self):
        app = Workbench(self.root, self.db.path, "", Policy(), Limits(),
                        lambda db, sid, **kw: Agent(None, self.root, db, **kw))
        with self.assertRaises(ValueError):
            app.action("/api/run", {"text": "/impactful"})
        app.action("/api/run", {"text": "/impact src/shop/price.py"})
        app.worker.join(5)
        self.assertFalse(app.job["running"])
        self.assertNotIn("error", app.job)
        self.assertIn("shop.price.ratio", self.db.latest_data(app.job["id"], "analysis")["symbols"])
        self.assertEqual(self.agent.run("/impact ../outside.py").status, "error")
        self.agent.disabled_tools = {"read_file"}
        self.assertEqual(self.agent.run("/impact src/shop/price.py").status, "error")

    def test_chat_commands_share_session_and_show_help(self):
        self.script("继续回答")
        commands = iter(["/help", "/impact src/shop/price.py", "继续", "/exit"])
        output = io.StringIO()
        run_chat(self.agent, self.root, self.db, self.agent.policy,
                 input_fn=lambda _: next(commands), output=output)
        self.assertIn("/review", output.getvalue())
        self.assertIn("shop.price.ratio", output.getvalue())
        row, = self.db.sessions()
        self.assertEqual(len(self.db.turns(row["id"])), 2)
        self.assertEqual(len(self.schemas), 1)
