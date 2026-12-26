"""One execution loop is shared by the main agent and read-only workers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import time
from uuid import uuid4
from typing import Callable

from .context import Context, describe_messages, register_context
from .extensions import ExtensionHost
from .impact import register_impact
from .memory import register_memory_extension
from .models import Model, ModelError, Reply
from .planning import register_plan
from .plugins import python_key
from .review import register_review
from .sandbox import DEFAULT_DOCKER_IMAGE, DockerExecutor, Executor
from .store import Store
from .testing import register_test
from .tokens import Calibrator, estimate_json
from .tools import Policy, Registry, Tool, ToolError, Workspace, integer, parameters, register_workspace_tools, string


@dataclass
class Limits:
    max_requests: int = 24
    max_tokens: int = 60000
    output_tokens: int = 2048
    context_chars: int = 28000
    max_seconds: int = 600
    model_attempts: int = 3
    truncation_retries: int = 2

    def __post_init__(self):
        if min(self.max_requests, self.max_tokens, self.output_tokens, self.max_seconds, self.model_attempts) < 1:
            raise ValueError("预算和超时必须大于 0")
        if self.context_chars < 2000:
            raise ValueError("上下文字符预算不能小于 2000")
        if self.truncation_retries < 0:
            raise ValueError("截断重试次数不能为负数")


@dataclass
class Result:
    session_id: str
    status: str
    answer: str
    verification: str
    changed_files: list[str]
    usage: dict


@dataclass
class LoopState:
    sid: str
    readonly: bool
    deadline: float
    turn: int = 0
    local_requests: int = 0
    failed_attempts: int = 0
    truncations: int = 0
    recent_tools: list[tuple[str, str | None]] = field(default_factory=list)
    stall_warnings: set[tuple[str, str]] = field(default_factory=set)
    last_test_failure: str | None = None
    calibrator: Calibrator = field(default_factory=Calibrator)
    messages: list[dict] = field(default_factory=list)
    legacy_skills: dict[str, str] = field(default_factory=dict)
    event_cursor: int = 0
    writes: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    tracked: dict[str, str | None] = field(default_factory=dict)
    status: str = "budget_exhausted"
    answer: str = "已达到任务预算。可增加预算后恢复会话。"


def analysis_command(text):
    head = text.strip().split(None, 1)
    if head and head[0].lower() in {"/review", "/impact", "/test", "/plan", "/mcp"}:
        return head[0][1:].lower()
    return None


class Agent:
    def __init__(self, model: Model | None, workspace: Path, store: Store, policy: Policy | None = None,
                 limits: Limits | None = None, plugins: list[Path] | None = None,
                 observe: Callable | None = None, enable_delegate: bool = True, *, disabled_tools=(),
                 enable_bash: bool = False, tool_profile: str = "default", on_delta: Callable | None = None,
                 enable_memory: bool = False, discover_extensions: bool = False, memory_backend=None,
                 executor: Executor | None = None, cancelled: Callable[[], bool] | None = None,
                 plugin_center=None):
        if tool_profile not in {"default", "pi"}:
            raise ValueError("tool_profile 必须是 default 或 pi")
        self.model = model
        self.workspace = Workspace(workspace)
        self.store = store
        database = store.path.resolve()
        self.workspace.snapshot_exclusions = {database.with_name(database.name + suffix)
                                              for suffix in ("", "-wal", "-shm", "-journal")}
        self.policy = policy or Policy()
        self.limits = limits or Limits()
        self.plugin_center = plugin_center
        self.disabled_plugins = set(plugin_center.disabled) if plugin_center else set()
        self.plugins = [p for p in plugins or [] if python_key(p) not in self.disabled_plugins]
        self.observe = observe or (lambda kind, data: None)
        self.enable_delegate = enable_delegate
        self.disabled_tools = frozenset(disabled_tools)
        self.enable_bash = enable_bash
        self.tool_profile = tool_profile
        self.on_delta = on_delta
        self.cancelled = cancelled
        self.enable_memory = enable_memory and "memory" not in self.disabled_plugins
        self.discover_extensions = discover_extensions
        self.memory_backend = memory_backend
        self.executor = executor
        self._extensions: ExtensionHost | None = None
        self._owned_memory = None
        self._model_access_error = None

    def _ensure_extensions(self) -> ExtensionHost:
        if self._extensions is not None:
            return self._extensions
        host = ExtensionHost(self.workspace.root, self.store)
        if self.enable_memory:
            mem = register_memory_extension(host.api(), backend=self.memory_backend)
            if self.memory_backend is None:
                self._owned_memory = mem
        if self.discover_extensions:
            host.discover(self.workspace.root)
        for path in self.plugins:
            host.load_file(path)
        host.register_builtin(register_review)
        host.register_builtin(register_impact)
        host.register_builtin(register_test)
        host.register_builtin(register_plan)
        host.register_builtin(register_context)
        if self.plugin_center and self.plugin_center.servers:
            host.api().register_command("mcp", "[工具名 JSON参数] 列出或调用已授权的本机工具", self._mcp_command)
        for key in self.disabled_plugins:
            host.commands.pop(key, None)
        self._extensions = host
        return host

    def close(self):
        if isinstance(self.executor, DockerExecutor):
            self.executor.close()
        if self._owned_memory is not None:
            self._owned_memory.close()
            self._owned_memory = None

    def commands(self) -> dict:
        return dict(self._ensure_extensions().commands)

    def memory_store(self):
        if not self.enable_memory:
            raise ValueError("项目记忆未启用，请使用 --enable-memory 启动工作台。")
        self._ensure_extensions()
        return self.memory_backend or self._owned_memory

    def copy_session_pins(self, source_sid: str, new_sid: str):
        if self.enable_memory:
            memory = self.memory_store()
            for pin in memory.list_pins(source_sid):
                memory.pin(new_sid, pin["content"])

    def _registry(self, sid: str, context: Context, readonly: bool, deadline: float) -> Registry:
        policy = Policy(readonly=True) if readonly else self.policy
        registry = Registry(self.workspace, policy)
        register_workspace_tools(registry, deadline=deadline, enable_bash=self.enable_bash,
                                 tool_profile=self.tool_profile, executor=self.executor)
        if readonly:
            registry.tools = {name: tool for name, tool in registry.tools.items() if tool.effect == "read"}

        if context.skills and self.tool_profile != "pi":
            def load_skill(name):
                result = context.load_skill(name)
                self.store.append(sid, "skill_loaded", {**result, "delivery": "message"})
                return {"name": result["name"], "loaded": True, "chars": len(result["instructions"])}

            registry.register(Tool("load_skill", "按名称加载已列出的 Skill 工作方法。", parameters({
                "name": string("Skill 目录名")}, ["name"]), load_skill))

        def read_artifact(artifact_id, offset=0, chars=4000):
            if offset < 0 or not 1 <= chars <= 6000:
                raise ToolError("offset 必须非负，chars 应在 1 到 6000 之间")
            text = self.store.read_artifact(sid, artifact_id)
            return {"artifact_id": artifact_id, "offset": offset,
                    "content": text[offset:offset + chars], "total_chars": len(text)}

        if self.tool_profile != "pi":
            registry.register(Tool("read_artifact", "分页读取本任务已保存的完整工具输出。", parameters({
                "artifact_id": string("工具结果中的产物 ID"), "offset": integer("字符偏移，默认 0"),
                "chars": integer("读取字符数，默认 4000，上限 6000")}, ["artifact_id"]), read_artifact))

        if not readonly:
            if self.enable_delegate and self.tool_profile != "pi":
                def delegate(task):
                    child = self.run(task, parent_id=sid, readonly=True, deadline=deadline)
                    return {"session_id": child.session_id, "status": child.status,
                            "summary": child.answer[:6000], "usage": child.usage}

                registry.register(Tool("delegate", "把一条独立的只读调查交给子任务。若要比较多份同名实现、追踪多条调用链"
                                       "或分页调查大型模块，优先委派其中一个明确的问题，再用结论定位并修改。"
                                       "子任务有独立上下文，共享总预算，最多 6 次模型请求。", parameters({
                    "task": string("仅委派一个调查目标，要求返回活跃文件路径、函数或测试证据及简要结论")}, ["task"]),
                    delegate, "delegate"))
            self._ensure_extensions().apply_to_registry(registry, include_tools=self.tool_profile != "pi")
            if self.plugin_center and self.tool_profile != "pi" and not isinstance(self.executor, DockerExecutor):
                self.plugin_center.register_tools(registry, deadline)
        for name in self.disabled_tools:
            registry.tools.pop(name, None)
        if "test" in self.disabled_plugins:
            registry.tools.pop("run_tests", None)
        return registry

    def tool_names(self) -> list[str]:
        context = Context(self.workspace.root, self.limits.context_chars)
        return list(self._registry("preview", context, False, time.monotonic() + 60).tools)

    def context_info(self, sid: str | None) -> dict:
        context = Context(self.workspace.root, self.limits.context_chars)
        info = {"limit": context.max_chars, "skills": sorted(context.skills), "last": None}
        if not sid:
            system = context.system(tool_profile=self.tool_profile, enable_bash=self.enable_bash)
            info["current"] = describe_messages([{"role": "system", "content": system}])
            return info
        state = LoopState(sid, False, time.monotonic() + 60)
        self._sync_messages(state)
        info["current"] = describe_messages(state.messages)
        requests = self.store.events(sid, kinds=("model_request",), latest=True)
        if requests:
            request = requests[0]["data"]
            info["last"] = {**describe_messages(request.get("messages", [])),
                            "tools": len(request.get("tools", [])), "model": request.get("model"),
                            "tokens": request.get("estimated_input"), "sources": request.get("memory_sources")}
        return info

    def compact(self, sid: str, note: str = "") -> dict:
        if "context" in self.disabled_plugins:
            raise ValueError("上下文管理插件已停用。")
        context = Context(self.workspace.root, self.limits.context_chars)
        state = LoopState(sid, False, time.monotonic() + 60)
        self._sync_messages(state)
        before_count = len(state.messages)
        before_chars = len(json.dumps(state.messages, ensure_ascii=False))
        extra_notes = [str(item) for item in self._ensure_extensions().emit(
            "before_compact", {"session_id": sid, "note": note, "manual": True}) if item]
        combined_note = "\n".join([part for part in [note.strip(), *extra_notes] if part])
        compacted, changed = context.compact_now(state.messages, note=combined_note)
        if not changed:
            return {"compacted": False, "before_messages": before_count, "after_messages": before_count,
                    "before_chars": before_chars, "after_chars": before_chars}
        after_chars = len(json.dumps(compacted, ensure_ascii=False))
        self.store.append(sid, "compact_checkpoint", {"messages": compacted, "note": combined_note})
        self.store.append(sid, "context_compacted", {"original_messages": before_count,
            "sent_messages": len(compacted), "strategy": "manual_compact"})
        return {"compacted": True, "before_messages": before_count, "after_messages": len(compacted),
                "before_chars": before_chars, "after_chars": after_chars}

    def run(self, task: str, session_id: str | None = None, parent_id: str | None = None,
            readonly: bool = False, deadline: float | None = None, *, initial_investigation: str | None = None,
            stream: bool = True) -> Result:
        if not task.strip():
            raise ValueError("任务不能为空")
        if parent_id is None:
            self._model_access_error = None
        deadline = deadline or time.monotonic() + self.limits.max_seconds
        context = Context(self.workspace.root, self.limits.context_chars)
        tracked = {}
        sid, readonly, baseline = self._open_session(task, session_id, parent_id, readonly, context, tracked)
        state = LoopState(sid, readonly, deadline, tracked=tracked)
        if session_id:
            self._publish_skills(sid)
            self._restore_detectors(state)
        try:
            command = analysis_command(task) if not readonly and not parent_id else None
            if command and command in self.disabled_plugins:
                raise ValueError(f"/{command} 插件已停用。")
            if command == "mcp" and not (self.plugin_center and self.plugin_center.servers):
                raise ValueError("没有加载 MCP 服务，请使用 --mcp-config。")
            registry = self._registry(sid, context, readonly or command in {"review", "impact", "plan"}, deadline)
            if not readonly:
                self._ensure_extensions().emit("session_start", {
                    "session_id": sid, "workspace": self.workspace.root, "resumed": bool(session_id)})
            if initial_investigation and not session_id and not command:
                child = registry.invoke("delegate", {"task": initial_investigation})
                self.store.append(sid, "initial_investigation", {"session_id": child["session_id"],
                                                                  "status": child["status"]})
                self.store.append(sid, "message", {"role": "user", "content":
                    f"[只读子任务结果，需核实，状态 {child['status']}]\n{child['summary']}"})
            if command:
                args = task.strip().split(None, 1)
                before = self.store.usage(sid)
                ctx = {"agent": self, "registry": registry, "session_id": sid, "deadline": deadline,
                       "state": state, "stopped": lambda: self._timed_out(state)}
                handler = self.commands()[command].handler
                state.status, state.answer, report = handler(args[1] if len(args) > 1 else "", ctx)
                after = self.store.usage(sid)
                report["status"] = state.status
                report["usage"] = {k: after[k] - before[k] for k in ("requests", "input_tokens", "output_tokens")}
                report["usage"]["estimated"] = bool(report["usage"]["requests"] and after["estimated"])
                kind = "plan" if command == "plan" and report.get("items") else "analysis"
                if command != "mcp":
                    self.store.append(sid, kind, report)
                self.store.append(sid, "message", {"role": "assistant", "content": state.answer})
            else:
                while (reply := self._next_request(state, registry, context, stream=stream)) is not None:
                    calls = reply.message.get("tool_calls", [])
                    if not calls:
                        state.status = "completed"
                        state.answer = reply.message.get("content", "") or "模型已结束本轮任务。"
                        break
                    if self._execute_calls(state, registry, calls):
                        break
        except KeyboardInterrupt:
            state.status = "cancelled"
            state.answer = "任务已中断，运行记录已保存。恢复前会检查未完成工具调用。"
        except Exception as exc:
            state.status, state.answer = "error", str(exc)
        result = self._finalize(state, baseline)
        if not readonly and self._extensions is not None:
            try:
                self._extensions.emit("session_end", {"session_id": sid, "task": task, "result": result,
                                                      "agent_changed_files": sorted(state.writes)})
            except Exception:
                pass
        return result

    def _open_session(self, task: str, session_id: str | None, parent_id: str | None,
                      readonly: bool, context: Context, tracked: dict) -> tuple[str, bool, dict]:
        if session_id:
            for event in self.store.events(session_id, expand=False, kinds=("tool_finished",)):
                tracked.update(event["data"].get("first_writes", {}))
        snapshot = self.workspace.snapshot(use_cache=False, tracked=tracked)
        baseline = snapshot
        saved_sandbox = None
        if session_id:
            session = self.store.session(session_id)
            if Path(session["workspace"]).resolve() != self.workspace.root:
                raise ValueError("恢复时的工作区与原会话不一致")
            readonly = bool(session["parent_id"])
            sid = session_id
            saved_sandbox = self.store.sandbox_config(sid)
            if self.executor is None and saved_sandbox and saved_sandbox["mode"] == "docker":
                self.executor = DockerExecutor(saved_sandbox.get("image", DEFAULT_DOCKER_IMAGE))
            self.store.repair_pending(sid)
            baseline = (self.store.latest_data(sid, "baseline") or {}).get("files", snapshot)
            previous = self.store.files_at(sid)
            if previous is None:
                previous = baseline
            changed = sorted(p for p in previous.keys() | snapshot.keys() if previous.get(p) != snapshot.get(p))
            if changed:
                self.store.append(sid, "message", {"role": "user", "content":
                    "恢复检查：以下文件与上次检查点不同，继续前重新读取：" + json.dumps(changed, ensure_ascii=False)})
            self.store.append(sid, "message", {"role": "user", "content": task})
        else:
            sid = self.store.create(self.workspace.root, self.model.name if self.model else "local", parent_id)
            self.store.append(sid, "message", {"role": "system", "content": context.system(
                readonly, tool_profile=self.tool_profile, enable_bash=self.enable_bash)})
            self.store.append(sid, "message", {"role": "user", "content": task})
        if isinstance(self.executor, DockerExecutor):
            if saved_sandbox:
                self.executor.excluded_paths.update((self.workspace.root / path).resolve()
                                                    for path in saved_sandbox.get("excluded_paths", ()))
            self.executor.exclude_store(self.store.path)
            sandbox = {"mode": "docker", "image": self.executor.image}
            excluded = sorted(path.relative_to(self.workspace.root).as_posix()
                              for path in self.executor.excluded_paths if path.is_relative_to(self.workspace.root))
            if excluded:
                sandbox["excluded_paths"] = excluded
        else:
            sandbox = {"mode": "local"}
        if saved_sandbox != sandbox:
            self.store.append(sid, "sandbox_config", sandbox)
        if not session_id:
            self._save_snapshot(sid, "baseline", snapshot)
        self.store.status(sid, "running")
        self.observe("session", {"id": sid, "readonly": readonly})
        return sid, readonly, baseline

    def _save_snapshot(self, sid: str, kind: str, files: dict):
        self.store.append(sid, kind, {"files": files})
        if len(files) > 20000:
            self.store.append(sid, "workspace_warning", {"files": len(files),
                "message": "快照超过 20000 个文件。请缩小工作区或用 .gitignore 排除生成物。"})

    def _publish_skills(self, sid: str):
        events = self.store.events(sid, expand=False, kinds=("skill_loaded", "skill_injected"))
        published = {e["data"]["name"] for e in events if e["kind"] == "skill_injected" or
                     (e["kind"] == "skill_loaded" and e["data"].get("delivery") != "message")}
        for event in events:
            if event["kind"] != "skill_loaded" or event["data"].get("delivery") != "message":
                continue
            data = event["data"]
            name = data["name"]
            if name not in published:
                message = {"role": "user", "content": f"[已加载 Skill：{name}]\n" + data["instructions"]}
                self.store.append(sid, "skill_injected", {"name": name, "message": message})
                published.add(name)

    @staticmethod
    def _tool_signature(name: str, args, outcome: dict) -> str:
        packed = json.dumps([name, args, outcome], ensure_ascii=False, sort_keys=True)
        return sha256(packed.encode("utf-8")).hexdigest()

    def _restore_detectors(self, state: LoopState):
        events = self.store.events(state.sid, expand=False, kinds=(
            "message", "compact_checkpoint", "skill_injected", "skill_loaded", "model_request",
            "usage", "model_truncated", "tool_stall_warning", "tool_finished"))
        self._sync_messages(state, events)
        finished = [event["data"] for event in events if event["kind"] == "tool_finished"][-12:]
        legacy_ids = {row["call_id"] for row in finished if "signature" not in row}
        legacy_args = {}
        pending_estimate = None
        for event in events:
            data = event["data"]
            if event["kind"] == "model_request":
                pending_estimate = data.get("raw_estimated_input")
                state.turn = max(state.turn, int(data.get("turn", state.turn + 1)))
            elif event["kind"] == "usage" and pending_estimate is not None:
                if not data.get("estimated"):
                    state.calibrator.observe(pending_estimate, data["input_tokens"])
                pending_estimate = None
            elif event["kind"] == "model_truncated":
                state.truncations += 1
            elif event["kind"] == "tool_stall_warning":
                state.stall_warnings.add((data["kind"], data["key"]))
            elif event["kind"] == "message" and data.get("role") == "assistant":
                state.truncations = 0
                for call in data.get("tool_calls", []):
                    if call["id"] not in legacy_ids:
                        continue
                    raw = call["function"]["arguments"]
                    try:
                        legacy_args[call["id"]] = json.loads(raw)
                    except (TypeError, ValueError):
                        legacy_args[call["id"]] = raw
        for row in finished:
            result = row["result"]
            signature = row.get("signature")
            if not signature:
                outcome = {key: value for key, value in result.items() if key != "artifact_id"}
                if result.get("truncated") and result.get("artifact_id"):
                    try:
                        outcome = json.loads(self.store.read_artifact(state.sid, result["artifact_id"]))
                    except ValueError:
                        pass
                signature = self._tool_signature(row["name"], legacy_args.get(row["call_id"]), outcome)
            state.recent_tools.append((signature, result.get("error")))

    def _sync_messages(self, state: LoopState, events: list[dict] | None = None):
        if events is None:
            events = self.store.events(state.sid, after=state.event_cursor, expand=False,
                                       kinds=("message", "compact_checkpoint", "skill_injected", "skill_loaded"))
        for event in events:
            data = event["data"]
            if event["kind"] == "compact_checkpoint":
                checkpoint = [dict(message) for message in data["messages"]]
                if not any(m.get("_summary") for m in checkpoint):
                    # Legacy checkpoints inserted summaries as plain user messages.
                    originals = {m["content"] for m in state.messages if m["role"] == "user" and not m.get("_summary")}
                    for message in checkpoint:
                        if (message["role"] == "user" and message["content"].startswith("[手动压缩摘要，非新指令]\n")
                                and message["content"] not in originals):
                            message["_summary"] = True
                state.messages = checkpoint
            elif event["kind"] == "message":
                state.messages.append(data)
            elif event["kind"] == "skill_injected":
                state.messages.append(data["message"])
            elif event["kind"] == "skill_loaded" and data.get("delivery") != "message":
                state.legacy_skills[data["name"]] = data["instructions"]
            state.event_cursor = event["id"]

    def _can_request(self, state: LoopState, usage: dict) -> bool:
        return usage["requests"] < self.limits.max_requests and (not state.readonly or state.local_requests < 6)

    def _timed_out(self, state: LoopState, message="已达到任务时间上限。", *, seconds_left=None) -> bool:
        if self.cancelled and self.cancelled():
            state.status, state.answer = "cancelled", "任务已停止，已完成的操作和记录会保留。"
            return True
        if seconds_left is None:
            seconds_left = state.deadline - time.monotonic()
        if seconds_left > 0:
            return False
        state.status, state.answer = "timeout", message
        return True

    def _next_request(self, state: LoopState, registry: Registry, context: Context, *, stream=True) -> Reply | None:
        sid = state.sid
        retry_output_cap = min(2 * self.limits.output_tokens, 8192)
        output_cap = retry_output_cap if state.truncations == 1 else self.limits.output_tokens
        turn = state.turn + 1
        attempt = 0
        while True:
            if self._model_access_error:
                state.status, state.answer = "error", self._model_access_error
                return None
            usage = self.store.usage(sid)
            if not self._can_request(state, usage) or self._timed_out(state):
                return None
            self._sync_messages(state)
            messages = state.messages
            if state.legacy_skills:
                messages = list(messages)
                messages[0] = dict(messages[0])
                messages[0]["content"] += "\n\n已加载 Skills：\n" + "\n".join(state.legacy_skills.values())
            before_compact = None
            if not state.readonly and self._extensions is not None and self._extensions.handlers["before_compact"]:
                before_compact = lambda: self._extensions.emit(
                    "before_compact", {"session_id": sid, "note": "", "manual": False})
            prepared, compacted = context.prepare(messages, before_compact=before_compact)
            memory_sources = {}
            if not state.readonly and self._extensions is not None:
                for item in self._extensions.emit("before_context", {"session_id": sid, "messages": prepared}):
                    if isinstance(item, dict) and isinstance(item.get("message"), dict):
                        memory_sources.update(item.get("memory_sources", {}))
                        pos = max(1, min(len(prepared), int(item.get("insert_at", len(prepared)))))
                        prepared.insert(pos, dict(item["message"]))
            schemas = registry.schemas()
            raw_estimate = estimate_json([prepared, schemas])
            estimated_input = state.calibrator.adjust(raw_estimate)
            remaining = self.limits.max_tokens - usage["input_tokens"] - usage["output_tokens"] - estimated_input
            min_output = min(256, self.limits.output_tokens)
            requests_left = self.limits.max_requests - usage["requests"]
            if state.readonly:
                requests_left = min(requests_left, 6 - state.local_requests)
            if state.local_requests and (requests_left <= 2 or remaining < estimated_input + output_cap * 2):
                advice = ("请直接总结已有证据和未完成项。" if requests_left == 1 or state.readonly else
                          "优先验证已有修改并收尾，明确未完成项。")
                hint = {"role": "user", "content": f"[预算提醒] 最多剩 {requests_left} 次请求（含本次）。{advice}"}
                estimate = estimate_json([prepared + [hint], schemas])
                extra = state.calibrator.adjust(estimate) - estimated_input
                if remaining - extra >= min_output:
                    prepared.append(hint)
                    raw_estimate, estimated_input, remaining = estimate, estimated_input + extra, remaining - extra
            if remaining < min_output:
                return None
            output_tokens = min(output_cap, remaining)
            output_cap = self.limits.output_tokens
            if compacted:
                self.store.append(sid, "context_compacted", {"original_messages": len(messages),
                    "sent_messages": len(prepared), "strategy": "keep_user_constraints_and_recent_turns"})
            prepare_attempt = getattr(self.model, "prepare_attempt", None)
            if prepare_attempt is not None:
                previous_model = self.model.name
                try:
                    prepare_attempt(estimated_input, output_tokens)
                except ModelError as exc:
                    self.store.append(sid, "model_error", {"turn": turn, "attempt": 0, "error": str(exc),
                        "retryable": exc.retryable, "access_denied": exc.access_denied,
                        "quota_exhausted": exc.quota_exhausted, "preflight": True})
                    raise
                if self.model.name != previous_model:
                    self.observe("model_switch", {"previous": previous_model, "model": self.model.name})
            seconds_left = state.deadline - time.monotonic()
            if self._timed_out(state, seconds_left=seconds_left):
                return None
            state.turn = turn
            attempt += 1
            # Each physical model attempt counts towards the shared budget.
            self.store.append(sid, "model_request", {"turn": turn, "attempt": attempt, "model": self.model.name,
                "memory_sources": memory_sources,
                "messages": prepared, "tools": schemas, "max_tokens": output_tokens,
                "estimated_input": estimated_input, "raw_estimated_input": raw_estimate,
                "remaining_seconds": seconds_left})
            state.local_requests += 1
            req_started = time.monotonic()
            try:
                if stream and self.on_delta is not None and getattr(self.model, "supports_stream", False):
                    # 保持流式传输，但只读子任务的增量不能混入主会话。
                    sink = (lambda _kind, _text: None) if state.readonly else self.on_delta
                    reply = self.model.complete(prepared, schemas, output_tokens,
                                                timeout=seconds_left, on_delta=sink)
                else:
                    reply = self.model.complete(prepared, schemas, output_tokens, timeout=seconds_left)
            except ModelError as exc:
                duration_ms = max(0, int(round((time.monotonic() - req_started) * 1000)))
                if exc.truncated:
                    if exc.usage is not None:
                        state.calibrator.observe(raw_estimate, exc.usage[0])
                    if not self._recover_truncation(state, exc, estimated_input, output_tokens, attempt, duration_ms):
                        return None
                    if state.truncations == 1:
                        output_cap = retry_output_cap
                    continue
                if not self._retry(state, exc, estimated_input, output_tokens, min_output, attempt, duration_ms):
                    return None
                continue
            duration_ms = max(0, int(round((time.monotonic() - req_started) * 1000)))
            state.failed_attempts = 0
            state.truncations = 0
            if not reply.estimated:
                state.calibrator.observe(raw_estimate, reply.input_tokens)
            self.store.append(sid, "usage", {"turn": turn, "attempt": attempt, "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens, "estimated": reply.estimated,
                "cached_tokens": reply.cached_tokens, "duration_ms": duration_ms})
            self.store.append(sid, "message", reply.message)
            return None if self._timed_out(state) else reply

    def _recover_truncation(self, state: LoopState, exc: ModelError, estimated_input: int,
                            output_tokens: int, attempt: int, duration_ms: int) -> bool:
        state.truncations += 1
        input_use, output_use = exc.usage or (estimated_input, output_tokens)
        self.store.append(state.sid, "usage", {"turn": state.turn, "attempt": attempt, "input_tokens": input_use,
            "output_tokens": output_use, "estimated": exc.usage is None, "failed_attempt": True,
            "duration_ms": duration_ms})
        self.store.append(state.sid, "model_truncated", {"turn": state.turn, "attempt": attempt,
            "max_tokens": output_tokens, "duration_ms": duration_ms})
        if self._timed_out(state):
            return False
        if state.truncations > self.limits.truncation_retries:
            state.status, state.answer = "error", "模型输出连续被截断"
            return False
        self.store.append(state.sid, "message", {"role": "user", "content":
            "上一次回复达到单次输出上限被截断，已丢弃。请使用当前可用的编辑工具分多次修改，每次只改一处。"})
        return True

    def _retry(self, state: LoopState, exc: ModelError, estimated_input: int, output_tokens: int,
               min_output: int, attempt: int, duration_ms: int) -> bool:
        sid = state.sid
        state.failed_attempts += 1
        if exc.access_denied:
            self._model_access_error = str(exc)
        self.store.append(sid, "model_error", {"turn": state.turn, "attempt": attempt,
            "error": str(exc), "retryable": exc.retryable, "access_denied": exc.access_denied,
            "quota_exhausted": exc.quota_exhausted, "duration_ms": duration_ms})
        # Reserve output only when a provider may have generated tokens.
        input_use, output_use = exc.usage or ((estimated_input, output_tokens) if exc.consume_output_budget else (0, 0))
        self.store.append(sid, "usage", {"turn": state.turn, "attempt": attempt, "input_tokens": input_use,
            "output_tokens": output_use, "estimated": exc.usage is None, "failed_attempt": True})
        if self._timed_out(state):
            return False
        if exc.access_denied or not exc.retryable or state.failed_attempts >= self.limits.model_attempts:
            raise exc
        usage = self.store.usage(sid)
        if (not self._can_request(state, usage)
                or self.limits.max_tokens - usage["input_tokens"] - usage["output_tokens"] < estimated_input + min_output):
            return False
        delay = exc.retry_after if exc.retry_after is not None else 0.5 * 2 ** (state.failed_attempts - 1)
        if self._timed_out(state, "剩余任务时间不足以等待模型重试。",
                           seconds_left=state.deadline - time.monotonic() - delay):
            return False
        self.store.append(sid, "model_retry", {"turn": state.turn, "next_attempt": attempt + 1,
            "delay_seconds": delay})
        time.sleep(delay)
        return True

    def run_selected_test(self, state, registry, runner, path, initial):
        return self._run_selected_tool(state, registry, "run_tests", {"runner": runner, "path": path}, initial)

    def _mcp_command(self, args, ctx):
        registry = ctx["registry"]
        tools = [name for name in registry.tools if name in registry.mcp_tools]
        if not args:
            return "completed", "已授权 MCP 工具\n" + ("\n".join(tools) or "暂无可用工具。"), {}
        parts = args.split(None, 1)
        name = parts[0]
        if name not in tools:
            raise ToolError("该 MCP 工具未授权或当前执行环境不允许调用。")
        values = json.loads(parts[1]) if len(parts) > 1 else {}
        if ctx["stopped"]():
            return ctx["state"].status, ctx["state"].answer, {}
        result = self._run_selected_tool(ctx["state"], registry, name, values)
        if ctx["stopped"]():
            return ctx["state"].status, ctx["state"].answer, {}
        if not result["ok"]:
            return "error", result["error"], {}
        output = result["output"]
        text = output.get("content") or json.dumps(output.get("structuredContent", output), ensure_ascii=False)
        return "completed", text[:4000] or "调用完成。", {}

    def _run_selected_tool(self, state, registry, name, values, initial=None):
        # Save the same call pair as the model loop; never replay an interrupted side effect.
        call = {"id": "call_" + uuid4().hex, "type": "function", "function": {
            "name": name, "arguments": json.dumps(values, ensure_ascii=False)}}
        self.store.append(state.sid, "message", {"role": "assistant", "content": "", "tool_calls": [call]})
        self._start_call(state, registry, call)
        args, outcome, duration = self._invoke_call(registry, call)
        _, result = self._record_call(state, registry, call, args, outcome, duration, initial)
        return outcome if result["ok"] else result

    def _execute_calls(self, state: LoopState, registry: Registry, calls: list[dict]) -> bool:
        sid = state.sid
        warnings = []
        loaded_skill = False
        parallel = len(calls) > 1 and not (registry.before or registry.after) and all(
            (tool := registry.tools.get(call["function"]["name"])) is not None
            and tool.effect == "read" and tool.parallel_safe for call in calls)
        outcomes = []
        if parallel:
            scheduled = []
            for call in calls:
                if self._timed_out(state):
                    break
                self._start_call(state, registry, call)
                scheduled.append(call)
            calls = scheduled
            with ThreadPoolExecutor(max_workers=4) as executor:
                outcomes = list(executor.map(lambda call: self._invoke_call(registry, call), calls))

        for index, call in enumerate(calls):
            test_inputs = None
            if parallel:
                args, outcome, duration_ms = outcomes[index]
            else:
                if self._timed_out(state):
                    return True
                self._start_call(state, registry, call)
                if call["function"]["name"] == "run_tests":
                    test_inputs = self.workspace.snapshot(use_cache=False, tracked=state.tracked)
                args, outcome, duration_ms = self._invoke_call(registry, call)
            signature, result = self._record_call(state, registry, call, args, outcome, duration_ms, test_inputs)
            loaded_skill |= call["function"]["name"] == "load_skill" and result["ok"]
            if self._model_access_error:
                state.status, state.answer = "error", self._model_access_error
                return True
            if self._timed_out(state):
                if parallel:
                    continue
                return True
            if call["function"]["name"] == "run_tests" and outcome["ok"]:
                output = outcome["output"]
                failure = None if output["passed"] or output.get("stale") else self._tool_signature(
                    "run_tests", args, output.get("failure_lines") or output.get("output", "")[-500:])
                if failure and failure == state.last_test_failure and ("tests", failure) not in state.stall_warnings:
                    warnings.append(("tests", failure, "测试失败信息未改变，请重新检查假设和最近的修改。"))
                state.last_test_failure = failure
            if self._track_stall(state, signature, result.get("error"), warnings):
                state.status, state.answer = "stalled", "工具重复执行且结果没有变化，任务已停止。"
                if not parallel:
                    self.store.repair_pending(sid)
                    break
        for kind, key, message in warnings:
            self.store.append(sid, "tool_stall_warning", {"kind": kind, "key": key})
            self.store.append(sid, "message", {"role": "user", "content": message})
        if loaded_skill:
            self._publish_skills(sid)
        return state.status in {"stalled", "timeout"}

    def _start_call(self, state: LoopState, registry: Registry, call: dict):
        sid = state.sid
        name = call["function"]["name"]
        tool = registry.tools.get(name)
        raw_args = call["function"].get("arguments")
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except ValueError:
            parsed_args = None
        self.store.append(sid, "tool_started", {"turn": state.turn, "call_id": call["id"], "name": name,
            "effect": tool.effect if tool is not None else None})
        self.observe("tool", {"session_id": sid, "name": name, "arguments": parsed_args})

    @staticmethod
    def _tool_failure(exc: Exception) -> dict:
        expected = isinstance(exc, (ToolError, ValueError, TypeError, OSError, subprocess.TimeoutExpired))
        message = str(exc) if expected else f"{type(exc).__name__}: {exc}"
        return {"ok": False, "error": message[:1000]}

    def _invoke_call(self, registry: Registry, call: dict) -> tuple:
        args = call["function"]["arguments"]
        started = time.monotonic()
        try:
            args = json.loads(args)
            outcome = {"ok": True, "output": registry.invoke(call["function"]["name"], args)}
        except Exception as exc:
            outcome = self._tool_failure(exc)
        duration_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        return args, outcome, duration_ms

    def _record_call(self, state: LoopState, registry: Registry, call: dict, args, outcome: dict,
                     duration_ms: int = 0, test_inputs: dict | None = None) -> tuple:
        sid = state.sid
        name, cid = call["function"]["name"], call["id"]
        tool = registry.tools.get(name)
        run_tests_snapshot = None
        first_writes = {}
        result = outcome
        if outcome["ok"]:
            try:
                output = outcome["output"]
                if name in {"write_file", "edit_file", "apply_patch"}:
                    for row in output["files"] if name == "apply_patch" else [output]:
                        path = self.workspace.path(row["path"]).relative_to(self.workspace.root).as_posix()
                        before = state.writes[path][0] if path in state.writes else row.get("before_sha256")
                        state.writes[path] = (before, row.get("after_sha256", row.get("sha256")))
                        if path not in state.tracked:
                            first_writes[path] = before
                    state.tracked.update(first_writes)
                if name == "run_tests":
                    run_tests_snapshot = self.workspace.snapshot(use_cache=False, tracked=state.tracked)
                    if test_inputs != run_tests_snapshot:
                        output["stale"] = True
                        output["passed"] = False
                        output["warning"] = "测试期间工作区发生变化，需要重新验证。"
                full = json.dumps(outcome, ensure_ascii=False)
                aid = self.store.artifact(sid, full)
                result = {"ok": True, "artifact_id": aid}
                if len(full) > 6500:
                    result.update({"preview": full[:6000], "truncated": True})
                    if name == "run_tests":
                        result["verification"] = {"passed": output["passed"],
                            "stale": output.get("stale", False),
                            "failure_lines": [line[:160] for line in output.get("failure_lines", [])[:3]]}
                else:
                    result["output"] = output
                if name == "run_tests":
                    self.store.append(sid, "verification", {"passed": output["passed"],
                        "stale": output.get("stale", False), "files": run_tests_snapshot, "artifact_id": aid})
            except Exception as exc:
                result = self._tool_failure(exc)
        if name == "run_tests" and tool and not result["ok"]:
            run_tests_snapshot = self.workspace.snapshot(use_cache=False, tracked=state.tracked)
            self.store.append(sid, "verification", {"passed": False, "files": run_tests_snapshot, "artifact_id": None})
        signature = self._tool_signature(name, args, json.loads(full) if result["ok"] else result)
        self.store.append(sid, "tool_finished", {"turn": state.turn, "call_id": cid, "name": name,
            **({"first_writes": first_writes} if first_writes else {}),
            "result": result, "signature": signature, "duration_ms": duration_ms})
        self.store.append(sid, "message", {"role": "tool", "tool_call_id": cid,
            "content": json.dumps(result, ensure_ascii=False)})
        if tool and tool.effect in {"write", "execute"}:
            files = run_tests_snapshot if run_tests_snapshot is not None else self.workspace.snapshot(
                use_cache=(tool.effect == "write"), tracked=state.tracked)
            self._save_snapshot(sid, "checkpoint", files)
        return signature, result

    @staticmethod
    def _track_stall(state: LoopState, signature: str, error: str | None, warnings: list) -> bool:
        recent = state.recent_tools
        recent.append((signature, error))
        del recent[:-12]

        def warn(kind, key, message):
            if (kind, key) not in state.stall_warnings:
                warnings.append((kind, key, message))
                state.stall_warnings.add((kind, key))

        if len(recent) >= 3 and all(item[0] == signature for item in recent[-3:]):
            warn("signature", signature, "你已重复相同操作 3 次且结果相同，请换一种方法或说明阻塞原因。")
        if error and len(recent) >= 4 and all(item[1] == error for item in recent[-4:]):
            warn("error", error, "工具连续 4 次返回相同错误，请换一种方法或说明阻塞原因。")
        if len(recent) >= 5 and all(item[0] == signature for item in recent[-5:]):
            return True
        for width in (2, 3, 4):
            block = recent[-width:]
            if len(recent) < 2 * width or recent[-2 * width:-width] != block or len(set(block)) == 1:
                continue
            key = min(item[0] for item in block)
            if not error:
                warn("cycle", key, f"最近 {width} 个工具调用及结果反复出现，请换一种调查方法。")
            return recent[-3 * width:] == block * 3
        return False

    def _finalize(self, state: LoopState, baseline: dict) -> Result:
        sid = state.sid
        status, answer = state.status, state.answer
        current = self.workspace.snapshot(use_cache=False, tracked=state.tracked)
        # 忽略文件在初始快照中不可见，首次写入前的摘要才是其比较基准。
        baseline = {**state.tracked, **baseline}
        changes = sorted(p for p in baseline.keys() | current.keys() if baseline.get(p) != current.get(p))
        # 会话累计差异用于验证。自动记忆仅采信本轮文件工具写入且仍与磁盘一致的结果。
        state.writes = {path: (before, after) for path, (before, after) in state.writes.items()
                        if before != after and current.get(path) == after}
        check = self.store.latest_verification(sid)
        verification = "not_run"
        if check:
            verification = "passed" if check["passed"] else "failed"
            if check.get("stale") or check["files"] != current:
                verification = "stale"
        if status == "completed" and changes:
            status = "verified" if verification == "passed" else "unverified"
        self._save_snapshot(sid, "checkpoint", current)
        self.store.append(sid, "result", {"status": status, "answer": answer, "verification": verification,
            "changed_files": changes, "agent_changed_files": sorted(state.writes)})
        self.store.status(sid, status)
        return Result(sid, status, answer, verification, changes, self.store.usage(sid))
