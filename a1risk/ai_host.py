"""A single per-profile desktop endpoint. All GUI actions run on the Qt thread."""
from dataclasses import dataclass
import json
import re
import secrets
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QPlainTextEdit, QPushButton,
                               QSplitter, QVBoxLayout)
from . import ai_devices, ai_plugins, ai_records, ai_updates, updates
from .ai_protocol import MAX_CALL, MAX_REPLY, catalog_changed, encode, endpoint, validate

LABELS = {"read": "查询", "write": "操作", "confirm": "人工确认"}
PAGES = ("results", "predict", "fleet", "history", "calibration", "plugins", "upgrade",
         "vision", "contribution", "data", "ai")


def config(root):
    args = [] if getattr(sys, "frozen", False) else [str(Path(__file__).resolve().parents[1] / "desktop_entry.py")]
    return {"mcpServers": {"a1-suite": {"command": sys.executable, "args": args + ["--data", str(root), "--mcp"]}}}


def tool(name, description, mode="read", **properties):
    return dict(name=name, description=description, mode=mode, inputSchema={
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False})


def app_tools():
    key = {"type": "string", "maxLength": 80, "minLength": 1}
    return [
        tool("app.status", "查询桌面版本、窗口是否可见或已最小化、忙碌状态和工具数量。"),
        tool("app.request_status", "查询确认或后台请求结果。确认须在套件内完成，勿重复提交。", request_id=key),
        tool("app.open", "手动显示结果、预测、多机、历史、校准、插件、升级、视觉、贡献、数据目录或接口。"
             "AI 后台升级直接用 app.upgrade 传 ZIP 路径，无需打开窗口。",
             "write", page={"type": "string", "enum": list(PAGES)}),
        tool("plugins.list", "查询本机插件、版本、启用状态及接口加载情况。"),
        tool("plugins.catalog", "列出套件内置目录中的随附和在线插件。"),
        tool("plugins.open", "打开已启用插件。", "write", plugin_id=key),
    ]


@dataclass
class Binding:
    spec: dict
    handler: object
    source: str = "套件"
    digest: str = ""

    def public(self):
        mode = self.spec["mode"]
        note = " 需本机人工批准，用 app.request_status 查询。" if mode == "confirm" else ""
        return {"name": self.spec["name"], "description": self.spec["description"] + note,
                "inputSchema": self.spec["inputSchema"],
                "annotations": {"readOnlyHint": mode == "read" and not self.spec.get("ui"),
                                "destructiveHint": mode == "confirm" or bool(self.spec.get("external"))}}


def safe_call(fn):
    try:
        result = fn()
        if result is None:
            return {"status": "no_result"}
        if len(encode(result)) > MAX_REPLY - 1024:
            return {"error": "response_too_large"}
        return result
    except (Exception, SystemExit) as err:
        msg = "操作未完成，请在套件内核对状态。"
        if type(err) is ValueError and re.fullmatch(r"[\u4e00-\u9fff，。、（）！；： ]{1,150}", str(err)):
            msg = str(err)
        return {"error": "operation_failed", "message": msg}


class Work(QRunnable):
    def __init__(self, host, key, fn):
        super().__init__()
        self.host, self.key, self.fn = host, key, fn

    def run(self):
        self.host.finished.emit(self.key, safe_call(self.fn))


class PluginWork(Work):
    def run(self):
        # Keep verified package bytes in process, never serialise them to the client.
        try:
            prepared = self.fn()
        except (Exception, SystemExit):
            prepared = {"error": "package_verification_failed"}
        self.host.finished.emit(self.key, prepared)


