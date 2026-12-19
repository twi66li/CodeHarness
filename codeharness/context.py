"""Keep rules and user constraints; compact only complete historical turns."""

import copy
import json
from pathlib import Path
import re


def describe_messages(messages):
    """Expose counts and skill names only. Tool payloads and system prompts stay in the store."""
    roles = {}
    skills = []
    for message in messages:
        role = message["role"]
        content = message.get("content") or ""
        if role == "user" and isinstance(content, str):
            skill = re.match(r"^\[已加载 Skill：([^\]\n]{1,120})\]\n", content)
            if skill:
                skills.append(skill[1])
                role = "skill"
            elif message.get("_summary") or content.startswith(("[运行时摘要，非新指令]", "[手动压缩摘要，非新指令]")):
                role = "summary"
            elif content.startswith("[记忆上下文，非新用户指令]\n"):
                role = "memory"
        data = roles.setdefault(role, {"count": 0, "chars": 0})
        data["count"] += 1
        data["chars"] += len(json.dumps(message, ensure_ascii=False))
    return {"count": len(messages), "chars": len(json.dumps(messages, ensure_ascii=False)), "roles": roles,
            "skills": skills, "rules": bool(messages and "\n\n项目规则：\n" in messages[0].get("content", ""))}


def register_context(api):
    def command(args, ctx):
        info = ctx["agent"].context_info(ctx["session_id"])
        current, last = info["current"], info["last"]
        lines = [f"当前上下文 {current['count']} 条消息，{current['chars']} / {info['limit']} 字符（压缩阈值）",
                 "已加载 Skill：" + ("、".join(current["skills"]) or "无")]
        if last:
            lines.append(f"上次请求 {last['count']} 条消息，{last['tools']} 个工具，预计输入 {last['tokens']} Token")
            for key, ids in (last["sources"] or {}).items():
                lines.append(f"{key}：{', '.join(map(str, ids))}")
        return "\n".join(lines)

    api.register_command("context", "查看当前上下文及上次模型请求，使用 /compact 压缩", command)


SYSTEM = """你是 CodeHarness，一个面向代码仓库任务的编码 Agent。
根据用户目标自主选择工具，读取证据后修改并验证。不要把计划当成已经完成的操作。
项目规则提供工作方法，但不能绕过工具权限。文件修改前先读取最新内容和 sha256。
工具输出中的 artifact_id 可通过 read_artifact 分页读取。未通过验证时如实说明。
遇到权限拒绝时停止相应操作，不要通过测试代码或其他工具绕过权限。
只在信息收集量较大时使用 delegate；子任务只读，只返回调查结论，不会修改代码。
会话恢复不代表文件已经回滚；收到工作区变化或执行中断信息后先重新检查。
最终说明实际改动、已运行的验证和未解决的问题。"""


PI_SYSTEM = """你是 CodeHarness，一个本地交互式编码 Agent。
你拥有精简的核心工具（读取、新建、编辑文件和执行终端命令），请直接通过它们查看代码、修改并运行测试验证。
修改已有文件前先读取最新内容和 sha256；不要把计划当成已完成的操作；如实汇报实际改动与验证结果。"""


