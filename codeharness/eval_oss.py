"""Real open-source GitHub Issue/PR benchmark (Fix with F2P/P2P + Review with LLM-as-a-Judge)."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from .cli import build_model, load_env
from .models import Model, ModelError
from .runtime import Agent, Limits
from .store import Store
from .tokens import estimate_json
from .tools import Policy, test_subprocess_env

TASKS_FILE = Path(__file__).with_name("eval_oss_tasks.json")
PYTEST_NODE_RE = re.compile(r"^(\S+::\S+.*?)\s+(PASSED|FAILED|ERROR)\b")
SOURCE_PATHSPEC = ":(glob)src/**/*.py"
SCORING_VERSION = 2

REVIEW_PROMPT = """请以资深代码审查专家的身份，审查下面这个真实开源 PR 的代码变更（git diff）。
你可以在工作区只读查看相关源码以核实上下文，但**禁止修改任何文件**。

审查节奏与要求：
1. 最多使用 2～4 轮只读工具（可同轮并行读取多个相关文件）核实 diff 上下文与调用方，**切勿遍历整个仓库或反复分页读取无关代码**，核实完立即收尾。
2. 仔细审查 diff 中的真实代码缺陷：逻辑错误、边界/空值/类型漏洞、异常处理或递归深度问题、格式化错误、API 向后兼容性破坏与回归风险。
3. 不要报告纯代码风格、命名偏好或文档措辞；对于有明确代码依据的真实缺陷或高风险边界问题，请全部准确列出（若确实完全无缺陷再返回 `[]`）。

最终请**严格只输出一个 JSON 代码块**，格式如下：
```json
[
  {
    "file": "相对文件路径",
    "line": "涉及行号或函数名",
    "severity": "high | medium | low",
    "issue": "具体缺陷描述、触发条件与影响"
  }
]
```
"""

JUDGE_PROMPT = """你是一个严格、客观的代码审查评测裁判（LLM-as-a-Judge）。
给定：
1. 一个真实开源 PR 的变更 diff；
2. 该 PR 事后被真实 Bug Fix 所证实的 Ground Truth 缺陷列表；
3. 待评测代码审查 Agent 输出的 findings 列表。

请你逐条评判 Agent 的每一条 finding：
- 如果该 finding 准确命中了某条 Ground Truth（核心根因与影响位置一致），设 `is_true_positive=true` 并填入 `matched_gt_index`（从 0 开始）。
- 如果该 finding 未命中 Ground Truth，但在给定 diff 中确实指出了一个明确、可复现的真实代码缺陷/边界错误/回归风险（而非代码风格、注释建议、过度假设或误报），也可以设 `is_true_positive=true`、`matched_gt_index=null`，并在 `reason` 中给出代码依据。
- 如果该 finding 是误报、臆测、风格吹毛求疵或与代码事实不符，必须设 `is_true_positive=false`、`matched_gt_index=null`。

