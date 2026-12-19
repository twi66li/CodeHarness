"""Static Python call sites and test selection. Never import the target project."""

import ast
from collections import defaultdict, deque
from pathlib import Path

from .review import changed_lines
from .tools import ToolError


def module_name(path):
    parts = list(Path(path).with_suffix("").parts)
    if parts[0] == "src":
        parts.pop(0)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def qualified(prefix, name):
    return f"{prefix}.{name}" if prefix else name


class Calls(ast.NodeVisitor):
    def __init__(self, path, graph):
        self.path, self.graph = path, graph
        self.module = module_name(path)
        self.package = self.module if path.endswith("__init__.py") else self.module.rpartition(".")[0]
        self.scope = self.module
        self.aliases = {}
        self.definitions = []

    def visit_Import(self, node):
        for alias in node.names:
            name = alias.name.split(".")[0]
            self.aliases[alias.asname or name] = alias.name if alias.asname else name

    def visit_ImportFrom(self, node):
        base = node.module or ""
        if node.level:
            parent = self.package.split(".")[:len(self.package.split(".")) - node.level + 1]
            base = ".".join([*parent, base]).strip(".")
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = qualified(base, alias.name)

    def visit_FunctionDef(self, node):
        outer, aliases = self.scope, self.aliases
        self.scope = qualified(outer, node.name)
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        self.definitions.append((self.scope, start, node.end_lineno))
        self.aliases = aliases.copy()
        if isinstance(node, ast.ClassDef):
            self.aliases.update(self=self.scope, cls=self.scope)
        else:
            for arg in node.args.args:
                if arg.arg not in ("self", "cls"):
                    self.aliases[arg.arg] = qualified(self.scope, arg.arg)
        self.generic_visit(node)
        self.scope, self.aliases = outer, aliases

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        target, attrs = node.func, []
        while isinstance(target, ast.Attribute):
            attrs.append(target.attr)
            target = target.value
        if isinstance(target, ast.Call) and attrs:
            target = target.func
        if isinstance(target, ast.Name):
            base = self.aliases.get(target.id, qualified(self.module, target.id))
            name = ".".join([base, *reversed(attrs)])
            self.graph[name].append((self.scope, self.path, node.lineno))
        self.generic_visit(node)


def impact(path, ctx):
    agent, registry = ctx["agent"], ctx["registry"]
    workspace = agent.workspace
    coarse = False
    if not {"list_files", "read_file"} <= registry.tools.keys():
        raise ToolError("影响分析需要启用 list_files 和 read_file。")
    if path:
        file = workspace.path(path)
        if not file.is_file() or file.suffix != ".py":
            raise ToolError("请指定工作区内的 Python 文件。")
        path = file.relative_to(workspace.root).as_posix()
        targets = {path: None}
    else:
        if not {"git_diff", "git_status"} <= registry.tools.keys():
            raise ToolError("默认分析需要 Git 工具，也可以用 /impact 相对路径.py 指定文件。")
        status = registry.invoke("git_status", {})
        diff = registry.invoke("git_diff", {})
        if status["truncated"]:
            raise ToolError("变更超过 200 个文件，请用 /impact 相对路径.py 指定文件。")
        coarse = diff["truncated"]
        changes = {} if coarse else changed_lines(diff["diff"])
        targets = {e["path"]: changes.get(e["path"]) for e in status["entries"] if e["path"].endswith(".py")}
    if not targets:
        return "completed", "没有 Python 文件变更。也可输入 /impact 相对路径.py 分析指定文件。", {
            "type": "impact", "files": []}

    graph, seeds, skipped, scanned = defaultdict(list), set(), [], 0
    matched, parsed = set(), set()
    for file in workspace.files():
        if file.suffix != ".py":
            continue
        if ctx["stopped"]():
            return ctx["state"].status, ctx["state"].answer, {"type": "impact", "files": []}
        relative = file.relative_to(workspace.root).as_posix()
        try:
            if file.stat().st_size > 2_000_000:
                skipped.append(relative)
                continue
            tree = ast.parse(file.read_bytes())
            calls = Calls(relative, graph)
            calls.visit(tree)
        except (OSError, SyntaxError, ValueError, RecursionError):
            skipped.append(relative)
            continue
        scanned += 1
        if relative not in targets:
            continue
        parsed.add(relative)
        lines = targets[relative]
        for name, start, end in calls.definitions:
            if not lines or any(start <= n <= end for n in lines):
                seeds.add(name)
                matched.add(relative)
    # Keep callers of removed functions and file-level changes in scope.
    for file, lines in targets.items():
        module = module_name(file)
        if not lines or file not in matched:
            seeds.update(name for name in graph if name.startswith(module + "."))
    if path and path not in parsed:
        raise ToolError(f"无法读取或解析 {path}，未完成分析。")

    queue = deque((name, 1) for name in sorted(seeds))
    seen, sites, tests = set(seeds), [], set()
    while queue:
        callee, depth = queue.popleft()
        for caller, file, line in graph.get(callee, ()):
            if Path(file).name.startswith("test_") or file.endswith("_test.py"):
                tests.add(file)
            sites.append({"file": file, "line": line, "caller": caller, "callee": callee, "depth": depth})
            if caller not in seen:
                seen.add(caller)
                queue.append((caller, depth + 1))
    note = f"静态扫描 {scanned} 个 Python 文件，动态调用可能遗漏。"
    if coarse:
        note += " 差异过大，已按整个变更文件分析，结果可能偏多。"
    if skipped:
        note += f" 跳过 {len(skipped)} 个过大或无法解析的文件，如 {skipped[0]}。"
    scope_note = note
    if len(sites) > 50 or len(tests) > 30 or len(seeds) > 30:
        note += " 仅展示前 30 个符号、50 处调用和 30 个测试文件。"
    report = {"type": "impact", "files": sorted(targets), "symbols": sorted(seeds)[:30],
              "calls": sites[:50], "tests": sorted(tests), "note": note + " 未执行测试。",
              "scope_note": scope_note}
    rows = ["分析文件 " + "、".join(report["files"]), "相关符号 " + ("、".join(report["symbols"]) or "未定位")]
    rows.extend(f"{s['file']}:{s['line']}  {s['caller']} → {s['callee']}" for s in report["calls"])
    rows += ["建议测试 " + ("、".join(report["tests"][:30]) or "未定位"), report["note"]]
    return "completed", "\n".join(rows), report


def register_impact(api):
    api.register_command("impact", "[文件.py] 本地追踪 Python 调用方和相关测试", impact)
