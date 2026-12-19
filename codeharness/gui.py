"""Loopback-only workbench. Replays project saved events without invoking tools."""
from contextlib import closing
from difflib import unified_diff
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
from urllib.parse import urlsplit, parse_qs

from .memory import memory_items
from .runtime import analysis_command
from .store import Store


def sessions(db, workspace):
    rows = []
    local = {}
    # 利用 (session_id, kind, id) 索引各取一条，避免每个会话单独往返三次。
    for record in db.db.execute("""
        SELECT s.*,
          (SELECT data FROM events WHERE session_id=s.id AND kind='branch_origin' ORDER BY id LIMIT 1) AS origin,
          (SELECT data FROM events WHERE session_id=s.id AND kind='gui_meta' ORDER BY id DESC LIMIT 1) AS meta,
          (SELECT json_extract(data,'$.content') FROM events WHERE session_id=s.id AND kind='message'
           AND json_extract(data,'$.role')='user' ORDER BY id LIMIT 1) AS first_message
        FROM sessions s ORDER BY updated_at DESC, created_at DESC
    """):
        row = dict(record)
        origin = json.loads(row.pop("origin") or "{}")
        meta = json.loads(row.pop("meta") or "{}")
        first = row.pop("first_message")
        title = meta.get("title") or origin.get("label") or first or "未命名会话"
        path = row["workspace"]
        if path not in local:
            local[path] = Path(path).resolve() == workspace
        rows.append({**row, "title": title.strip().split("\n")[0][:90], "archived": meta.get("archived", False),
                     "origin": origin.get("from_session"), "local": local[path]})
    return rows


def edit_diff(args):
    if "patch" in args:
        return str(args["patch"])
    if "old_text" in args and "new_text" in args:
        return "\n".join(unified_diff(str(args["old_text"]).splitlines(), str(args["new_text"]).splitlines(),
                                      fromfile="修改前", tofile="修改后", lineterm=""))
    return ""


def collaboration(db, root):
    """按事件所属会话统计，避免把根会话的共享预算重复计入子任务。"""
    return [dict(row) for row in db.db.execute("""
        SELECT s.id, s.parent_id, s.status, s.root_id<>? AS inherited,
            (SELECT substr(json_extract(data,'$.content'),1,120) FROM events
             WHERE session_id=s.id AND kind='message' AND json_extract(data,'$.role')='user'
             ORDER BY id LIMIT 1) AS task,
            count(CASE WHEN e.kind='model_request' THEN 1 END) AS requests,
            sum(CASE WHEN e.kind='usage' THEN json_extract(e.data,'$.input_tokens')
                + json_extract(e.data,'$.output_tokens') ELSE 0 END) AS tokens,
            max(CASE WHEN e.kind='usage' THEN json_extract(e.data,'$.estimated') ELSE 0 END) AS estimated,
            count(CASE WHEN e.kind='tool_finished' THEN 1 END) AS tools,
            (SELECT json_extract(data,'$.name') FROM events WHERE session_id=s.id
             AND kind IN ('tool_started','tool_finished') ORDER BY id DESC LIMIT 1) AS last_tool
        FROM sessions s LEFT JOIN events e ON e.session_id=s.id
            AND e.kind IN ('model_request','usage','tool_finished')
        WHERE s.root_id=? OR s.id IN (
            SELECT json_extract(data,'$.session_id') FROM events WHERE session_id=? AND kind='inherited_agent'
        ) GROUP BY s.id ORDER BY s.parent_id IS NOT NULL, s.rowid
    """, (root, root, root))]