请严格只输出一个 JSON 对象，格式如下：
```json
{
  "verdicts": [
    {
      "finding_index": 0,
      "is_true_positive": true,
      "matched_gt_index": 0,
      "reason": "简明客观的判定依据"
    }
  ]
}
```
"""


def load_manifest(path: Path = TASKS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def ensure_repo(cache_dir: Path, name: str, url: str) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    repo = cache_dir / name
    if not (repo / ".git").exists():
        subprocess.run(["git", "clone", "--quiet", url, str(repo)], check=True)
    return repo


@contextmanager
def temporary_worktree(repo: Path, commit: str):
    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp) / "repo"
        subprocess.run(["git", "worktree", "add", "--detach", "--quiet", str(workspace), commit],
                       cwd=repo, check=True)
        try:
            yield workspace
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(workspace)], cwd=repo, capture_output=True)


def split_commit_patches(repo: Path, fix_commit: str) -> tuple[str, list[str], list[str], bytes, bytes]:
    full_sha = subprocess.check_output(["git", "rev-parse", fix_commit], cwd=repo, text=True).strip()
    base_sha = subprocess.check_output(["git", "rev-parse", f"{full_sha}^"], cwd=repo, text=True).strip()
    files = subprocess.check_output(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", full_sha],
        cwd=repo, text=True, encoding="utf-8", errors="replace",
    ).splitlines()
    src_files = [f for f in files if f.startswith("src/") and f.endswith(".py")]
    test_files = [f for f in files if f.startswith(("tests/", "testing/")) and f.endswith(".py")]
    test_patch = subprocess.check_output(["git", "diff", base_sha, full_sha, "--", *test_files], cwd=repo)
    gold_patch = subprocess.check_output(["git", "diff", base_sha, full_sha, "--", *src_files], cwd=repo)
    return base_sha, src_files, test_files, test_patch, gold_patch


def parse_pytest_nodes(stdout: str) -> tuple[list[str], list[str]]:
    passed, failed = [], []
    for line in stdout.splitlines():
        match = PYTEST_NODE_RE.match(line)
        if not match:
            continue
        node, status = match.group(1), match.group(2)
        if status == "PASSED":
            passed.append(node)
        else:
            failed.append(node)
    return passed, failed


def run_pytest(workspace: Path, test_files: list[str], python_exe: str = sys.executable,
               timeout: int = 60) -> tuple[int, list[str], list[str], str]:
    env = test_subprocess_env()
    src_dir = workspace / "src"
    env["PYTHONPATH"] = str(src_dir) if src_dir.is_dir() else str(workspace)
    try:
        proc = subprocess.run(
            [python_exe, "-m", "pytest", *test_files, "-vv", "--tb=short", "-p", "no:cacheprovider"],
            cwd=workspace, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return -1, [], [], "pytest timed out"
    passed, failed = parse_pytest_nodes(proc.stdout)
    return proc.returncode, passed, failed, (proc.stdout + proc.stderr)[-4000:]


def extract_json_payload(text: str):
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    candidates = [*fenced, text]
    for raw in candidates:
        raw = raw.strip()
        if not raw:
            continue
        try:
            return json.loads(raw)
        except ValueError:
            pairs = sorted(
                ((raw.find(o), o, c) for o, c in (("{", "}"), ("[", "]")) if raw.find(o) != -1),
                key=lambda item: item[0],
            )
            for start, _, close_ch in pairs:
                end = raw.rfind(close_ch)
                if end > start:
                    try:
                        return json.loads(raw[start:end + 1])
                    except ValueError:
                        continue
    return None


def parse_findings(answer: str) -> list[dict] | None:
    findings = extract_json_payload(answer)
    if not isinstance(findings, list):
        return None
    for item in findings:
        if (not isinstance(item, dict) or not all(isinstance(item.get(key), str) and item[key].strip()
                                                  for key in ("file", "issue"))
                or item.get("severity") not in ("high", "medium", "low")
                or not isinstance(item.get("line"), (int, str))):
            return None
    return findings


def parse_verdicts(answer: str, findings_count: int, ground_truth_count: int) -> list[dict] | None:
    payload = extract_json_payload(answer)
    verdicts = payload.get("verdicts") if isinstance(payload, dict) else None
    if not isinstance(verdicts, list) or len(verdicts) != findings_count:
        return None
    seen = set()
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            return None
        index = verdict.get("finding_index")
        matched = verdict.get("matched_gt_index")
        positive = verdict.get("is_true_positive")
        if (type(index) is not int or not 0 <= index < findings_count or index in seen
                or type(positive) is not bool or "matched_gt_index" not in verdict
                or (matched is not None and (not positive or type(matched) is not int
                                             or not 0 <= matched < ground_truth_count))):
            return None
        seen.add(index)
    return verdicts


def compute_review_metrics(cases: list[dict]) -> dict:
    completed = [c for c in cases if c.get("review_status", "completed") == "completed"]
    scored = [c for c in completed if c.get("judge_status", "scored") in ("scored", "not_needed")]
    total_findings = sum(len(c.get("findings", [])) for c in scored)
    total_tp = sum(c.get("true_positives", 0) for c in scored)
    total_gt = sum(len(c.get("ground_truth", [])) for c in scored)
    total_gt_all = sum(len(c.get("ground_truth", [])) for c in cases)
    total_gt_hit = sum(c.get("gt_hits", 0) for c in scored)
    precision = total_tp / total_findings if total_findings else 0.0
    recall = total_gt_hit / total_gt if total_gt else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "tasks": len(cases),
        "scored_tasks": len(scored),
        "review_failures": len(cases) - len(completed),
        "judge_failures": len(completed) - len(scored),
        "total_findings": total_findings,
        "true_positives": total_tp,
        "false_positives": total_findings - total_tp,
        "total_ground_truth": total_gt,
        "total_ground_truth_all": total_gt_all,
        "ground_truth_hits": total_gt_hit,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "end_to_end_recall": round(total_gt_hit / total_gt_all, 4) if total_gt_all else 0.0,
        "f1": round(f1, 4),
    }


def validate_manifest(manifest: dict, cache_dir: Path, python_exe: str = sys.executable,
                      task_ids: set[str] | None = None) -> dict:
    repos = {name: ensure_repo(cache_dir, name, url) for name, url in manifest["repos"].items()}
    fix_results = []
    for task in manifest["fix_tasks"]:
        if task_ids and task["id"] not in task_ids:
            continue
        repo = repos[task["repo"]]
        base_sha, src_files, test_files, test_patch, gold_patch = split_commit_patches(repo, task["fix_commit"])
        with temporary_worktree(repo, base_sha) as wt:
            subprocess.run(["git", "apply", "--whitespace=nowarn"], input=test_patch, cwd=wt, check=True)
            _, p1, f1, _ = run_pytest(wt, test_files, python_exe=python_exe)
            subprocess.run(["git", "apply", "--whitespace=nowarn"], input=gold_patch, cwd=wt, check=True)
            rc2, p2, f2, tail = run_pytest(wt, test_files, python_exe=python_exe)
            valid = bool(f1) and not f2 and rc2 == 0 and set(f1).issubset(p2) and set(p1).issubset(p2)
            fix_results.append({
                "id": task["id"], "repo": task["repo"], "valid": valid,
                "fail_to_pass": len(f1), "pass_to_pass": len(p1),
                "after_passed": len(p2), "after_failed": len(f2),
                "error": "" if valid else tail[-500:],
            })

    review_results = []
    for task in manifest["review_tasks"]:
        if task_ids and task["id"] not in task_ids:
            continue
        repo = repos[task["repo"]]
        full = subprocess.check_output(["git", "rev-parse", task["pr_commit"]], cwd=repo, text=True).strip()
        diff = subprocess.check_output(
            ["git", "diff", f"{full}^", full, "--", "*.py"],
            cwd=repo, text=True, encoding="utf-8", errors="replace",
        )
        review_results.append({
            "id": task["id"], "repo": task["repo"], "valid": bool(diff.strip()),
            "diff_lines": len(diff.splitlines()), "gt_count": len(task["ground_truth"]),
        })

    return {
        "mode": "oss_manifest_validation",
        "fix_valid": sum(1 for r in fix_results if r["valid"]),
        "fix_total": len(fix_results),
        "total_fail_to_pass": sum(r["fail_to_pass"] for r in fix_results),
        "total_pass_to_pass": sum(r["pass_to_pass"] for r in fix_results),
        "review_valid": sum(1 for r in review_results if r["valid"]),
        "review_total": len(review_results),
        "fix_results": fix_results,
        "review_results": review_results,
    }


def evaluate_fix_task(task: dict, repo: Path, model: Model, case_dir: Path, *,
                      limits: Limits, python_exe: str, tool_profile: str,
                      enable_bash: bool) -> dict:
    base_sha, _, test_files, test_patch, _ = split_commit_patches(repo, task["fix_commit"])
    case_dir.mkdir(parents=True, exist_ok=True)
    # 1. Measure baseline F2P and P2P in a throwaway worktree so test_patch never leaks into Agent's workspace.
    with temporary_worktree(repo, base_sha) as probe:
        subprocess.run(["git", "apply", "--whitespace=nowarn"], input=test_patch, cwd=probe, check=True)
        baseline_rc, baseline_p2p, baseline_f2p, _ = run_pytest(probe, test_files, python_exe=python_exe)

    wt = (case_dir / "repo").resolve()
    subprocess.run(["git", "worktree", "add", "--detach", "--quiet", str(wt), base_sha], cwd=repo, check=True)
    store = Store(case_dir / "state.sqlite3")
    prev_pypath = os.environ.get("PYTHONPATH")
    try:
        os.environ["PYTHONPATH"] = str(wt / "src")
        prompt = (
            f"仓库：{task['repo']}\n"
            f"标题：{task['title']}\n\n"
            f"问题描述：\n{task['problem_statement']}\n\n"
            f"要求：\n"
            f"1. 仅修改必要的源码实现，定位根因并修复问题，避免破坏现有行为。\n"
            f"2. 可运行已有测试验证（测试路径参考：{', '.join(test_files)}，支持 pytest）。\n"
            f"3. 完成后简要总结修改内容与测试结果。"
        )
        policy = Policy(allow_write=True, allow_exec=True, pass_env=("PYTHONPATH",))
        started = time.monotonic()
        agent = Agent(model, wt, store, policy, limits,
                      enable_delegate=False, enable_bash=enable_bash, tool_profile=tool_profile)
        try:
            res = agent.run(prompt)
        finally:
            agent.close()
        seconds = round(time.monotonic() - started, 3)

        agent_diff = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--no-textconv", base_sha],
            cwd=wt, text=True, encoding="utf-8", errors="replace"
        )
        # Include new source files while keeping agent changes to tests and pytest config out of acceptance.
        subprocess.run(["git", "add", "-A", "--", SOURCE_PATHSPEC], cwd=wt, check=True)
        source_diff = ["git", "diff", "--no-ext-diff", "--no-textconv", "--cached", base_sha]
        source_patch = subprocess.check_output([*source_diff, "--binary", "--", SOURCE_PATHSPEC], cwd=wt)
        evaluated_files = subprocess.check_output([*source_diff, "--name-only", "-z", "--", SOURCE_PATHSPEC], cwd=wt)
        with temporary_worktree(repo, base_sha) as acceptance:
            if source_patch:
                subprocess.run(["git", "apply", "--whitespace=nowarn"], input=source_patch, cwd=acceptance, check=True)
            subprocess.run(["git", "apply", "--whitespace=nowarn"], input=test_patch, cwd=acceptance, check=True)
            rc, after_passed, after_failed, tail = run_pytest(acceptance, test_files, python_exe=python_exe)
        passed_set = set(after_passed)
        f2p_passed = [n for n in baseline_f2p if n in passed_set]
        p2p_passed = [n for n in baseline_p2p if n in passed_set]
        resolved = (baseline_rc == 1 and bool(baseline_f2p) and len(f2p_passed) == len(baseline_f2p)
                    and len(p2p_passed) == len(baseline_p2p) and not after_failed and rc == 0)
        return {
            "id": task["id"],
            "repo": task["repo"],
            "fix_commit": task["fix_commit"],
            "base_commit": base_sha,
            "resolved": resolved,
            "agent_status": res.status,
            "fail_to_pass_passed": len(f2p_passed),
            "fail_to_pass_total": len(baseline_f2p),
            "pass_to_pass_passed": len(p2p_passed),
            "pass_to_pass_total": len(baseline_p2p),
            "after_failed": after_failed[:20],
            "changed_files": res.changed_files,
            "evaluated_source_files": [os.fsdecode(path) for path in evaluated_files.split(b"\0") if path],
            "diff_lines": len(agent_diff.splitlines()),
            "usage": res.usage,
            "seconds": seconds,
            "session_id": res.session_id,
            "pytest_tail": "" if resolved else tail[-1000:],
        }
    finally:
        if prev_pypath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = prev_pypath
        store.close()
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, capture_output=True)


def evaluate_review_task(task: dict, repo: Path, reviewer_model: Model, judge_model: Model,
                         case_dir: Path, *, limits: Limits) -> dict:
    full_sha = subprocess.check_output(["git", "rev-parse", task["pr_commit"]], cwd=repo, text=True).strip()
    diff_text = subprocess.check_output(
        ["git", "diff", f"{full_sha}^", full_sha, "--", "*.py"],
        cwd=repo, text=True, encoding="utf-8", errors="replace",
    )
    case_dir.mkdir(parents=True, exist_ok=True)
    wt = (case_dir / "repo").resolve()
    subprocess.run(["git", "worktree", "add", "--detach", "--quiet", str(wt), full_sha], cwd=repo, check=True)
    store = Store(case_dir / "state.sqlite3")
    try:
        diff_block = f"PR Diff：\n```diff\n{diff_text}\n```"
        task_context = f"仓库：{task['repo']}\nPR 标题：{task['title']}\n\n{diff_block}"
        prompt = f"{REVIEW_PROMPT}\n{task_context}"
        ground_truth = task["ground_truth"]
        # Both the tool-free wrap-up and the judge need room to read the full diff.
        stage_reserve = estimate_json([task_context, JUDGE_PROMPT, ground_truth]) + limits.output_tokens
        exploration_limits = replace(limits, max_requests=max(1, limits.max_requests - 2),
                                     max_tokens=max(1, limits.max_tokens // 2, limits.max_tokens - 2 * stage_reserve))
        started = time.monotonic()
        deadline = started + limits.max_seconds
        agent = Agent(reviewer_model, wt, store, Policy(readonly=True), exploration_limits,
                      enable_delegate=False, enable_bash=False, tool_profile="default")
        try:
            res = agent.run(prompt, readonly=True, deadline=deadline)
        finally:
            agent.close()

        reviewer_usage = dict(res.usage)
        judge_usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}

        def complete_stage(model, messages, usage, *, reserve=0):
            input_estimate = estimate_json([messages, []])
            used_tokens = sum(item["input_tokens"] + item["output_tokens"] for item in (reviewer_usage, judge_usage))
            available = limits.max_tokens - used_tokens - input_estimate
            if available - reserve >= min(256, limits.output_tokens):
                available -= reserve
            output_tokens = min(limits.output_tokens, available)
            if reviewer_usage["requests"] + judge_usage["requests"] >= limits.max_requests or output_tokens <= 0:
                return None, "budget_exhausted"
            seconds_left = deadline - time.monotonic()
            if seconds_left <= 0:
                return None, "timeout"

            usage["requests"] += 1
            kwargs = {"on_delta": lambda _kind, _text: None} if getattr(model, "supports_stream", False) else {}
            try:
                reply = model.complete(messages, [], output_tokens, timeout=min(90, seconds_left), **kwargs)
            except ModelError as exc:
                if exc.usage is not None or exc.consume_output_budget:
                    input_used, output_used = exc.usage or (input_estimate, output_tokens)
                    usage["input_tokens"] += input_used
                    usage["output_tokens"] += output_used
                if time.monotonic() >= deadline:
                    return None, "timeout"
                return None, "truncated" if exc.truncated else "model_error"
            usage["input_tokens"] += reply.input_tokens
            usage["output_tokens"] += reply.output_tokens
            return reply.message.get("content", ""), "completed"

        findings = parse_findings(res.answer) if res.status == "completed" else None
        review_status = "invalid_output" if res.status == "completed" and findings is None else res.status
        finalize_status = "not_needed"
        if findings is None and res.status in ("completed", "budget_exhausted", "error"):
            evidence_parts = []
            for ev in store.events(res.session_id, expand=False):
                if ev["kind"] == "tool_finished":
                    data = ev["data"]
                    if data.get("result", {}).get("ok"):
                        snippet = json.dumps(data["result"], ensure_ascii=False)[:1200]
                        evidence_parts.append(f"[{data['name']}] {snippet}")
            evidence_text = "\n\n".join(evidence_parts[-4:])[:4000]
            wrap_messages = [
                {"role": "system", "content": (
                    "根据完整 PR Diff 和已有的源码证据审查，只报告有代码依据的缺陷。"
                    '请只输出 JSON 数组，字段为 file、line、severity（high、medium 或 low）、issue。'
                    "确认无发现时输出 []。"
                )},
                {"role": "user", "content": f"{task_context}\n\n已读源码证据：\n{evidence_text}"},
            ]
            answer, finalize_status = complete_stage(reviewer_model, wrap_messages, reviewer_usage, reserve=stage_reserve)
            if answer is not None:
                findings = parse_findings(answer)
                review_status = finalize_status = "completed" if findings is not None else "invalid_output"

        judge_status = "skipped" if findings is None else "not_needed"
        verdicts = None
        if findings:
            judge_user = (f"{task_context}\n\nGround Truth 真实缺陷：\n{json.dumps(ground_truth, ensure_ascii=False)}\n\n"
                          f"Agent 审查 Findings：\n{json.dumps(findings, ensure_ascii=False)}")
            judge_messages = [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": judge_user}]
            answer, judge_status = complete_stage(judge_model, judge_messages, judge_usage)
            if answer is not None:
                verdicts = parse_verdicts(answer, len(findings), len(ground_truth))
                judge_status = "scored" if verdicts is not None else "invalid_output"

        positives = [v for v in verdicts or [] if v["is_true_positive"]]
        gt_hits = {v["matched_gt_index"] for v in positives if v["matched_gt_index"] is not None}
        return {
            "id": task["id"],
            "repo": task["repo"],
            "pr_commit": task["pr_commit"],
            "agent_status": res.status,
            "review_status": review_status,
            "finalize_status": finalize_status,
            "judge_status": judge_status,
            "diff_chars": len(diff_text),
            "diff_lines": len(diff_text.splitlines()),
            "findings": findings or [],
            "ground_truth": ground_truth,
            "verdicts": verdicts or [],
            "true_positives": len(positives),
            "gt_hits": len(gt_hits),
            "usage": reviewer_usage,
            "judge_usage": judge_usage,
            "seconds": round(time.monotonic() - started, 3),
            "session_id": res.session_id,
        }
    finally:
        store.close()
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, capture_output=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="CodeHarness 真实开源 Issue/PR 评测套件")
    p.add_argument("mode", choices=["validate", "run-fix", "run-review", "run-all"])
    p.add_argument("--manifest", type=Path, default=TASKS_FILE)
    p.add_argument("--cache-dir", type=Path, default=Path(".codeharness/oss_repos"))
    p.add_argument("--output", type=Path)
    p.add_argument("--task", action="append", default=[], help="仅运行指定任务 ID，可重复")
    p.add_argument("--env-file", type=Path, default=Path(".env"))
    p.add_argument("--model")
    p.add_argument("--judge-model")
    p.add_argument("--provider", choices=["openai", "anthropic"], default="openai")
    p.add_argument("--base-url")
    p.add_argument("--reasoning-effort")
    p.add_argument("--tool-profile", choices=["default", "pi"], default="default")
    p.add_argument("--enable-bash", action="store_true")
    p.add_argument("--fix-requests", type=int, default=30)
    p.add_argument("--fix-tokens", type=int, default=200000)
    p.add_argument("--review-requests", type=int, default=16)
    p.add_argument("--review-tokens", type=int, default=80000)
    p.add_argument("--output-tokens", type=int, default=4096)
    p.add_argument("--total-tokens", type=int, default=28000000)
    args = p.parse_args(argv)

    manifest = load_manifest(args.manifest)
    task_filter = set(args.task) if args.task else None

    if args.mode == "validate":
        report = validate_manifest(manifest, args.cache_dir, python_exe=sys.executable, task_ids=task_filter)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        ok = report["fix_valid"] == report["fix_total"] and report["review_valid"] == report["review_total"]
        return 0 if ok else 2

    env = {**load_env(args.env_file), **os.environ}
    model_name = args.model or env.get("CODEHARNESS_MODEL") or env.get("OPENAI_MODEL")
    judge_name = args.judge_model or model_name
    model = build_model(model_name or "", provider=args.provider, env=env, base_url=args.base_url,
                        timeout=120, reasoning_effort=args.reasoning_effort)
    judge_model = build_model(judge_name or "", provider=args.provider, env=env, base_url=args.base_url,
                              timeout=120, reasoning_effort=args.reasoning_effort)
    repos = {name: ensure_repo(args.cache_dir, name, url) for name, url in manifest["repos"].items()}

    out_dir = args.output or Path(".codeharness/benchmarks") / f"oss-{uuid.uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"
    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report.get("scoring_version") != SCORING_VERSION:
            p.error("现有报告使用旧评测口径，请指定新的 --output 目录")
        report["mode"] = args.mode
        report.setdefault("fix_cases", [])
        report.setdefault("review_cases", [])
        spent_tokens = int(report.get("spent_tokens", 0))
    else:
        report = {"mode": args.mode, "scoring_version": SCORING_VERSION, "model": model.name, "judge_model": judge_model.name,
                  "tool_profile": args.tool_profile, "enable_bash": args.enable_bash,
                  "total_tokens_budget": args.total_tokens, "fix_cases": [], "review_cases": []}
        spent_tokens = 0
    done_fix = {c["id"] for c in report["fix_cases"]}
    done_review = {c["id"] for c in report["review_cases"]}

    if args.mode in {"run-fix", "run-all"}:
        fix_limits = Limits(max_requests=args.fix_requests, max_tokens=args.fix_tokens,
                            output_tokens=args.output_tokens, context_chars=48000, max_seconds=300)
        for task in manifest["fix_tasks"]:
            if (task_filter and task["id"] not in task_filter) or task["id"] in done_fix:
                continue
            if spent_tokens + args.fix_tokens > args.total_tokens:
                print(f"[SKIP fix] {task['id']} 超出总预算", flush=True)
                break
            print(f"[RUN fix] {task['id']} ({task['repo']}) ...", flush=True)
            row = evaluate_fix_task(task, repos[task["repo"]], model, out_dir / "fix" / task["id"],
                                    limits=fix_limits, python_exe=sys.executable,
                                    tool_profile=args.tool_profile, enable_bash=args.enable_bash)
            spent_tokens += row["usage"]["input_tokens"] + row["usage"]["output_tokens"]
            report["fix_cases"].append(row)
            report["spent_tokens"] = spent_tokens
            print(f"  -> resolved={row['resolved']} F2P={row['fail_to_pass_passed']}/{row['fail_to_pass_total']} "
                  f"P2P={row['pass_to_pass_passed']}/{row['pass_to_pass_total']} "
                  f"status={row['agent_status']} req={row['usage']['requests']} "
                  f"tok={row['usage']['input_tokens']+row['usage']['output_tokens']} ({row['seconds']}s)", flush=True)
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.mode in {"run-review", "run-all"}:
        review_limits = Limits(max_requests=args.review_requests, max_tokens=args.review_tokens,
                               output_tokens=args.output_tokens, context_chars=48000, max_seconds=300)
        for task in manifest["review_tasks"]:
            if (task_filter and task["id"] not in task_filter) or task["id"] in done_review:
                continue
            if spent_tokens + args.review_tokens > args.total_tokens:
                print(f"[SKIP review] {task['id']} 超出总预算", flush=True)
                break
            print(f"[RUN review] {task['id']} ({task['repo']}) ...", flush=True)
            row = evaluate_review_task(task, repos[task["repo"]], model, judge_model,
                                       out_dir / "review" / task["id"], limits=review_limits)
            spent_tokens += (row["usage"]["input_tokens"] + row["usage"]["output_tokens"]
                             + row["judge_usage"]["input_tokens"] + row["judge_usage"]["output_tokens"])
            report["review_cases"].append(row)
            report["spent_tokens"] = spent_tokens
            print(f"  -> findings={len(row['findings'])} TP={row['true_positives']} "
                  f"GT_hit={row['gt_hits']}/{len(row['ground_truth'])} "
                  f"status={row['review_status']}/{row['judge_status']} ({row['seconds']}s)", flush=True)
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    report["spent_tokens"] = spent_tokens
    if report["fix_cases"]:
        report["fix_summary"] = {
            "resolved": sum(1 for c in report["fix_cases"] if c["resolved"]),
            "total": len(report["fix_cases"]),
            "fail_to_pass_passed": sum(c["fail_to_pass_passed"] for c in report["fix_cases"]),
            "fail_to_pass_total": sum(c["fail_to_pass_total"] for c in report["fix_cases"]),
            "pass_to_pass_passed": sum(c["pass_to_pass_passed"] for c in report["fix_cases"]),
            "pass_to_pass_total": sum(c["pass_to_pass_total"] for c in report["fix_cases"]),
        }
    if report["review_cases"]:
        report["review_summary"] = compute_review_metrics(report["review_cases"])

    report_path = out_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps({k: v for k, v in report.items() if k not in {"fix_cases", "review_cases"}},
                     ensure_ascii=False, indent=2))
    print(f"Report saved to: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