class Host(QObject):
    finished = Signal(str, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.root = getattr(window, "app_root", window.root)
        self.disabled = self.root / ".ai-disabled"
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self.accept)
        self.finished.connect(self.complete)
        self.sockets = set()
        self.jobs = {}
        self.prompts = {}
        self.waiters = {}
        self.packages = {}
        self.dialog = None
        self.base = {}
        self.cache = {}
        self.errors = set()
        for specs, fn in ((app_tools(), self.app_call), (ai_devices.ai_tools(), ai_devices.ai_call),
                          (ai_records.ai_tools(), ai_records.ai_call), (ai_plugins.ai_tools(), ai_plugins.ai_call),
                          (ai_updates.ai_tools(), ai_updates.ai_call)):
            for spec in specs:
                if spec["name"] in self.base:
                    raise ValueError("套件工具重名")
                self.base[spec["name"]] = Binding(spec, fn)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.expire)
        self.timer.start(5000)
        if not self.disabled.exists():
            self.start()

    def start(self):
        if not self.server.isListening() and self.server.listen(endpoint(self.root)):
            self.catalog_changed()

    def catalog_changed(self):
        if self.server.isListening():
            catalog_changed(self.root)

    def stop(self):
        self.server.close()
        self.jobs.clear()
        self.waiters.clear()
        self.packages.clear()
        for dialog in list(self.prompts.values()):
            dialog.reject()
        for sock in list(self.sockets):
            sock.abort()

    def accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            if len(self.sockets) >= 16:
                sock.abort()
                sock.deleteLater()
                continue
            self.sockets.add(sock)
            sock.setReadBufferSize(MAX_CALL + 1)
            sock.disconnected.connect(lambda s=sock: self.drop(s))
            sock.readyRead.connect(lambda s=sock: self.receive(s))
            QTimer.singleShot(15000, sock, sock.abort)
            self.receive(sock)

    def drop(self, sock):
        self.sockets.discard(sock)
        sock.deleteLater()

    def respond(self, sock, result):
        if sock not in self.sockets or sock.state() != QLocalSocket.ConnectedState:
            return
        data = encode(result)
        sock.write(data if len(data) <= MAX_REPLY else encode({"error": "response_too_large"}))
        sock.disconnectFromServer()

    def receive(self, sock):
        if sock not in self.sockets or sock.property("handled"):
            return
        if sock.bytesAvailable() > MAX_CALL:
            sock.abort()
            return
        if not sock.canReadLine():
            return
        sock.setProperty("handled", True)
        try:
            req = json.loads(bytes(sock.readLine()))
            result = self.dispatch(req, sock)
        except (Exception, SystemExit):
            result = {"error": "invalid_request"}
        if result is not None:
            self.respond(sock, result)

    def bindings(self):
        ext = self.window.extensions
        tools = self.base.copy()
        self.errors.clear()
        for key, (meta, enabled, digest) in list(ext.entries.items()):
            if not enabled or meta.get("api") != 2:
                continue
            try:
                pkg, on = ext.registry.read(key)
                if not on or pkg.digest != digest or "ai_tools" not in pkg.sources["__init__"]:
                    continue
                if digest not in self.cache:
                    mod = pkg.module()
                    specs = mod.ai_tools(key)
                    encode(specs)
                    self.cache[digest] = [Binding(spec, mod.ai_call, key, digest) for spec in specs]
                extra = {}
                for item in self.cache[digest]:
                    spec = item.spec
                    name = spec["name"]
                    if (name in tools or name in extra or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name)
                            or name.split(".")[0] in {n.split(".")[0] for n in self.base}
                            or spec["mode"] not in LABELS or spec["inputSchema"]["type"] != "object"
                            or not isinstance(spec["description"], str)):
                        raise ValueError()
                    extra[name] = item
                tools.update(extra)
            except (Exception, SystemExit):
                self.errors.add(key)
        return tools

    def app_call(self, w, name, args):
        ext = w.extensions
        key = args.get("plugin_id")
        if name == "app.status":
            return {"version": updates.version_of(), "tool_count": len(self.bindings()),
                    "visible": w.isVisible(), "minimized": ai_updates.minimized(w),
                    "busy": bool(w.busy), "active_plugin": ext.active}
        if name == "app.open":
            w.restore()
            {"results": lambda: w.switch(False), "predict": lambda: w.switch(True), "fleet": w.show_fleet,
             "history": w.show_history, "calibration": w.show_calibration, "plugins": ext.manage,
             "vision": w.vision_settings, "contribution": w.github, "upgrade": w.upgrade_dialog,
             "data": w.open_root, "ai": self.show}[args["page"]]()
            return {"status": "opened"}
        if name == "plugins.list":
            self.bindings()  # Refresh per-plugin interface errors for the requested report.
            return {"plugins": [{"plugin_id": k, "name": m["name"], "version": m.get("version"),
                                  "enabled": on, "api_error": k in self.errors}
                                 for k, (m, on, _) in ext.entries.items()]}
        if name == "plugins.catalog":
            from .plugin_catalog import catalog
            return {"plugins": [dict(e.manifest, bundled=bool(e.bundled), sha256=e.digest) for e in catalog()]}
        if name != "plugins.open" or key not in ext.entries:
            return {"error": "plugin_not_found"}
        w.restore()
        ok = ext.available(key) and ext.launch(key)
        return {"status": "completed" if ok else "not_applied"}

    def dispatch(self, req, sock=None):
        if not isinstance(req, dict) or self.window.exiting:
            return {"error": "desktop_unavailable"}
        if req == {"method": "tools/list"}:
            return {"tools": [b.public() for b in self.bindings().values()]}
        name = req.get("name")
        args = req.get("arguments", {})
        if not isinstance(name, str) or req.keys() - {"name", "arguments"}:
            return {"error": "invalid_request"}
        if name == "app.request_status":
            self.expire()
            if isinstance(args, dict) and set(args) == {"request_id"} and isinstance(args["request_id"], str):
                item = self.jobs.get(args["request_id"])
                if item:
                    return item[1]
                receipt = ai_updates.last(self.root, args["request_id"])
                if receipt:
                    return receipt
            return {"error": "unknown_request"}
        # Built-in maintenance must not import a third-party plugin merely to disable it.
        b = self.base.get(name) or self.bindings().get(name)
        if b is None:
            return {"error": "unknown_tool"}
        spec = b.spec
        try:
            validate(args, spec["inputSchema"])
        except (ValueError, OverflowError):
            return {"error": "invalid_arguments", "message": "请核对 tools/list 中的必填字段、类型与范围。"}
        mode = spec["mode"]
        if (getattr(self.window, "switching_printer", None) and name != "devices.list"
                and (name == "app.open" or b.handler in (ai_devices.ai_call, ai_records.ai_call))):
            return {"error": "printer_switch_in_progress"}
        if (mode != "read" or spec.get("ui")) and getattr(self.window, "_background_update", None):
            return {"error": "update_in_progress"}
        if (mode != "read" or spec.get("ui")) and (QApplication.activeModalWidget() or self.prompts):
            return {"error": "awaiting_user"}
        if mode == "confirm" or spec.get("worker") or name in ("app.open", "plugins.open"):
            self.expire()
            if len(self.jobs) >= 128 or sum(j["status"] == "running" for _, j in self.jobs.values()) >= 8:
                return {"error": "busy"}
            key = secrets.token_hex(16)
            state = "confirmation_required" if mode == "confirm" else "running"
            result = {"request_id": key, "status": state, "name": name}
            self.jobs[key] = (time.monotonic(), result)
            if mode == "confirm":
                self.prompt(key, b, args)
            else:
                self.execute(key, b, args)
                if sock is not None and spec.get("worker"):
                    self.waiters[key] = sock
                    QTimer.singleShot(1500, self, lambda: self.release(key))
                    return None
            return result
        return safe_call(lambda: self.invoke(b, args))

    def invoke(self, b, args):
        name = b.spec["name"]
        if not b.digest:
            return b.handler(self.window, name, args)
        ext = self.window.extensions
        if b.spec.get("ui"):
            self.window.restore()
        if not ext.launch(b.source, background=not b.spec.get("ui")) or b.source not in ext.opened:
            return {"error": "plugin_unavailable"}
        if ext.entries[b.source][2] != b.digest:
            return {"error": "plugin_changed"}
        return b.handler(ext.opened[b.source], name, args)

    def execute(self, key, b, args):
        if key not in self.jobs:
            return
        if b.spec["name"] in ("plugins.install", "plugins.install_catalog"):
            name = b.spec["name"]
            self.packages[key] = (name, args)
            QThreadPool.globalInstance().start(PluginWork(self, key, lambda: ai_plugins.prepare(name, args)))
        elif b.spec.get("worker"):
            # Capture the library on acceptance, before a queued worker can be retargeted.
            if b.handler in (ai_records.ai_call, ai_devices.ai_call):
                device = SimpleNamespace(root=self.window.root)
                worker = Work(self, key, lambda: b.handler(device, b.spec["name"], args))
            else:
                worker = Work(self, key, lambda: self.invoke(b, args))
            QThreadPool.globalInstance().start(worker)
        else:
            def run():
                if key not in self.jobs:
                    return
                if b.digest and self.bindings().get(b.spec["name"]) != b:
                    self.complete(key, {"error": "plugin_changed"})
                    return
                self.complete(key, safe_call(lambda: self.invoke(b, args)))
            QTimer.singleShot(0, self, run)

    def complete(self, key, result):
        if key not in self.jobs:
            return
        item = self.jobs[key][1]
        if key in self.packages:
            name, args = self.packages.pop(key)
            prepared = result
            if getattr(self.window, "_background_update", None):
                result = {"error": "update_in_progress"}
            elif self.window.exiting or QApplication.activeModalWidget() or self.prompts:
                result = {"error": "desktop_busy"}
            elif isinstance(prepared, dict) and "error" in prepared:
                result = prepared
            else:
                result = safe_call(lambda: ai_plugins.finish(self.window, name, args, prepared))
        failed = isinstance(result, dict) and ("error" in result or result.get("status") == "failed")
        self.jobs[key] = (time.monotonic(), {**item, "status": "failed" if failed else "completed", "result": result})
        if key in self.waiters:
            self.respond(self.waiters.pop(key), result)
            del self.jobs[key]
        if item["name"].startswith(("records.", "calibration.", "vision.")) and item["name"] in self.base:
            if self.base[item["name"]].spec["mode"] != "read" and not self.window.exiting:
                self.window.refresh()

    def release(self, key):
        if key in self.waiters and key in self.jobs:
            self.respond(self.waiters.pop(key), self.jobs[key][1])

    def expire(self):
        now = time.monotonic()
        for key, (start, item) in list(self.jobs.items()):
            if item["status"] == "confirmation_required" and now - start >= 120:
                self.jobs[key] = (now, {**item, "status": "expired"})
                if key in self.prompts:
                    self.prompts[key].reject()
            elif item["status"] != "running" and now - start >= 600:
                del self.jobs[key]

    def same_plugin(self, plugin, binding):
        ext = self.window.extensions
        try:
            if binding is None:
                return plugin not in ext.registry.keys()
            pkg, on = ext.registry.read(plugin)
            return ext.entries.get(plugin) == binding and pkg.digest == binding[2] and on == binding[1]
        except (OSError, ValueError, KeyError):
            return False

    def prompt(self, key, b, args):
        dlg = QDialog(self.window)
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.setWindowTitle("AI 请求  ·  仅本次有效")
        dlg.resize(580, 400)
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("请核对操作和所有参数。两分钟内未批准会自动取消。"))
        text = QPlainTextEdit()
        text.setReadOnly(True)
        ext = self.window.extensions
        plugin = args.get("plugin_id") if b.spec["name"].startswith("plugins.") else None
        binding = ext.entries.get(plugin) if plugin else None
        data = f"{b.source}    {b.spec['name']}\n{b.spec['description']}\n\n"
        if binding:
            data += f"{binding[0]['name']}    {binding[0].get('version', '')}\n{binding[2]}\n\n"
        text.setPlainText(data + json.dumps(args, indent=2, ensure_ascii=False))
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        yes = buttons.addButton("允许本次操作", QDialogButtonBox.AcceptRole)
        yes.setAutoDefault(False)
        buttons.button(QDialogButtonBox.Cancel).setDefault(True)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        self.prompts[key] = dlg

        def finish(ok):
            self.prompts.pop(key, None)
            if key not in self.jobs:
                return
            start, item = self.jobs[key]
            if item["status"] != "confirmation_required":
                return
            state = "rejected"
            if time.monotonic() - start >= 120:
                state = "expired"
            elif ok and not self.window.exiting and self.server.isListening():
                state = "plugin_changed"
                if self.bindings().get(b.spec["name"]) == b:
                    if not plugin or self.same_plugin(plugin, binding):
                        state = "running"
            self.jobs[key] = (time.monotonic(), {**item, "status": state})
            if state == "running":
                self.execute(key, b, args)

        dlg.finished.connect(finish)
        self.window.restore()
        dlg.open()

    def show(self):
        if self.dialog is None:
            self.dialog = Inspector(self)
        self.dialog.reload()
        self.dialog.show()
        self.dialog.raise_()