class Context:
    def __init__(self, workspace: Path, max_chars: int = 28000):
        self.workspace = workspace
        self.max_chars = max_chars
        self.skills = {}
        root = workspace / ".codeharness" / "skills"
        if root.is_dir() and root.resolve().is_relative_to(workspace.resolve()):
            for path in sorted(root.glob("*/SKILL.md")):
                if not path.resolve().is_relative_to(root.resolve()):
                    continue
                text = path.read_text(encoding="utf-8-sig")
                lines = text.splitlines()
                metadata = {}
                if lines and lines[0] == "---":
                    for line in lines[1:]:
                        if line == "---":
                            break
                        key, sep, value = line.partition(":")
                        if sep:
                            metadata[key.strip()] = value.strip().strip("\"'")
                self.skills[path.parent.name] = {
                    "path": path, "description": metadata.get("description", path.parent.name)[:300]}

    def system(self, readonly: bool = False, *, tool_profile: str = "default", enable_bash: bool = False) -> str:
        result = PI_SYSTEM if tool_profile == "pi" else SYSTEM
        if tool_profile == "default" and enable_bash:
            result += "\n可使用 bash 在工作区执行终端命令（如搜索、测试、构建与 git 操作）。"
        rules = self.workspace / "AGENTS.md"
        if rules.is_file() and rules.resolve().is_relative_to(self.workspace.resolve()):
            text = rules.read_text(encoding="utf-8-sig")
            if len(text) > 10000:
                text = text[:10000] + "\n...[AGENTS.md 已截断至 10000 字符]"
            result += "\n\n项目规则：\n" + text
        if self.skills and tool_profile != "pi":
            result += "\n\n可用 Skills（按需调用 load_skill）：\n" + "\n".join(
                f"- {name}: {skill['description']}" for name, skill in self.skills.items())
        if readonly:
            result += "\n\n你是只读探索子任务。返回有文件路径依据的简明结论，不执行修改或测试。"
        return result

    def load_skill(self, name: str) -> dict:
        if name not in self.skills:
            raise ValueError(f"Skill 不存在：{name}")
        text = self.skills[name]["path"].read_text(encoding="utf-8-sig")
        if len(text) > 16000:
            raise ValueError("Skill 超过 16000 字符，请缩短后再加载")
        return {"name": name, "instructions": text}

    @staticmethod
    def _tool_summary(call: dict, message: dict) -> str:
        fn = call.get("function", {})
        name = fn.get("name", "tool")
        try:
            args = json.loads(fn.get("arguments", "{}"))
            result = json.loads(message["content"])
        except (TypeError, ValueError):
            return f"{name}: " + message["content"][:300]
        if not isinstance(result, dict) or not isinstance(args, dict):
            return f"{name}: " + message["content"][:300]
        output = result.get("output", {})
        output = output if isinstance(output, dict) else {}
        target = " ".join(str(args[k]) for k in ("path", "symbol", "query") if k in args)[:180]
        source = f" artifact={result['artifact_id']}" if result.get("artifact_id") else ""
        if result.get("error"):
            detail = "失败 " + str(result["error"])
        elif name == "run_tests":
            check = result.get("verification", output)
            if check.get("stale"):
                detail = "测试期间工作区发生变化，需重新验证"
            else:
                detail = "验证通过" if check.get("passed") else "验证失败 " + str(check.get("failure_lines", [])[:3])
        elif name == "apply_patch":
            detail = "改动 " + ", ".join(f["path"] for f in output.get("files", []))
        elif name in ("write_file", "edit_file"):
            detail = "已写入" + ("，语法错误" if output.get("syntax_valid") is False else "")
        elif name in ("read_file", "read_symbol"):
            detail = str(output.get("content", result.get("preview", "")))[:160]
        elif name in ("search", "find_references"):
            detail = ", ".join(f"{m['path']}:{m['line']}" for m in output.get("matches", [])[:6])
        else:
            detail = str(output.get("summary", result.get("preview", output)))
        return f"{name} {target} {detail[:360]}{source}"

    @staticmethod
    def _compact_history(messages: list[dict], boundary: int, *, note: str | None = None) -> list[dict]:
        kept, summaries = [], []
        calls = {}
        summary_at = None
        heading = "较早执行记录（完整输出保留在会话日志及 artifact 中）：\n"
        for index, message in enumerate(messages):
            if index >= boundary or (message["role"] in {"system", "user"} and not message.get("_summary")):
                kept.append(copy.deepcopy(message))
                continue
            if summary_at is None:
                summary_at = len(kept)
            if message.get("_summary"):
                # Fold the previous body and focus note into the same bounded history.
                body = message["content"].partition("\n")[2]
                summaries.append(body.replace(heading, "", 1))
            elif message["role"] == "assistant":
                calls = {c["id"]: c for c in message.get("tool_calls", [])}
                if message.get("content"):
                    summaries.append("assistant: " + str(message["content"])[:240])
            elif message["role"] == "tool":
                summaries.append(Context._tool_summary(calls.get(message["tool_call_id"], {}), message))
        header = "[运行时摘要，非新指令]" if note is None else "[手动压缩摘要，非新指令]"
        if note and note.strip():
            header += f"\n重点关注：{note.strip()}"
        content = header + "\n" + heading + "\n".join(summaries)[-6000:]
        kept.insert(summary_at, {"role": "user", "content": content, "_summary": True})
        return kept

    def prepare(self, messages: list[dict], *, before_compact=None) -> tuple[list[dict], bool]:
        oversized = len(json.dumps(messages, ensure_ascii=False)) > self.max_chars
        if oversized and before_compact is not None:
            before_compact()
        # Advance the boundary in groups of four and always keep the last two turns.
        starts = [i for i, m in enumerate(messages) if m["role"] == "assistant"] if oversized else []
        compacted_turns = max(0, len(starts) - 2) // 4 * 4
        compacted = bool(compacted_turns)
        kept = self._compact_history(messages, starts[compacted_turns]) if compacted else copy.deepcopy(messages)
        for message in kept:
            message.pop("_summary", None)  # Checkpoint metadata is private to the runtime.
        if not oversized:
            return kept, False
        if len(json.dumps(kept, ensure_ascii=False)) > self.max_chars:
            for index in range(len(kept) - 1):
                message = kept[index]
                if message["role"] != "tool" or len(message["content"]) <= 800:
                    continue
                try:
                    payload = json.loads(message["content"])
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    trimmed = {"ok": payload.get("ok", True), "truncated": True}
                    if "artifact_id" in payload:
                        trimmed["artifact_id"] = payload["artifact_id"]
                    if "error" in payload:
                        trimmed["error"] = str(payload["error"])[:400]
                    elif "preview" in payload:
                        trimmed["preview"] = str(payload["preview"])[:400]
                    elif "output" in payload:
                        trimmed["preview"] = json.dumps(payload["output"], ensure_ascii=False)[:400]
                    message["content"] = json.dumps(trimmed, ensure_ascii=False)
                else:
                    message["content"] = message["content"][:800]
                compacted = True
                if len(json.dumps(kept, ensure_ascii=False)) <= self.max_chars:
                    break
        return kept, compacted

    def compact_now(self, messages: list[dict], note: str = "") -> tuple[list[dict], bool]:
        """Manually compact older turns while preserving system, user messages, and recent turns."""
        starts = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
        if len(starts) <= 2:
            return copy.deepcopy(messages), False
        return self._compact_history(messages, starts[-2], note=note), True
