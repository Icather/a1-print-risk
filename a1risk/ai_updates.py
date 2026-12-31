"""Offline updates and restarts of the portable desktop interface."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, QRunnable, QThreadPool, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication

from a1risk import updates
from a1risk.ai_records_io import local_path

RECEIPT = ".ai-desktop-update.json"
FIRST_BACKGROUND = (0, 12, 2)
FARM_SERVICE = "a1_local_farm/workspace/2"
FARM_PAGES = ("a1_print_queue", "a1_print_orders")


def ai_tools():
    when = {"type": "string", "enum": ["now", "next_launch"],
            "description": "默认 now 后台交接。next_launch 只设置下次启动版本。"}
    return [
        dict(name="app.versions", description="查看当前、下次启动、可切换的界面版本及最近一次换版结果。", mode="read",
             worker=True, inputSchema={"type": "object", "properties": {}, "additionalProperties": False}),
        dict(name="app.upgrade", description="后台升级套件。直接传入本机便携版 ZIP 绝对路径 path，默认校验后重启到新版。"
             "不弹窗、不抢前台，独立采集器继续运行。临时控制和清盘许可随重启结束。"
             "用 app.request_status 查回执，短暂离线请勿重发。",
             mode="write", external=True, inputSchema={"type": "object", "properties": {
                 "path": {"type": "string", "minLength": 1, "maxLength": 1024,
                          "description": "本机可信 Windows 便携版 .zip 完整路径。无需解压或调用 app.open。"},
                 "sha256": {"type": "string", "pattern": "^[0-9a-fA-F]{64}$",
                            "description": "可信来源给出的包摘要。有同目录 .sha256 或 .zip.sha256 时可省略。"},
                 "when": when},
                 "required": ["path"], "additionalProperties": False}),
        dict(name="app.switch_version", description="后台切换本机已经安装的界面版本。旧版请选 next_launch。"
             "不更换采集器，使用 app.request_status 查回执。", mode="write", external=True,
             inputSchema={"type": "object", "properties": {
                 "version": {"type": "string", "pattern": r"^\d{1,5}\.\d{1,5}\.\d{1,5}$"}, "when": when},
                 "required": ["version"], "additionalProperties": False}),
        dict(name="app.restart", description="后台重启当前便携版主程序和 AI 接口，恢复工作页和托盘状态。"
             "用 app.request_status 查回执，重启时短暂离线请勿重发。", mode="write", external=True,
             inputSchema={"type": "object", "properties": {}, "additionalProperties": False}),
    ]


def _write(root, data):
    with tempfile.NamedTemporaryFile("w", dir=root, encoding="utf8", delete=False) as out:
        temp = Path(out.name)
        json.dump(data, out, ensure_ascii=False)
    try:
        os.replace(temp, root / RECEIPT)
    finally:
        temp.unlink(missing_ok=True)


def _read(root):
    try:
        path = root / RECEIPT
        if path.stat().st_size > 32768:
            return {}
        state = json.loads(path.read_text(encoding="utf8"))
        if isinstance(state, dict) and isinstance(state.get("response"), dict):
            return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def last(root, key=None):
    row = _read(root).get("response", {})
    if key is not None and row.get("request_id") != key:
        return {}
    return row


def inventory(root):
    status = {"current": updates.version_of(), "portable": bool(getattr(sys, "frozen", False)),
              "last_update": last(root) or None}
    if not status["portable"]:
        return status
    home = updates.suite_home()
    installed = set()
    for path in (home, *(home / updates.VERSIONS).glob("*")):
        try:
            if path != home:
                updates.version_tuple(path.name)
            version = updates.version_of(path / updates.EXE)
            if updates.resolve_version(home, version) == path / updates.EXE:
                installed.add(version)
        except (ValueError, OSError):
            pass
    status["installed"] = [{"version": v, "background": updates.version_tuple(v) >= FIRST_BACKGROUND}
                           for v in sorted(installed, key=updates.version_tuple, reverse=True)]
    for key, role in (("next_launch", updates.UI), ("next_recorder", updates.WORKER)):
        try:
            status[key] = updates.version_of(updates.selected(home, role))
        except (ValueError, OSError):
            status[key] = None
    return status


class PackageInputError(ValueError):
    """Only our own path-independent validation messages may be returned to AI clients."""


def prepare(home, current, args):
    if "version" in args:
        target = updates.resolve_version(home, args["version"])
        # The base folder can contain user-created data, unlike independent version folders.
        if target.parent != home:
            updates.check_folder(target.parent, full=True)
        return target
    try:
        path = local_path(args["path"], extensions=(".zip",))
    except (OSError, ValueError) as exc:
        raise PackageInputError("请指定可读取的本机便携版 ZIP 绝对路径。") from exc
    expected = args.get("sha256")
    if not expected:
        # Never silently choose between conflicting sidecars.
        digests = set()
        for sidecar in (path.with_suffix(".sha256"), path.with_suffix(path.suffix + ".sha256")):
            if sidecar.is_symlink():
                raise PackageInputError("校验文件不能使用符号链接。")
            if sidecar.exists():
                if not sidecar.is_file() or not 0 < sidecar.stat().st_size <= 4096:
                    raise PackageInputError("升级包校验文件无效。")
                parts = sidecar.read_text("utf-8-sig").strip().split()
                digests.add(parts[0].lower() if parts else "")
        if not digests:
            raise PackageInputError("请传入 sha256 或在 ZIP 旁放置同名 .sha256 或 .zip.sha256 文件。")
        if len(digests) != 1:
            raise PackageInputError("同目录两个校验文件的摘要不一致。")
        expected = digests.pop()
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        raise PackageInputError("升级包摘要应为 64 位十六进制 SHA-256。")
    # Validate the exact bytes that will be installed, even if the input file is later replaced.
    with tempfile.TemporaryDirectory(dir=home) as temp:
        archive = Path(temp) / "package.zip"
        shutil.copyfile(path, archive)
        if updates.digest(archive) != expected.lower():
            raise PackageInputError("升级包与指定的 SHA-256 不符，未安装。")
        return updates.stage(archive, home, current)


def _farm_restart_block(farm):
    """A desktop restart retains durable reservations, never machine control grants."""
    send_lock = getattr(farm, "send_lock", None)
    if getattr(farm, "progress", None) or (send_lock is not None and send_lock.locked()):
        return "farm_transfer_in_progress"
    if farm.store.manual():
        return "farm_heating_active"
    for run in farm.store.active().values():
        if run.get("heating") != 0:
            return "farm_heating_active"
        # Only the local farm's persisted rows with a confirmed identity can be
        # reattached. In particular, accepted is not a printer observation.
        if not all(run.get(field) for field in ("id", "job", "marker", "sent")):
            return "farm_unconfirmed_run"
        if run.get("state") in ("finished", "failed") and run.get("ended"):
            continue
        if run.get("state") not in ("printing", "paused") or not run.get("seen"):
            return "farm_unconfirmed_run"
    return None


def farm_change_block(ext, key=None, *, desktop_restart=False):
    session = getattr(ext, "services", {}).get(FARM_SERVICE)
    if session is None:
        return "workspace_open" if key in ext.opened else None
    if session.exclusive:
        return "farm_maintenance"
    for page in session.pages.values():
        if not page.can_close():
            return "farm_work_in_progress"
        shared_running = getattr(page, "shared_running", None)
        if shared_running and shared_running():
            return "farm_sharing_active"
        sharing = getattr(page, "sharing", None)
        if sharing is not None and sharing.isVisible():
            return "farm_sharing_open"
        if getattr(page, "immersive", False):
            return "farm_fullscreen"
        monitor = getattr(page, "monitor", None)
        snapshots = getattr(getattr(page, "dashboard", None), "snaps", None)
        if (monitor is not None and monitor.isActive()) or (snapshots is not None and snapshots.isChecked()):
            return "farm_device_monitoring"
        timer = getattr(page, "save_timer", None)
        if timer is not None and timer.isActive():
            return "order_draft_pending"
        draft = getattr(page, "draft", None)
        if getattr(page, "cart", None) or (draft is not None and draft.exists()):
            return "order_draft_open"
    if key in ext.opened and session.pages.get(key) is not ext.opened[key]:
        return "workspace_open"
    farm = session.farm
    if desktop_restart and key is None:
        return _farm_restart_block(farm)
    if farm.authorized or farm.release or farm.store.active() or farm.store.manual():
        return "farm_device_session_active"
    return None


def busy_reason(w, *, desktop_restart=False):
    if w.busy or w.exiting or QApplication.activeModalWidget() or QApplication.activePopupWidget():
        return "desktop_busy"
    if any(widget.isVisible() and widget is not w and widget.parent() is not None
           and widget.windowType() in (Qt.Dialog, Qt.Tool) for widget in QApplication.topLevelWidgets()):
        return "dialog_open"
    if w.ai.prompts or any(rec["status"] == "running" and rec.get("name") != "app.versions"
                           for _, rec in w.ai.jobs.values()):
        return "request_in_progress"
    if w.recorders.pending or w.recorders.editing or w.cameras.windows:
        return "device_busy"
    ext = w.extensions
    if ext._changing or ext._closing or (ext.manager and ext.manager.pending):
        return "plugins_busy"
    for key, view in ext.opened.items():
        if not getattr(view, "can_close", lambda: True)():
            return "plugin_busy"
        if getattr(view, "shared_running", lambda: False)():
            return "sharing_active"
        if getattr(view, "immersive", False):
            return "fullscreen_active"
        if getattr(view, "cart", None):
            return "draft_open"
    try:
        return farm_change_block(ext, desktop_restart=desktop_restart) or ""
    except Exception:
        # A busy or unreadable store cannot establish a safe handoff.
        return "farm_state_unavailable"


def _native_windows():
    return os.name == "nt" and QApplication.platformName() == "windows"


def minimized(w):
    if w.isVisible() and _native_windows():
        from ctypes import windll, wintypes
        return bool(windll.user32.IsIconic(wintypes.HWND(int(w.winId()))))
    return w.isMinimized()


def layout(w, *, restarting=False):
    view = {"geometry": bytes(w.saveGeometry().toBase64()).decode("ascii"),
            "visible": w.isVisible(), "minimized": minimized(w),
            "active": w.extensions.active or "", "prediction": w.predict_tab.isChecked()}
    if getattr(w, "app_root", w.root) != w.root:
        from a1risk import desktop
        view["review_printer"] = w.root.name if desktop.profile_host(w.root) else "main"
    if restarting:
        view["opened"] = list(w.extensions.containers)
    else:
        # A background queue can hold a running reservation even when another
        # page is visible. Reopen only the farm views that were already loaded.
        view["opened"] = [key for key in FARM_PAGES if key in getattr(w.extensions, "containers", {})]
    session = getattr(w.extensions, "services", {}).get(FARM_SERVICE)
    if session is not None:
        view["closed_controls"] = len(session.farm.authorized)
    return view


def review_profile(root, state):
    """Resolve a handoff name against this library's current registry; never open an arbitrary path."""
    key = (state or {}).get("layout", {}).get("review_printer")
    if isinstance(key, str) and key:
        from a1risk import desktop
        for path in desktop.profiles(root):
            label = path.name if desktop.profile_host(path) else "main"
            if label == key and (path / "index.sqlite3").is_file():
                return path
    return root