class Inspector(QDialog):
    def __init__(self, host):
        super().__init__(host.window)
        self.host = host
        self.setWindowTitle("AI 接口  ·  当前套件与已启用插件")
        self.resize(880, 575)
        body = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.enabled = QCheckBox("允许本机同一用户调用")
        self.enabled.clicked.connect(self.toggle)
        bar.addWidget(self.enabled)
        self.status = QLabel()
        bar.addWidget(self.status)
        bar.addStretch()
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.reload)
        bar.addWidget(refresh)
        self.copy = QPushButton("复制 MCP 配置")
        self.copy.clicked.connect(self.copy_config)
        bar.addWidget(self.copy)
        body.addLayout(bar)
        note = QLabel("只连接可信客户端。同一用户的程序能直接派单并在后台更新软件。标有「人工确认」的操作须在这里批准。")
        note.setWordWrap(True)
        body.addWidget(note)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索功能、工具名或插件")
        self.search.textChanged.connect(self.filter)
        body.addWidget(self.search)
        split = QSplitter()
        self.listing = QListWidget()
        self.listing.currentRowChanged.connect(self.select)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        split.addWidget(self.listing)
        split.addWidget(self.detail)
        split.setSizes([340, 510])
        body.addWidget(split, 1)

    def reload(self):
        self.tools = self.host.bindings()
        self.enabled.setChecked(self.host.server.isListening())
        state = "已连接本机接口" if self.enabled.isChecked() else "已关闭" if self.host.disabled.exists() else "启动失败"
        self.status.setText(f"{state}    {len(self.tools)} 项功能")
        self.filter()

    def filter(self):
        term = self.search.text().lower().strip()
        self.listing.clear()
        self.detail.clear()
        self.filtered = [b for n, b in sorted(self.tools.items())
                         if term in f"{b.source} {n} {b.spec['description']}".lower()]
        if term:
            # Put the requested operation ahead of tools that merely refer to it.
            self.filtered.sort(key=lambda b: (
                b.spec["name"].lower() != term,
                not b.spec["name"].lower().startswith(term),
                not b.spec["description"].lower().startswith(term),
            ))
        self.listing.addItems([f"{LABELS[b.spec['mode']]}    {b.spec['name']}" for b in self.filtered])
        self.listing.setCurrentRow(0)

    def select(self, row):
        if row >= 0:
            b = self.filtered[row]
            example = ""
            if b.spec["name"] == "app.upgrade":
                example = ("路径示例（同目录有校验文件）\n"
                           + json.dumps({"path": "D:/发布/套件便携版.zip"}, ensure_ascii=False)
                           + "\n\n直接调用 app.upgrade。返回 request_id 后，用 app.request_status 查询同一请求。"
                           "完成后用 app.versions 核对 current 和 next_launch。\n\n")
            self.detail.setPlainText(f"{b.source}    {LABELS[b.spec['mode']]}\n{b.spec['name']}\n\n"
                                     + b.spec["description"] + "\n\n" + example
                                     + json.dumps(b.spec["inputSchema"], indent=2, ensure_ascii=False))

    def toggle(self, enabled):
        try:
            if enabled:
                self.host.disabled.unlink(missing_ok=True)
                self.host.start()
            else:
                self.host.stop()
                self.host.disabled.touch()
            self.reload()
        except OSError:
            self.status.setText("设置保存失败，请检查目录权限。")

    def copy_config(self):
        QApplication.clipboard().setText(json.dumps(config(self.host.root), ensure_ascii=False, indent=2))
        self.status.setText("已复制当前套件和数据目录的 MCP 配置")