def replay(db, sid):
    """只投影可展示字段。旧会话的工具参数保存在 assistant 消息中。"""
    root = db.session(sid)["root_id"]
    kinds = ("message", "analysis", "plan", "initial_investigation", "tool_started", "tool_finished",
             "usage", "result", "model_error", "model_truncated",
             "context_compacted", "model_retry", "tool_stall_warning", "model_switch", "workspace_warning")
    steps = []
    calls = {}
    pending = {}
    report = None
    investigation = None
    for event in db.events(sid, expand=False, kinds=kinds):
        kind, data = event["kind"], event["data"]
        step = {"id": event["id"], "time": event["time"], "kind": kind}
        if kind in ("analysis", "plan"):
            report = data
            continue
        if kind == "initial_investigation":
            investigation = data
            continue
        if kind == "message":
            role = data.get("role")
            if investigation and role == "user" and data.get("content", "").startswith("[只读子任务结果，"):
                step.update(kind="tool_finished", name="delegate", child=investigation["session_id"],
                            ok=investigation["status"] == "completed", path="指定的只读调查",
                            details=data["content"].partition("\n")[2])
                steps.append(step)
                investigation = None
                continue
            investigation = None
            for call in data.get("tool_calls", []):
                raw = call["function"].get("arguments")
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args = {}
                calls[call["id"]] = args if isinstance(args, dict) else {}
            if role not in ("assistant", "user") or data.get("tool_calls"):
                continue
            step.update(kind=role, text=data.get("content") or "")
            if role == "assistant" and report:
                step["analysis"] = report
            report = None
        elif kind == "tool_started":
            pending[data["call_id"]] = len(steps)
            step.update(name=data["name"], path=calls.get(data["call_id"], {}).get("path", ""))
        elif kind == "tool_finished":
            cid, name, result = data["call_id"], data["name"], data["result"]
            args = calls.get(cid, {})
            out = result.get("output")
            info = out if isinstance(out, dict) else {}
            path = args.get("path") or info.get("path") or ""
            detail = result.get("error") or result.get("preview") or info.get("output") or info.get("content")
            if not isinstance(detail, str):
                detail = json.dumps(out, ensure_ascii=False, indent=2)
            step.update(name=name, path=path, ok=result.get("ok", False), duration=data.get("duration_ms"),
                        details=detail[:16000], truncated=bool(result.get("truncated") or len(detail) > 16000))
            if name == "run_tests":
                test = result.get("verification") or info
                step.update(passed=bool(test.get("passed")), stale=bool(test.get("stale")), command=info.get("command"))
            if name == "delegate":
                step.update(child=info.get("session_id"), details=info.get("summary", step["details"]))
            if step["ok"] and name in ("edit_file", "apply_patch", "write_file"):
                step["diff"] = edit_diff(args)[:30000]
                step["files"] = info.get("changed_files") or info.get("files") or ([path] if path else [])
            if cid in pending:
                steps[pending.pop(cid)] = None
        elif kind == "usage":
            step.update(input=data.get("input_tokens", 0), output=data.get("output_tokens", 0),
                        duration=data.get("duration_ms"), estimated=bool(data.get("estimated")))
        elif kind == "result":
            step.update(status=data["status"], verification=data["verification"], files=data["changed_files"])
            if not steps or not steps[-1] or steps[-1].get("text") != data["answer"]:
                step["text"] = data["answer"]
        elif kind == "context_compacted":
            step["text"] = f"{data.get('original_messages', '?')} → {data.get('sent_messages', '?')} 条消息"
        else:
            step["text"] = str(data.get("error") or data.get("message") or data.get("name") or "")
        steps.append(step)
    return {"steps": [s for s in steps if s], "usage": db.usage(sid), "id": sid,
            "agents": collaboration(db, root)}


def manage_memory(mem, sid, body):
    action, scope = body.get("action", "list"), body.get("scope")
    if action != "list":
        if scope not in ("pin", "short", "long") or (scope == "pin" and not sid):
            raise ValueError("请选择有效的记忆层级，会话置顶需要先建立会话。")
        if action == "save":
            content = body["content"].strip()
            if scope == "pin":
                mem.pin(sid, content)
            elif scope == "short":
                mem.save_short(content, source_session=sid, ttl_days=int(body.get("ttl", 7)))
            else:
                mem.save_long(body.get("category", "project"), body["title"], content)
        elif action == "remove":
            item = body["item"]
            removed = (mem.unpin(sid, int(item)) if scope == "pin" else
                       mem.delete_short(item) if scope == "short" else mem.delete_long(item))
            if not removed:
                raise ValueError("记忆不存在或已移除。")
        else:
            raise ValueError("不支持的记忆操作。")
    return memory_items(mem, sid, body.get("query", ""))


