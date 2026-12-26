from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

from codeharness.demo import DemoModel
from codeharness.eval_oss import (candidate_diff, compute_review_metrics, evaluate_fix_task, evaluate_review_task,
                                 extract_json_payload, load_manifest, main, parse_findings, parse_pytest_nodes)
from codeharness.models import ModelError, Reply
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
    def test_default_manifest_is_in_package_data(self):
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        config = tomllib.loads(project.read_text(encoding="utf-8"))
        self.assertIn("eval_oss_tasks.json", config["tool"]["setuptools"]["package-data"]["codeharness"])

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

    def test_extract_json_payload_requires_full_json_or_one_fenced_block(self):
        self.assertEqual(extract_json_payload('分析如下：\n```json\n[{"file": "a.py"}]\n```'), [{"file": "a.py"}])
        self.assertEqual(extract_json_payload('{"verdicts": []}'), {"verdicts": []})
        self.assertEqual(parse_findings(" [] "), [])
        self.assertEqual(parse_findings("```\n[]\n```"), [])
        for text in ("The old method returns [] but the PR changes its return type.",
                     "Result: {\"verdicts\": []}", "```python\n[]\n```",
                     "```json\n[]\n```\n```json\n[]\n```", "```json\n[]"):
            with self.subTest(text=text):
                self.assertIsNone(extract_json_payload(text))

    def test_resume_checks_experiment_before_loading_repos(self):
        with tempfile.TemporaryDirectory() as temp, patch("codeharness.eval_oss.load_env", return_value={}), \
                patch("codeharness.eval_oss.ensure_repo") as repo, redirect_stdout(StringIO()):
            out = Path(temp)
            manifest = out / "tasks.json"
            tasks = {"repos": {"example": "unused"}, "fix_tasks": [], "review_tasks": []}
            manifest.write_text(json.dumps(tasks), encoding="utf-8")
            args = ["run-fix", "--output", temp, "--manifest", str(manifest), "--model", "model-a",
                    "--base-url", "https://example.invalid/v1"]
            self.assertEqual(main(args), 0)
            self.assertEqual(main(["run-review", *args[1:], "--task", "another"]), 0)
            report = out / "report.json"
            saved = report.read_bytes()
            repo.reset_mock()
            for change in (["--model", "model-b"], ["--judge-model", "judge"], ["--enable-bash"],
                           ["--tool-profile", "pi"], ["--reasoning-effort", "low"], ["--review-tokens", "5000"],
                           ["--base-url", "https://another.invalid/v1"], ["--provider", "anthropic"], []):
                if not change:
                    tasks["repos"]["example"] = "changed"
                    manifest.write_text(json.dumps(tasks), encoding="utf-8")
                with self.subTest(change=change), redirect_stderr(StringIO()) as err:
                    with self.assertRaises(SystemExit) as exc:
                        main(args + change)
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn("--output", err.getvalue())
                    self.assertEqual(report.read_bytes(), saved)
            repo.assert_not_called()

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

    def test_review_checks_candidates_before_grading_and_hides_ground_truth(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo, commit = fixture_repo(root, "VALUE = 2\n")
            task = {"id": "fixture", "repo": "fixture", "pr_commit": commit, "title": "test",
                    "ground_truth": [{"issue": "hidden_verdict"}]}
            reviewer = Mock(spec=["name", "complete"])
            reviewer.name = "reviewer"
            reviewer.complete.side_effect = [DemoModel.text("x" * 2100 + "candidate_marker"), DemoModel.text("[]")]
            judge = Mock(spec=["complete"])
            row = evaluate_review_task(task, repo, reviewer, judge, root / "case", limits=Limits(max_requests=3))
            verify = reviewer.complete.call_args_list[-1]
            self.assertEqual(verify.args[1], [])
            self.assertIn("candidate_marker", verify.args[0][-1]["content"])
            self.assertNotIn("hidden_verdict", str(reviewer.complete.call_args_list))
            self.assertEqual((row["review_status"], row["judge_status"]), ("completed", "not_needed"))
            judge.complete.assert_not_called()
            self.assertIsNone(compute_review_metrics([row])["precision"])

    def test_review_verifies_each_candidate_and_grades_only_kept_items(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo, commit = fixture_repo(root, "VALUE = 2\n")
            task = {"id": "fixture", "repo": "fixture", "pr_commit": commit, "title": "test",
                    "ground_truth": [{"issue": "hidden_verdict"}]}
            first = {"file": "src/example.py", "line": 1, "severity": "low", "issue": "x" * 2000 + "first"}
            second = dict(first, issue="second_tail")
            reviewer = Mock(spec=["name", "complete"])
            reviewer.name = "reviewer"
            reviewer.complete.side_effect = [DemoModel.text(json.dumps([first, second])),
                                             DemoModel.text("DROP"), DemoModel.text("KEEP")]
            judge = Mock(spec=["complete"])
            judge.complete.return_value = DemoModel.text(json.dumps({"verdicts": [
                {"finding_index": 0, "is_true_positive": True, "matched_gt_index": 0}]}))
            row = evaluate_review_task(task, repo, reviewer, judge, root / "case", limits=Limits(max_requests=5))
            self.assertEqual(row["decisions"], ["DROP", "KEEP"])
            self.assertEqual(row["findings"], [second])
            self.assertEqual(row["gt_hits"], 1)
            self.assertNotIn("hidden_verdict", str(reviewer.complete.call_args_list))
            final = reviewer.complete.call_args.args[0][-1]["content"]
            self.assertIn("second_tail", final)
            self.assertNotIn("first", final)
            self.assertNotIn("tests/test_example.py", final)
            self.assertNotIn("first", judge.complete.call_args.args[0][-1]["content"])

    def test_candidate_diff_preserves_target_hunk(self):
        diff = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+other\n@@ -9 +9,2 @@\n x\n+target\n"
        section = candidate_diff(diff, {"file": "f", "line": 10})
        self.assertIn("+target", section)
        self.assertNotIn("+other", section)

    def test_truncated_second_check_keeps_only_verified_issue_as_partial(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo, commit = fixture_repo(root, "VALUE = 2\n")
            task = {"id": "fixture", "repo": "fixture", "pr_commit": commit, "title": "test",
                    "ground_truth": [{"issue": "expected"}]}
            item = {"file": "src/example.py", "line": 1, "severity": "low", "issue": "confirmed"}
            reviewer = Mock(spec=["name", "complete"])
            reviewer.name = "reviewer"
            reviewer.complete.side_effect = [DemoModel.text(json.dumps([item, dict(item, issue="unchecked")])),
                                             DemoModel.text("KEEP"), ModelError("cut", truncated=True, usage=(50, 60))]
            judge = Mock(spec=["complete"])
            judge.complete.return_value = DemoModel.text(json.dumps({"verdicts": [
                {"finding_index": 0, "is_true_positive": True, "matched_gt_index": 0}]}))
            row = evaluate_review_task(task, repo, reviewer, judge, root / "case", limits=Limits(max_requests=5))
            self.assertEqual((row["review_status"], row["finalize_status"]), ("partial", "truncated"))
            self.assertEqual(row["findings"], [item])
            self.assertEqual(row["usage"]["requests"] + row["judge_usage"]["requests"], 4)
            self.assertEqual(compute_review_metrics([row])["partial_reviews"], 1)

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