def resume_state(root, old_pid, exe):
    if not old_pid:
        return None
    state = _read(root)
    if (state.get("parent") == old_pid and state.get("version") == updates.version_of(exe)
            and state.get("response", {}).get("phase") == "handoff" and isinstance(state.get("layout"), dict)
            and type(state.get("started")) in (float, int) and abs(time.time() - state["started"]) <= 120):
        return state
    return None


def finish_resume(root, state, ok):
    response = state["response"]
    if response["name"] == "app.restart":
        result = {"version": state["version"], "status": "restarted"} if ok else {
            "version": state["version"], "error": "restart_failed"}
    else:
        result = {"version": state["version"], "previous": state["previous"],
                  "activation": "now", "status": "active" if ok else "not_activated"}
    if ok and state.get("layout", {}).get("closed_controls"):
        result["closed_controls"] = state["layout"]["closed_controls"]
    row = dict(response, status="completed" if ok else "failed", result=result)
    row.pop("phase", None)
    _write(root, {"response": row})


def restore(w, state):
    """Restore the old page without foreground activation, including a hidden tray window."""
    view = state["layout"]
    geometry = view.get("geometry", "")
    if isinstance(geometry, str) and geometry:
        w.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii")))
    ext = w.extensions
    for key in view.get("opened", []):
        if isinstance(key, str) and ext.available(key) and ext.entries[key][0].get("api") == 2:
            ext.launch(key, background=True)
    page = view.get("active")
    if page == "@manage":
        ext.manage()
    elif isinstance(page, str) and page and ext.available(page) and ext.entries[page][0].get("api") == 2:
        if page in ext.containers or ext.launch(page, background=True):
            ext._select(page, ext.containers[page])
    elif view.get("prediction"):
        w.switch(True)
    if not view.get("visible"):
        return
    native = _native_windows()
    if native:
        import ctypes
        from ctypes import wintypes
        user = ctypes.windll.user32
        user.GetForegroundWindow.restype = wintypes.HWND
        fg = user.GetForegroundWindow()
    previous = w.testAttribute(Qt.WA_ShowWithoutActivating)
    w.setAttribute(Qt.WA_ShowWithoutActivating, True)
    try:
        if view.get("minimized"):
            if not native:
                w.showMinimized()
                return
            # Qt can report WindowMinimized while WA_ShowWithoutActivating
            # creates a normal Win32 window. Keep the first frame invisible.
            opacity = w.windowOpacity()
            w.setWindowOpacity(0)
            try:
                w.showMinimized()
                if not minimized(w):
                    user.ShowWindow(wintypes.HWND(int(w.winId())), 7)  # SW_SHOWMINNOACTIVE
            finally:
                w.setWindowOpacity(opacity)
            return
        w.show()
        if native and fg and fg != int(w.winId()):
            # Never call SetForegroundWindow. Put only our own window behind the current one.
            user.SetWindowPos(wintypes.HWND(int(w.winId())), wintypes.HWND(fg), 0, 0, 0, 0, 0x0013)
    finally:
        w.setAttribute(Qt.WA_ShowWithoutActivating, previous)


