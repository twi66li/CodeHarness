import ast
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from codeharness.benchmark import acceptance, diagnostics, main, run_suite
from codeharness.benchmark_tasks import MULTI_TASKS, TASKS
from codeharness.demo import DemoModel
from codeharness.models import ModelError
from codeharness.runtime import Limits
from codeharness.store import Store


class TextOnlyModel:
    name = "test-double"

    def complete(self, messages, tools, max_tokens, *, timeout=None):
        return DemoModel.text("完成")


class PatchModel:
    name = "scripted-test-double"

    def complete(self, messages, tools, max_tokens, *, timeout=None):
        results = [m for m in messages if m["role"] == "tool"]
        if not results:
            return DemoModel.call("read_file", {"path": "pricing.py"})
        if len(results) == 1:
            read = json.loads(results[-1]["content"])["output"]
            return DemoModel.call("edit_file", {"path": "pricing.py", "old_text": "return total - rate",
                "new_text": "return total * (1 - rate)", "expected_sha256": read["sha256"]})
        return DemoModel.text("完成")


class BenchmarkTests(unittest.TestCase):
    def test_investigation_fixture_requires_both_independent_repairs(self):
        from codeharness.benchmark import materialize
        from codeharness.benchmark_large import investigation_tasks

        task, = investigation_tasks()
        copy, = investigation_tasks()
        def fingerprint(item):
            return sha256(json.dumps(item.files, sort_keys=True).encode()).hexdigest()

        self.assertEqual(fingerprint(task), fingerprint(copy))
        self.assertEqual(set(task.reference), {"orders/pipeline.py", "accounting/reconcile.py"})
        self.assertNotIn("委派", task.prompt)
        self.assertIn("status='rejected'", task.prompt)
        self.assertIn("missing_in_ledger", task.prompt)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            verifier = root / "acceptance.py"
            verifier.write_text("import sys\nsys.path.insert(0, sys.argv[1])\n" + task.acceptance, encoding="utf-8")
            for file, content in task.reference.items():
                workspace = root / Path(file).stem
                materialize(workspace, {**task.files, file: content})
                result = acceptance(workspace, verifier)
                self.assertFalse(result["passed"])
                self.assertIn("AssertionError", result["output"])
            output = root / "bench"
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["--mode", "fixtures", "--task", task.id, "--output", str(output)]), 0)

    def test_hidden_acceptance_rejects_broken_batch_rules_even_if_public_test_is_replaced(self):
        from codeharness.benchmark import materialize, prepare_case
        from codeharness.benchmark_large import large_tasks

        task = large_tasks()[0]
        with tempfile.TemporaryDirectory() as temp:
            workspace, verifier, _ = prepare_case(task, Path(temp))
            changes = dict(task.reference)
            target = next(name for name, text in changes.items() if "def batch_adjustments" in text)
            changes[target] += "\ndef batch_adjustments(record): return []\n"
            changes["tests/test_batch_profiles.py"] = ""
            materialize(workspace, changes)
            check = acceptance(workspace, verifier)
            self.assertFalse(check["passed"])
            self.assertIn("test_batch_adjustments", check["output"])

    def test_large_tasks_have_deterministic_size_and_long_changed_modules(self):
        from codeharness.benchmark import materialize
        from codeharness.benchmark_large import HISTORICAL_CASES, large_tasks

        def fingerprint(task):
            return sha256(json.dumps(task.files, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

        workloads = large_tasks()
        self.assertEqual(len(workloads), 4)
        self.assertEqual([fingerprint(task) for task in workloads], [fingerprint(task) for task in large_tasks()])
        for task in workloads:
            with self.subTest(task=task.id):
                size = sum(len(text.encode("utf-8")) for text in task.files.values())
                self.assertTrue(80 <= len(task.files) <= 150)
                self.assertTrue(300_000 <= size <= 600_000)
                changed = [name for name in task.reference if task.files.get(name) != task.reference[name]]
                self.assertTrue(2 <= len(changed) <= 4)
                long_modules = [task.files[name].splitlines() for name in changed
                                if 800 <= len(task.files[name].splitlines()) <= 1500]
                self.assertGreaterEqual(len(long_modules), 2)
                for lines in long_modules:
                    self.assertLess(sum(line.lstrip().startswith("#") for line in lines) / len(lines), 0.2)

                historical_path, call = HISTORICAL_CASES[task.id.removeprefix("large-")][:2]
                function = call.removeprefix("profile.").split("(", 1)[0]
                stem = Path(historical_path).stem
                self.assertTrue(any(
                    any(isinstance(node, ast.FunctionDef) and node.name == function for node in ast.parse(source).body)
                    for name, source in task.files.items() if name.startswith(f"historical/{stem}_")
                ))
                with tempfile.TemporaryDirectory() as temp:
                    materialize(Path(temp), task.files)
                    run = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                                          "-p", "test_batch_profiles.py"], cwd=temp, capture_output=True, timeout=10)
                    self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", errors="replace"))

    def test_repeat_statistics_uses_only_complete_pairs(self):
        from codeharness.benchmark import repeat_statistics

        cases = [
            {"task": task, "variant": variant, "repeat": repeat, "success": success,
             "usage": {"requests": repeat, "input_tokens": 5, "output_tokens": 3}, "seconds": float(repeat)}
            for task, variant, repeat, success in (
                ("complete", "delegate", 1, True), ("complete", "delegate", 2, True),
                ("complete", "no-delegate", 1, False), ("complete", "no-delegate", 2, True),
                ("partial", "delegate", 1, True), ("partial", "no-delegate", 1, False),
            )
        ]
        cases.append({"task": "partial", "variant": "no-delegate", "repeat": 2, "skipped": "total_budget"})
        stats = repeat_statistics(cases, 2)
        self.assertEqual(stats["paired"]["tasks"], 1)
        self.assertEqual(stats["paired"]["success_rate_delta"], 0.5)
        self.assertEqual(stats["paired"]["bootstrap_95ci"], [0.5, 0.5])
        self.assertEqual(stats["variants"]["delegate"]["requests"], {"median": 1, "p90": 2})
        self.assertEqual(repeat_statistics([cases[-1]], 2)["paired"]["tasks"], 0)
        self.assertIsNone(repeat_statistics([cases[0]], 1)["variants"]["delegate"]["pass_at_1"]["stdev"])

    def test_compare_pairs_only_same_model_task_and_round(self):
        def row(task, model, repeat, success, requests, tokens):
            return {"task": task, "model": model, "repeat": repeat, "success": success, "variant": "no-delegate",
                    "usage": {"requests": requests, "input_tokens": tokens, "output_tokens": 2}}

        baseline = {"cases": [row("paired", "first", 1, False, 6, 100),
                              row("missing", "first", 1, True, 2, 20),
                              row("model", "first", 1, True, 2, 20),
                              row("round", "first", 1, True, 2, 20),
                              {**row("paired", "first", 1, True, 3, 30), "variant": "delegate"}]}
        treatment = {"cases": [row("paired", "first", 1, True, 4, 70),
                               row("model", "second", 1, False, 5, 50),
                               row("round", "first", 2, False, 5, 50),
                               {**row("missing", "first", 1, False, 5, 50), "skipped": "total_budget"}]}
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()) as output:
            before, after = Path(temp) / "before.json", Path(temp) / "after.json"
            before.write_text(json.dumps(baseline), encoding="utf-8")
            after.write_text(json.dumps(treatment), encoding="utf-8")
            self.assertEqual(main(["compare", "--baseline", str(before), "--treatment", str(after),
                                   "--baseline-variant", "no-delegate"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result, {"baseline_unpaired": 3, "treatment_unpaired": 2, "by_model": {
            "first": {"tasks": 1, "pairs": 1, "success_rate_delta": 1, "bootstrap_95ci": [1, 1],
                      "request_delta_median": -2, "token_delta_median": -30}}})

    def test_model_repeats_use_independent_directories_and_record_round_numbers(self):
        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=TextOnlyModel(),
                               limits=Limits(max_requests=1, max_tokens=10000), total_requests=2,
                               total_tokens=20000, repeats=2)
        self.assertEqual(report["repeats"], 2)
        self.assertEqual([row["repeat"] for row in report["cases"]], [1, 2])
        self.assertEqual(len({row["workspace"] for row in report["cases"]}), 2)

    def test_benchmark_disables_patch_tool_for_the_actual_case(self):
        offered = set()

        class InspectTools(TextOnlyModel):
            def complete(self, messages, tools, max_tokens, *, timeout=None):
                offered.update(tool["function"]["name"] for tool in tools)
                return super().complete(messages, tools, max_tokens, timeout=timeout)

        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=InspectTools(),
                               total_requests=12, total_tokens=24000, disabled_tools=("apply_patch",))
        self.assertNotIn("apply_patch", offered)
        self.assertIn("edit_file", offered)
        self.assertEqual(report["disabled_tools"], ["apply_patch"])

    def test_estimate_error_uses_only_measured_pairs_with_estimates(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "state.sqlite3")
            try:
                sid = store.create(root, "fixture")
                for request, usage in (({}, {"input_tokens": 1}),
                                       ({"estimated_input": 90}, {"input_tokens": 100}),
                                       ({"estimated_input": 120}, {"input_tokens": 100}),
                                       ({"estimated_input": 500}, {"input_tokens": 1, "estimated": True})):
                    store.append(sid, "model_request", request)
                    store.append(sid, "usage", usage)
                self.assertAlmostEqual(diagnostics(store)["estimate_error"], 0.15)
            finally:
                store.close()

    def test_report_counts_cached_input_tokens(self):
        class CachedModel(TextOnlyModel):
            def complete(self, *args, **kwargs):
                reply = super().complete(*args, **kwargs)
                reply.input_tokens = 20
                reply.cached_tokens = 8
                return reply

        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=CachedModel(),
                               total_requests=12, total_tokens=24000)
        self.assertEqual(report["cases"][0]["cache_hit_ratio"], 0.4)
        self.assertEqual(report["summary"]["delegate"]["cached_tokens"], 8)
        self.assertEqual(report["summary"]["delegate"]["cache_hit_ratio"], 0.4)

    def test_model_cli_reads_dashscope_file_with_multiline_model_list(self):
        with tempfile.TemporaryDirectory() as temp, patch("os.environ", {}), \
                patch("codeharness.benchmark.ChatModel") as model, \
                patch("codeharness.benchmark.run_suite") as run, redirect_stdout(StringIO()):
            env_file = Path(temp) / ".env"
            env_file.write_text(
                "MODEL='[\n    \"glm-5.3\",\n    \"qwen3.8-flash\"\n]'\n"
                "DASHSCOPE_BASE_URL=https://fixture.invalid/v1\n"
                "DASHSCOPE_API_KEY='fake-dashscope-key'\n",
                encoding="utf-8",
            )
            run.return_value = {"mode": "model_evaluation", "summary": {}, "cases": [{"success": True}]}
            self.assertEqual(main([
                "--mode", "model", "--task", "discount", "--model", "glm-5.3",
                "--env-file", str(env_file), "--allow-exec", "--output-tokens", "4096", "--reasoning-effort", "low",
                "--context-chars", "8000",
                "--total-requests", "12", "--total-tokens", "24000",
            ]), 0)
            model.assert_called_once_with("glm-5.3", "https://fixture.invalid/v1", "fake-dashscope-key",
                                          reasoning_effort="low")
            self.assertEqual(run.call_args.kwargs["limits"].output_tokens, 4096)
            self.assertEqual(run.call_args.kwargs["limits"].context_chars, 8000)
            self.assertNotIn("DASHSCOPE_API_KEY", os.environ)

    def test_cli_can_select_single_task_without_running_model(self):
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(StringIO()) as printed:
            output = Path(temp) / "bench"
            self.assertEqual(main(["--mode", "fixtures", "--task", "discount", "--output", str(output)]), 0)
            report = json.loads((output / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["task_count"], 1)
            self.assertEqual(report["cases"][0]["task"], "discount")
            self.assertEqual(report["summary"]["reference"]["requests"], 0)
            self.assertEqual(json.loads(printed.getvalue())["mode"], "reference_fixture_validation")

    def test_acceptance_does_not_inherit_dashscope_credentials(self):
        with patch("os.environ", {**os.environ, "DASHSCOPE_API_KEY": "FAKE_FIXTURE_KEY"}), \
                patch("codeharness.benchmark.subprocess.run") as launch:
            launch.return_value = subprocess.CompletedProcess([], 0, "", "")
            self.assertTrue(acceptance(Path.cwd(), Path("acceptance.py"))["passed"])
            self.assertNotIn("DASHSCOPE_API_KEY", launch.call_args.kwargs["env"])

    def test_diagnostics_summarize_model_retry_and_tool_error(self):
        class ErrorModel(TextOnlyModel):
            calls = 0

            def complete(self, messages, tools, max_tokens, *, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise ModelError("HTTP 429", retryable=True, retry_after=0)
                if self.calls == 2:
                    return DemoModel.call("read_file", {"path": "missing.py"})
                return DemoModel.text("结束")

        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=ErrorModel(),
                               limits=Limits(max_requests=3, max_tokens=30000),
                               total_requests=3, total_tokens=30000)
        evidence = report["cases"][0]["diagnostics"]
        self.assertEqual(evidence["model_errors"], 1)
        self.assertEqual(evidence["model_retries"], 1)
        self.assertEqual(evidence["tool_error_counts"], {"read_file": 1})
        self.assertEqual(report["summary"]["delegate"]["tool_errors"], 1)

    def test_all_reference_fixtures_have_failing_baseline_and_passing_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "bench"
            report = run_suite(TASKS, output)
            self.assertEqual(report["mode"], "reference_fixture_validation")
            self.assertEqual(len(TASKS), 12)
            self.assertEqual(report["summary"]["reference"]["passed"], 12)
            self.assertEqual(report["summary"]["reference"]["requests"], 0)
            for row in report["cases"]:
                self.assertFalse(row["baseline"]["passed"])
                self.assertTrue(row["acceptance"]["passed"])
                workspace = output / row["workspace"]
                self.assertFalse((workspace / "acceptance.py").exists())
                public = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                                        cwd=workspace, capture_output=True, timeout=15)
                self.assertEqual(public.returncode, 0, (row["task"], public.stdout, public.stderr))
            self.assertEqual(json.loads((output / "report.json").read_text(encoding="utf-8")), report)

    def test_multi_module_fixtures_have_failing_baseline_and_passing_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "multi"
            report = run_suite(MULTI_TASKS, output)
            self.assertEqual(len(MULTI_TASKS), 3)
            self.assertEqual(report["summary"]["reference"]["passed"], 3)
            for task, row in zip(MULTI_TASKS, report["cases"]):
                self.assertGreaterEqual(len(task.files), 10)
                self.assertFalse(row["baseline"]["passed"])
                self.assertTrue(row["acceptance"]["passed"])
                workspace = output / row["workspace"]
                public = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                                        cwd=workspace, capture_output=True, timeout=15)
                self.assertEqual(public.returncode, 0, (row["task"], public.stdout, public.stderr))

    def test_directed_investigation_shares_budget_and_reports_three_variants(self):
        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=TextOnlyModel(),
                               limits=Limits(max_requests=2, max_tokens=20000),
                               variants=("no-delegate", "delegate", "directed"), total_requests=6, total_tokens=60000)
        self.assertEqual([c["diagnostics"]["delegate_calls"] for c in report["cases"]], [0, 0, 1])
        self.assertEqual([c["usage"]["requests"] for c in report["cases"]], [1, 1, 2])
        stats = report["statistics_by_model"]["test-double"]
        self.assertEqual(stats["directed_vs_no_delegate"]["pairs"], 1)

    def test_diagnostics_count_delegate_calls(self):
        class DelegateOnceModel:
            name = "delegate-test-double"

            def complete(self, messages, tools, max_tokens, *, timeout=None):
                names = {t["function"]["name"] for t in tools}
                if "delegate" not in names:
                    return DemoModel.text("子任务调查结束")
                has_tool = any(m["role"] == "tool" for m in messages)
                if not has_tool:
                    return DemoModel.call("delegate", {"task": "只读检查"})
                return DemoModel.text("主任务结束")

        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=DelegateOnceModel(),
                               limits=Limits(max_requests=4, max_tokens=30000),
                               total_requests=4, total_tokens=30000)
        self.assertEqual(report["cases"][0]["diagnostics"]["delegate_calls"], 1)
        self.assertEqual(report["summary"]["delegate"]["delegate_calls"], 1)

    def test_independent_success_is_not_agent_verification(self):
        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:1], Path(temp) / "bench", model=PatchModel(),
                               limits=Limits(max_requests=3, max_tokens=30000),
                               total_requests=3, total_tokens=30000)
        row = report["cases"][0]
        self.assertTrue(row["success"])
        self.assertEqual(row["agent_status"], "unverified")
        self.assertEqual(row["usage"]["requests"], 3)

    def test_paired_comparison_and_aggregate_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:2], Path(temp) / "bench", model=TextOnlyModel(),
                               limits=Limits(max_requests=1, max_tokens=10000),
                               variants=("delegate", "no-delegate"), total_requests=2, total_tokens=20000)
        self.assertEqual(len(report["cases"]), 4)
        self.assertEqual([row["agent_status"] for row in report["cases"][:2]], ["completed", "completed"])
        self.assertFalse(any(row["success"] for row in report["cases"][:2]))
        self.assertEqual([row["skipped"] for row in report["cases"][2:]], ["total_budget", "total_budget"])
        self.assertEqual(report["summary"]["delegate"]["requests"], 1)
        self.assertEqual(report["summary"]["no-delegate"]["requests"], 1)

    def test_model_evaluation_requires_aggregate_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "bench"
            with self.assertRaisesRegex(ValueError, "总请求"):
                run_suite(TASKS[:1], output, model=TextOnlyModel())
            self.assertFalse(output.exists())

    def test_denied_model_access_stops_entire_suite(self):
        class DeniedModel(TextOnlyModel):
            calls = 0

            def complete(self, messages, tools, max_tokens, *, timeout=None):
                self.calls += 1
                raise ModelError("HTTP 401", access_denied=True)

        model = DeniedModel()
        with tempfile.TemporaryDirectory() as temp:
            report = run_suite(TASKS[:2], Path(temp) / "bench", model=model,
                               limits=Limits(max_requests=1, max_tokens=10000),
                               variants=("delegate", "no-delegate"), total_requests=4, total_tokens=40000)
        self.assertEqual(model.calls, 1)
        self.assertTrue(report["cases"][0]["model_access_denied"])
        self.assertEqual([row["skipped"] for row in report["cases"][1:]], ["model_access_denied"] * 3)


if __name__ == "__main__":
    unittest.main()
