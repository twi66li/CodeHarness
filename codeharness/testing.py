"""Preview impacted tests and run only the selected targets, stopping at the first failure."""

from pathlib import Path

from .impact import impact
from .tools import ToolError


def test_command(args, ctx):
    agent = ctx["agent"]
    first, _, rest = args.partition(" ")
    execute = first == "run"
    if execute:
        args = rest.strip()
    first, _, rest = args.partition(" ")
    runner = "unittest"
    if first in ("unittest", "pytest"):
        runner, args = first, rest.strip()
    report = {"type": "test", "runner": runner, "targets": [], "results": [], "execute": execute}
    workspace = agent.workspace
    if args:
        paths = [line.strip() for line in args.splitlines() if line.strip()]
    else:
        status, answer, scope = impact("", ctx)
        if status != "completed":
            return status, answer, report
        paths = list(scope.get("tests", []))
        for name in scope["files"]:
            file = Path(name)
            if (file.name.startswith("test_") or name.endswith("_test.py")) and workspace.path(name).is_file():
                paths.append(name)
        report["note"] = scope.get("scope_note", "")
        if not paths:
            return "error" if execute else "completed", (
                "未找到相关测试，未执行。请指定测试文件或目录，例如 /test tests/test_cart.py。"
            ), report

    targets = report["targets"]
    for path in paths:
        file = workspace.path(path)
        if not (file.is_dir() or (file.is_file() and file.suffix == ".py")):
            raise ToolError(f"测试目标必须是目录或 Python 文件：{path}")
        name = file.relative_to(workspace.root).as_posix()
        if "\n" in name or "\r" in name:
            raise ToolError("测试路径不能包含换行。")
        if name not in targets:
            targets.append(name)
    if not execute:
        command = f"/test run {runner} " + "\n".join(targets)
        return "completed", f"已选择 {len(targets)} 个目标，尚未执行。{report.get('note', '')}\n{command}", report
    if "run_tests" not in ctx["registry"].tools:
        raise ToolError("当前工具配置未启用 run_tests。")
    initial = workspace.snapshot(use_cache=False, tracked=ctx["state"].tracked)
    rows = []
    for target in targets:
        if ctx["stopped"]():
            return ctx["state"].status, ctx["state"].answer, report
        outcome = agent.run_selected_test(ctx["state"], ctx["registry"], runner, target, initial)
        output = outcome.get("output", {})
        passed = bool(output.get("passed"))
        status = "stale" if output.get("stale") else "passed" if passed else "failed"
        report["results"].append({"path": target, "status": status})
        rows.append(f"{target}  " + {"passed": "通过", "failed": "失败", "stale": "工作区已变化"}[status])
        if ctx["stopped"]():
            return ctx["state"].status, ctx["state"].answer, report
        if not passed:
            detail = outcome.get("error") or output.get("warning") or output.get("output", "")[-1200:]
            rows.append(detail or "未获得通过结果。")
            rows.append(f"已停止，剩余 {len(targets) - len(report['results'])} 个目标未执行。")
            return "error", "\n".join(rows), report
    return "completed", "\n".join(rows), report


def register_test(api):
    api.register_command("test", "[run] [unittest|pytest] [路径] 预览相关测试，run 执行并在失败时停止", test_command)
