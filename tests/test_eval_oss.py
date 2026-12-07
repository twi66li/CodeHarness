import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from codeharness.demo import DemoModel
from codeharness.eval_oss import (compute_review_metrics, evaluate_fix_task, evaluate_review_task,
                                 extract_json_payload, load_manifest, parse_pytest_nodes)
from codeharness.models import Reply
from codeharness.runtime import Limits, Result


def fixture_repo(directory: Path, replacement: str):
    repo = directory / "source"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Eval Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=repo, text=True).strip()

    git("init", "-q")
    source = repo / "src" / "example.py"
    test = repo / "tests" / "test_example.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test.write_text("EXPECTED = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(replacement, encoding="utf-8")
    test.write_text("EXPECTED = 2\n", encoding="utf-8")
    git("commit", "-qam", "reference")
    return repo, git("rev-parse", "HEAD")


class EvalOssTests(unittest.TestCase):
    def test_manifest_has_12_fix_and_8_review_unique_tasks(self):
        manifest = load_manifest()
        fix_ids = [t["id"] for t in manifest["fix_tasks"]]
        review_ids = [t["id"] for t in manifest["review_tasks"]]
        self.assertEqual(len(fix_ids), 12)
        self.assertEqual(len(review_ids), 8)
        self.assertEqual(len(set(fix_ids)), 12)
        self.assertEqual(len(set(review_ids)), 8)

    def test_parse_pytest_nodes_splits_passed_and_failed(self):
        sample = (
            "testing/test_a.py::test_ok PASSED [ 50%]\n"
            "testing/test_a.py::test_bug[case-1] FAILED [100%]\n"
            "1 failed, 1 passed in 0.12s\n"
        )
        passed, failed = parse_pytest_nodes(sample)
        self.assertEqual(passed, ["testing/test_a.py::test_ok"])
        self.assertEqual(failed, ["testing/test_a.py::test_bug[case-1]"])

    def test_extract_json_payload_handles_fenced_and_prose_wrapped_json(self):
        self.assertEqual(extract_json_payload('分析如下：\n```json\n[{"file": "a.py"}]\n```'), [{"file": "a.py"}])
        self.assertEqual(extract_json_payload('Result: {"verdicts": [{"is_true_positive": true}]}'),
                         {"verdicts": [{"is_true_positive": True}]})

    def test_compute_review_metrics_precision_recall_f1(self):
        cases = [
            {"findings": [{"a": 1}, {"a": 2}, {"a": 3}], "ground_truth": [{"g": 1}], "true_positives": 2, "gt_hits": 1},
            {"findings": [{"a": 4}], "ground_truth": [{"g": 2}], "true_positives": 1, "gt_hits": 0},
            {"ground_truth": [{"g": 3}], "review_status": "invalid_output", "judge_status": "skipped"},
            {"findings": [{"a": 5}], "ground_truth": [{"g": 4}],
             "review_status": "completed", "judge_status": "invalid_output"},
        ]
        m = compute_review_metrics(cases)
        self.assertEqual((m["scored_tasks"], m["review_failures"], m["judge_failures"]), (2, 1, 1))
        self.assertEqual(m["total_findings"], 4)
        self.assertEqual(m["true_positives"], 3)
        self.assertEqual(m["false_positives"], 1)
        self.assertAlmostEqual(m["precision"], 0.75)
        self.assertAlmostEqual(m["recall"], 0.5)
        self.assertAlmostEqual(m["end_to_end_recall"], 0.25)

    def test_fix_acceptance_uses_only_source_changes_in_a_clean_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo, commit = fixture_repo(root, "VALUE = 2\n")
            task = {"id": "fixture", "repo": "fixture", "fix_commit": commit, "title": "test", "problem_statement": "test"}
            agent_workspaces = []

            def make_agent(_model, workspace, *_args, **_kwargs):
                agent_workspaces.append(workspace)
                (workspace / "src" / "example.py").write_text("from helper import VALUE\n", encoding="utf-8")
                (workspace / "src" / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
                (workspace / "tests" / "test_example.py").write_text("EXPECTED = 1\n# agent note\n", encoding="utf-8")
                (workspace / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
                agent = Mock()
                agent.run.return_value = Result("session", "completed", "", "not_run", [], {})
                return agent

            def pytest(workspace, _test_files, **_kwargs):
                self.assertNotIn(workspace, agent_workspaces)
                self.assertFalse((workspace / "pytest.ini").exists())
                self.assertEqual((workspace / "tests" / "test_example.py").read_text(encoding="utf-8"), "EXPECTED = 2\n")
                if not agent_workspaces:
                    return 1, ["existing"], ["fixed"], ""
                self.assertEqual((workspace / "src" / "helper.py").read_text(encoding="utf-8"), "VALUE = 2\n")
                return 0, ["existing", "fixed"], [], ""

            with patch("codeharness.eval_oss.Agent", side_effect=make_agent), \
                    patch("codeharness.eval_oss.run_pytest", side_effect=pytest):
                result = evaluate_fix_task(task, repo, Mock(), root / "case", limits=Limits(),
                                           python_exe=sys.executable, tool_profile="default", enable_bash=False)
            self.assertTrue(result["resolved"])
            self.assertEqual(result["evaluated_source_files"], ["src/example.py", "src/helper.py"])

    def test_review_keeps_diff_tail_through_finalization_and_rejects_missing_verdicts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            addition = "# sample context for a long diff\n" * 600 + "TAIL_MARKER = 2\n"
            repo, commit = fixture_repo(root, addition)
            task = {"id": "fixture", "repo": "fixture", "pr_commit": commit, "title": "test", "ground_truth": [{}]}
            reviewer = Mock(name="reviewer", spec=["name", "complete"])
            reviewer.name = "reviewer"
            finding = {"file": "src/example.py", "line": 601, "severity": "low", "issue": "example"}
            reviewer.complete.side_effect = [
                DemoModel.call("read_file", {"path": "src/example.py"}),
                Reply({"role": "assistant", "content": json.dumps([finding])}, 100, 20),
            ]
            judge = Mock(name="judge", spec=["complete"])
            judge.complete.return_value = Reply({"role": "assistant", "content": '{"verdicts": []}'}, 100, 20)

            result = evaluate_review_task(task, repo, reviewer, judge, root / "case", limits=Limits(max_requests=3))

            self.assertGreater(result["diff_chars"], 18000)
            self.assertEqual(reviewer.complete.call_count, 2)
            judge.complete.assert_called_once()
            for call in [*reviewer.complete.call_args_list, *judge.complete.call_args_list]:
                self.assertIn("+TAIL_MARKER = 2", call.args[0][-1]["content"])
            self.assertEqual((result["review_status"], result["finalize_status"], result["judge_status"]),
                             ("completed", "completed", "invalid_output"))


if __name__ == "__main__":
    unittest.main()