class Prepare(QRunnable):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation

    def run(self):
        op = self.operation
        try:
            if op.restarting:
                target = Path(sys.executable).resolve()
                if target.name.lower() != updates.EXE.lower() or updates.check_folder(target.parent) != op.current:
                    raise ValueError("当前便携版程序校验失败")
            else:
                target = prepare(op.home, op.current, op.args)
        except PackageInputError as exc:
            target = exc
        except (Exception, SystemExit):
            target = None
        op.prepared.emit(target)


class Update(QObject):
    prepared = Signal(object)

    def __init__(self, window, name, args):
        super().__init__(window)
        self.w, self.args = window, args
        self.root = getattr(window, "app_root", window.root)
        self.home, self.current = updates.suite_home(), updates.version_of()
        self.restarting = name == "app.restart"
        self.ticket = {"name": name, "request_id": secrets.token_hex(16)}
        self.prepared.connect(self.ready)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)

    def start(self):
        self.w._background_update = self
        response = dict(self.ticket, status="running", phase="verifying")
        try:
            _write(self.root, {"response": response})
            QThreadPool.globalInstance().start(Prepare(self))
        except Exception:
            self.release()
            return {"error": "cannot_start_update"}
        return response

    def release(self):
        self.timer.stop()
        self.w._background_update = None
        self.deleteLater()

    def finish(self, result):
        response = dict(self.ticket, status="failed" if "error" in result else "completed", result=result)
        try:
            _write(self.root, {"response": response})
        finally:
            self.release()

    def ready(self, target):
        try:
            if isinstance(target, PackageInputError):
                return self.finish({"error": "verification_failed", "message": str(target)})
            if not target:
                return self.finish({"error": "verification_failed", "message": "请核对本机包、摘要、版本及可用空间。"})
            if self.w.exiting or not self.w.ai.server.isListening():
                return self.finish({"error": "cancelled"})
            version = updates.version_of(target)
            if not self.restarting and (self.args.get("when") == "next_launch" or version == self.current):
                updates.select(self.home, updates.UI, target)
                return self.finish({"version": version, "previous": self.current,
                                    "status": "active" if version == self.current else "next_launch"})
            if not self.restarting and updates.version_tuple(version) < FIRST_BACKGROUND:
                return self.finish({"error": "use_next_launch_for_legacy", "version": version})
            self.desktop_restart = self.restarting or (
                updates.version_tuple(version) > updates.version_tuple(self.current)
            )
            reason = busy_reason(self.w, desktop_restart=self.desktop_restart)
            if reason:
                return self.finish({"error": reason, "installed": version})
            self.state = {"response": dict(self.ticket, status="running", phase="handoff"),
                          "previous": self.current, "parent": os.getpid(), "version": version,
                          "started": time.time(), "layout": layout(self.w, restarting=self.restarting)}
            _write(self.root, self.state)
            self.child = updates.start_interface(target, self.root, os.getpid())
            self.marker = self.home / f".界面就绪-{self.child.pid}"
            self.deadline = time.monotonic() + 35
            self.timer.start(140)
        except (Exception, SystemExit):
            self.finish({"error": "activation_failed"})

    def poll(self):
        try:
            if self.child.poll() is not None or time.monotonic() >= self.deadline:
                return self.finish({"error": "new_desktop_not_ready"})
            if not self.marker.is_file() or self.marker.read_text("ascii") != "ready":
                return
            reason = busy_reason(self.w, desktop_restart=self.desktop_restart)
            if reason or not self.w.ai.server.isListening():
                return self.finish({"error": reason or "cancelled"})
            self.timer.stop()
            self.state["layout"] = layout(self.w, restarting=self.restarting)
            _write(self.root, self.state)
            self.w.close_for_upgrade(True)
            if not self.w.exiting:
                self.finish({"error": "desktop_busy"})
        except (Exception, SystemExit):
            self.finish({"error": "activation_failed"})


def ai_call(w, name, args):
    if name == "app.versions":
        return inventory(getattr(w, "app_root", w.root))
    if name not in ("app.switch_version", "app.upgrade", "app.restart"):
        return {"error": "unknown_tool"}
    if name == "app.restart" and args:
        return {"error": "invalid_arguments"}
    if not getattr(sys, "frozen", False):
        return {"error": "portable_desktop_required"}
    if getattr(w, "_background_update", None):
        return {"error": "update_in_progress"}
    if getattr(w.ai, "packages", None):
        return {"error": "plugins_busy"}
    if args.get("when") != "next_launch":
        # Only main-program restarts may carry confirmed jobs through shutdown.
        # Plugin replacement, downgrade and selection-only retain their old rules.
        restart = name in ("app.upgrade", "app.restart")
        if name == "app.switch_version":
            restart = updates.version_tuple(args["version"]) > updates.version_tuple(updates.version_of())
        reason = busy_reason(w, desktop_restart=restart)
        if reason:
            return {"error": reason}
    return Update(w, name, args).start()