class Workbench:
    def __init__(self, workspace, database, model, policy, limits, make_agent, *, enable_memory=False,
                 plugin_center=None, enable_delegate=True):
        self.workspace = workspace.resolve()
        self.key = str(self.workspace)
        self.database = database
        self.make_agent = make_agent
        self.center = plugin_center
        self.config = {"workspace": str(workspace), "project": workspace.name, "model": model,
                       "write": policy.allow_write, "execute": policy.allow_exec, "memory": enable_memory,
                       "delegate": bool(model and enable_delegate),
                       "max_tokens": limits.max_tokens, "max_requests": limits.max_requests}
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.job = {"running": False}
        self.worker = None
        self._lease = None
        with closing(Store(database)) as db, db.db:
            db.db.execute("""CREATE TABLE IF NOT EXISTS gui_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
                position INTEGER NOT NULL, task TEXT NOT NULL, investigation TEXT NOT NULL)""")
            db.db.execute("""CREATE TABLE IF NOT EXISTS gui_dispatch (
                workspace TEXT PRIMARY KEY, paused INTEGER DEFAULT 0, claimed INTEGER,
                task TEXT, sid TEXT, stopping INTEGER DEFAULT 0)""")
            db.db.execute("BEGIN IMMEDIATE")
            db.db.execute("INSERT OR IGNORE INTO gui_dispatch(workspace) VALUES (?)", (self.key,))
            self._recover(db, startup=True)

    def _dispatch(self, db):
        return db.db.execute("SELECT * FROM gui_dispatch WHERE workspace=?", (self.key,)).fetchone()

    @property
    def paused(self):
        with closing(Store(self.database)) as db:
            return bool(self._dispatch(db)["paused"])

    def _workspace_lock(self):
        # 独立的 SQLite 写锁不阻塞会话事件，进程退出时由系统释放。
        directory = self.workspace / ".codeharness"
        directory.mkdir(exist_ok=True)
        lock = sqlite3.connect(directory / "gui-run.sqlite3", timeout=0, check_same_thread=False)
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            lock.close()
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                return None
            raise
        return lock

    def _recover(self, db, *, startup=False):
        row = self._dispatch(db)
        if not row["task"]:
            if startup and self._pending(db):
                db.db.execute("UPDATE gui_dispatch SET paused=1 WHERE workspace=?", (self.key,))
            return
        lock = self._workspace_lock()
        if lock is None:
            return
        with closing(lock):
            # 持有工作区锁意味着旧进程已退出。仅恢复尚未建立主会话的排队项。
            if row["sid"]:
                db.interrupt_running(row["sid"])
            db.db.execute("""UPDATE gui_dispatch SET paused=1, claimed=NULL, task=NULL, sid=NULL, stopping=0
                             WHERE workspace=?""", (self.key,))

    def _pending(self, db):
        return [dict(row) for row in db.db.execute(
            """SELECT id,position,task,investigation FROM gui_queue WHERE workspace=?
               AND id IS NOT (SELECT claimed FROM gui_dispatch WHERE workspace=?) ORDER BY position""",
            (self.key, self.key))]

    def state(self):
        with self.lock, closing(Store(self.database)) as db:
            info = self._dispatch(db)
            job = self.job.copy()
            if info["task"] and not job["running"]:
                with db.db:
                    db.db.execute("BEGIN IMMEDIATE")
                    self._recover(db)
                    info = self._dispatch(db)
                if info["task"]:
                    job = {"running": True, "task": info["task"], "id": info["sid"], "text": ""}
            if job["running"]:
                job["stopping"] = bool(info["stopping"])
            return {**self.config, "sessions": sessions(db, self.workspace), "job": job,
                    "queue": self._pending(db), "paused": bool(info["paused"]),
                    "memory": self.center.enabled("memory") if self.center else self.config["memory"],
                    "disabled": sorted(self.center.disabled) if self.center else []}

    def _validate(self, text, investigation):
        if text and text.split(None, 1)[0].lower() in {"/context", "/compact", "/memory", "/pin", "/remember"}:
            raise ValueError("请使用上下文或项目记忆面板。")
        command = analysis_command(text)
        if self.center and command in self.center.disabled:
            raise ValueError("插件已停用，请在插件中心重新启用。")
        if not text or (not self.config["model"] and command not in {"impact", "test", "plan", "mcp"}):
            raise ValueError("请配置模型并填写任务")
        if investigation and (not self.config["delegate"] or text.startswith("/")):
            raise ValueError("只读调查需要可委派的模型，且主任务不能是插件命令。")

    def _schedule(self, db, *, sid=None, text=None):
        if self.job["running"]:
            return
        item = None
        with db.db:
            db.db.execute("BEGIN IMMEDIATE")
            info = self._dispatch(db)
            if text is None:
                if info["task"] or info["paused"] or not (pending := self._pending(db)):
                    return
                item = pending[0]
                text = item["task"]
                try:
                    self._validate(text, item["investigation"])
                except ValueError as exc:
                    db.db.execute("UPDATE gui_dispatch SET paused=1 WHERE workspace=?", (self.key,))
                    self.job["error"] = str(exc)
                    return
            lease = self._workspace_lock()
            if lease is None:
                if not item:
                    raise ValueError("另一个工作台正在执行任务")
                db.db.execute("UPDATE gui_dispatch SET paused=1 WHERE workspace=?", (self.key,))
                return
            db.db.execute("UPDATE gui_dispatch SET claimed=?,task=?,sid=?,stopping=0 WHERE workspace=?",
                          (item["id"] if item else None, text[:120], sid, self.key))
        self._lease = lease
        try:
            self._start(sid, text, item["investigation"] if item else "")
        except Exception:
            self.job.update(running=False, status="error")
            self._release(db, failed=True)
            raise ValueError("工作线程启动失败，队列已暂停。") from None

    def _release(self, db, failed):
        with db.db, closing(self._lease):
            self._lease = None
            db.db.execute("BEGIN IMMEDIATE")
            if failed and self.job["id"]:
                db.interrupt_running(self.job["id"])
            db.db.execute("""UPDATE gui_dispatch SET claimed=NULL, task=NULL, sid=NULL, stopping=0,
                paused=paused OR ((? OR stopping) AND EXISTS(SELECT 1 FROM gui_queue WHERE workspace=?))
                WHERE workspace=?""", (failed, self.key, self.key))

    def _queue_action(self, db, body):
        action = body.get("action")
        if action in {"pause", "resume"}:
            with db.db:
                db.db.execute("UPDATE gui_dispatch SET paused=? WHERE workspace=?", (action == "pause", self.key))
        elif action == "add":
            task = body["text"].strip()
            investigation = body.get("investigation", "").strip()
            self._validate(task, investigation)
            with db.db:
                db.db.execute("""INSERT INTO gui_queue(workspace,position,task,investigation)
                    SELECT ?,coalesce(max(position),0)+1,?,? FROM gui_queue WHERE workspace=?""",
                    (self.key, task, investigation, self.key))
        elif action in {"up", "down", "cancel"}:
            with db.db:
                db.db.execute("BEGIN IMMEDIATE")
                items = self._pending(db)
                index = next((i for i, t in enumerate(items) if t["id"] == body.get("key")), None)
                if index is None:
                    raise ValueError("任务已出队，请刷新后查看。")
                item = items[index]
                if action == "cancel":
                    db.db.execute("DELETE FROM gui_queue WHERE id=?", (item["id"],))
                else:
                    target = index + (1 if action == "down" else -1)
                    if not 0 <= target < len(items):
                        raise ValueError("无法继续移动任务。")
                    other = items[target]
                    db.db.executemany("UPDATE gui_queue SET position=? WHERE id=?",
                                      [(other["position"], item["id"]), (item["position"], other["id"])])
        else:
            raise ValueError("未知队列操作")
        self._schedule(db)
        return {}

    def _start(self, sid, text, investigation=""):
        self.stop.clear()
        self.job = {"running": True, "id": sid, "text": "", "stopping": False, "task": text[:120]}
        self.worker = threading.Thread(target=self._run, args=(sid, text, investigation))
        self.worker.start()

    def _run(self, sid, text, investigation):
        def observe(kind, data):
            with self.lock:
                if kind == "session" and not data["readonly"]:
                    # 主会话就绪后才出队，随后即使中断也不得自动重放。
                    with db.db:
                        db.db.execute("""DELETE FROM gui_queue WHERE workspace=? AND id=(
                            SELECT claimed FROM gui_dispatch WHERE workspace=?)""", (self.key, self.key))
                        db.db.execute("UPDATE gui_dispatch SET claimed=NULL,sid=? WHERE workspace=?",
                                      (data["id"], self.key))
                    self.job["id"] = data["id"]
                if kind == "tool" and data["session_id"] == self.job["id"]:
                    self.job["text"] = ""

        def delta(kind, chunk):
            if kind == "text":
                with self.lock:
                    self.job["text"] += chunk

        try:
            with closing(Store(self.database)) as db:
                with closing(self.make_agent(db, sid, observe=observe, on_delta=delta,
                                             cancelled=lambda: self.stop.is_set() or self._dispatch(db)["stopping"])) as agent:
                    result = agent.run(text, session_id=sid, initial_investigation=investigation or None)
                    with self.lock:
                        self.job["status"] = result.status
        except Exception as exc:
            with self.lock:
                self.job.update(status="error", error=f"任务失败（{type(exc).__name__}）")
        finally:
            with self.lock, closing(Store(self.database)) as db:
                self.job.update(running=False, text="")
                failed = self.stop.is_set() or self.job.get("status") not in {"completed", "verified"}
                self._release(db, failed)
                if not failed:
                    self._schedule(db)

    def action(self, path, body):
        sid = body.get("id") or None
        with self.lock, closing(Store(self.database)) as db:
            if path == "/api/queue":
                return self._queue_action(db, body)
            if path == "/api/stop":
                with db.db:
                    if not db.db.execute("""UPDATE gui_dispatch SET stopping=1 WHERE workspace=?
                            AND task IS NOT NULL AND sid IS ?""", (self.key, sid)).rowcount:
                        raise ValueError("任务已经结束或会话已切换")
                if self.job["running"]:
                    self.stop.set()
                    self.job["stopping"] = True
                return {}
            if self.job["running"] or self._dispatch(db)["task"]:
                raise ValueError("当前有任务运行中，请等待结束或停止任务")
            if path == "/api/plugins":
                if not self.center:
                    raise ValueError("插件中心不可用。")
                return self.center.change(db, body)
            row = db.session(sid) if sid else None
            if row and row["parent_id"]:
                raise ValueError("只读子任务仅支持回放")
            if path == "/api/meta" and row:
                meta = db.latest_data(sid, "gui_meta") or {}
                if "title" in body:
                    title = body["title"].strip()
                    if not title or len(title) > 90:
                        raise ValueError("标题长度应为 1 到 90 个字符")
                    meta["title"] = title
                if "archived" in body:
                    meta["archived"] = bool(body["archived"])
                db.append(sid, "gui_meta", meta)
                return {"id": sid}
            if row and Path(row["workspace"]).resolve() != self.workspace:
                raise ValueError("该会话属于其他工作区，仅可查看")
            if path in {"/api/context", "/api/compact", "/api/memory"}:
                if self.center and not self.center.enabled("memory" if path == "/api/memory" else "context"):
                    raise ValueError("插件已停用，请在插件中心检查启用状态和启动权限。")
                if row and (row["status"] == "running" or (db.latest_data(sid, "gui_meta") or {}).get("archived")):
                    raise ValueError("请先恢复会话再进行管理。")
                with closing(self.make_agent(db, sid)) as agent:
                    if path == "/api/memory":
                        if not self.config["memory"]:
                            raise ValueError("请使用 --enable-memory 启动工作台。")
                        return manage_memory(agent.memory_store(), sid, body)
                    if path == "/api/compact":
                        if not sid:
                            raise ValueError("请先建立会话。")
                        return agent.compact(sid, body.get("note", "").strip())
                    return agent.context_info(sid)
            if path == "/api/fork" and row:
                point = body.get("turn")
                if point is not None and point not in {t["event_id"] for t in db.turns(sid)}:
                    raise ValueError("只能从完整回答分叉")
                branch = db.fork(sid, point, label=body.get("title", "").strip()[:90])
                if self.config["memory"]:
                    with closing(self.make_agent(db, sid)) as agent:
                        agent.copy_session_pins(sid, branch)
                return {"id": branch}
            if path != "/api/run":
                raise ValueError("不支持此操作")
            text = body["text"].strip()
            self._validate(text, "")
            self._schedule(db, sid=sid, text=text)
            return {"started": True}


STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, mime="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'none'; object-src 'none'; img-src 'self' data:")
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        app = self.server.app
        host = f"127.0.0.1:{self.server.server_port}"
        path = urlsplit(self.path)
        if self.headers.get("Host") != host or self.headers.get("Origin", "http://" + host) != "http://" + host:
            return self.reply(403, {"error": "仅允许本机同源访问"})
        if self.command == "GET" and path.path in STATIC:
            filename, mime = STATIC[path.path]
            return self.reply(200, (Path(__file__).parent / "web" / filename).read_bytes(), mime)
        if self.headers.get("X-CodeHarness") != "1":
            return self.reply(403, {"error": "缺少工作台请求头"})
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 128000 or self.headers.get_content_type() != "application/json":
                    raise ValueError("请求格式或大小不正确")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict) or not all(isinstance(v, (str, int, type(None))) for v in body.values()):
                    raise ValueError("无效参数")
                data = app.action(path.path, body)
            elif path.path == "/api/state":
                data = app.state()
            elif path.path == "/api/session":
                sid = parse_qs(path.query)["id"][0]
                with closing(Store(app.database)) as db:
                    data = replay(db, sid)
            else:
                return self.reply(404, {"error": "不存在的地址"})
            return self.reply(200, data)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return self.reply(400, {"error": str(exc) if isinstance(exc, ValueError) else "无效请求参数"})

    do_GET = do_POST = handle_request


def serve(app, port):
    if not 0 <= port <= 65535:
        raise ValueError("端口应在 0 到 65535 之间")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.app = app
        print(f"CodeHarness 工作台 http://127.0.0.1:{server.server_port}/  按 Ctrl+C 退出", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            with app.lock:
                app.action("/api/queue", {"action": "pause"})
                app.stop.set()
            if app.worker:
                app.worker.join()
    return 0
