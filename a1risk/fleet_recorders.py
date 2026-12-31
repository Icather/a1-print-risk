"""Per-device consent, retry backoff and a single scheduler shared by the suite windows."""

import ssl
import time
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, QLockFile, Qt, QTimer, Signal

from . import bambu_cloud, desktop, privacy, recorder_recovery

FLAG = "自动重试采集"
DELAYS = (15, 30, 60, 120, 300)


def stopped(path):
    return privacy.paused(path) or (path / privacy.STOP).exists()


def configured(path):
    return (path / FLAG).is_file()


def identity(path):
    data = desktop.state(path)
    cloud = (path / bambu_cloud.SESSION).is_file()
    if not data.get("source") or not (cloud or data.get("host")):
        raise ValueError("请先打开所选设备完成配对或登录。")
    return ("cloud:" if cloud else "lan:") + data["source"]


def configure(path, enabled):
    flag = path / FLAG
    if enabled:
        flag.write_text(identity(path), encoding="utf8")
    else:
        flag.unlink(missing_ok=True)


def start_saved(path, *, automatic=False, resume=False):
    def guard():
        if stopped(path):
            raise ValueError("记录已手动关闭，可点「启动采集器」恢复。")
        if automatic and (not configured(path) or (path / FLAG).read_text("utf8") != identity(path)):
            raise ValueError("自动重试已取消或配对已改变，请检查重试设置。")

    if not resume or automatic:
        guard()
    rec = desktop.discover(path)
    if rec["running"]:
        return
    check = None if resume and not automatic else guard
    if rec["cloud"]:
        return desktop.start_cloud(path, guard=check)
    if not rec.get("paired_lan") or not rec.get("ca"):
        raise ValueError("请先打开所选设备完成配对并检查打印机证书。")
    return desktop.start(path, rec["host"], "", certificate=rec["ca"],
                         watch=rec["watch"], video=rec["video_enabled"], guard=check)


def attempt(path, automatic, resume):
    try:
        start_saved(path, automatic=automatic, resume=resume)
        return "", False
    except Exception as exc:
        cause = exc.__cause__ or exc
        retry = isinstance(exc, desktop.RetryLater) or (
            isinstance(cause, OSError) and not isinstance(cause, (ssl.SSLError, PermissionError, FileNotFoundError))
        )
        if recorder_recovery.storage_full(exc):
            return "磁盘已满，请先释放空间。", False
        if isinstance(exc, ValueError):
            return str(exc)[:200], retry
        return ("暂时无法连接，请检查网络或设备。" if retry else "请检查设备和数据目录。"), retry


class Recorders(QObject):
    changed = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.root = desktop.home(window.root)
        self.owner = QLockFile(str(self.root / "采集重试调度.lock"))
        self.owner.setStaleLockTime(0)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-start")
        self.pending = {}
        self.editing = set()
        self.failures = {}
        self.due = {}
        self.messages = {}
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.start(5000)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.finish)

    def enabled(self):
        return any(configured(p) for p in desktop.profiles(self.root))

    def reset(self, path):
        self.messages.pop(path, None)
        self.due.pop(path, None)
        self.failures.pop(path, None)

    def status(self, path):
        if path in self.pending:
            return "正在启动…"
        msg = self.messages.get(path, "")
        if stopped(path):
            return msg or "已手动关闭，点「启动采集器」恢复"
        if configured(path) and path in self.due:
            seconds = max(0, int(self.due[path] - time.monotonic()))
            return f"{msg}  ·  {seconds} 秒后重试" if seconds else "等待重试"
        return msg

    def request(self, path, *, automatic=False, resume=False):
        if path in self.pending or path in self.editing:
            return
        if not automatic:
            self.reset(path)
        viewer = self.window.cameras.windows.get(path)
        if viewer is not None:
            viewer.close()
        self.pending[path] = self.pool.submit(attempt, path, automatic, resume)
        self.poll.start(250)
        self.changed.emit()

    def finish(self):
        for path, job in list(self.pending.items()):
            if not job.done():
                continue
            del self.pending[path]
            message, retry = job.result()
            self.messages[path] = message or "正在核对采集进程"
            self.due.pop(path, None)
            if configured(path) and (retry or not message):
                n = self.failures.get(path, 0)
                self.due[path] = time.monotonic() + DELAYS[min(n, len(DELAYS) - 1)]
                self.failures[path] = n + 1
            self.changed.emit()
            self.window.refresh()
        if not self.pending:
            self.poll.stop()

    def tick(self):
        if self.pending or getattr(self.window, "exiting", False):
            return
        try:
            paths = list(desktop.profiles(self.root))
            for path in paths:
                if stopped(path) or (not configured(path) and path in self.due):
                    self.reset(path)
            candidates = [p for p in paths if configured(p) and not stopped(p) and p not in self.editing]
            if not candidates:
                if self.owner.isLocked():
                    self.owner.unlock()
                return
            if not self.owner.isLocked() and not self.owner.tryLock(0):
                return
            rows = desktop.discover(self.root, fleet=True)["fleet"]
            running = {row[0] for row in rows if row[2]}
            for path in candidates:
                if path in running:
                    self.reset(path)
                elif path not in self.messages or self.due.get(path, float("inf")) <= time.monotonic():
                    self.request(path, automatic=True)
                    break
        except (OSError, ValueError):
            # A temporarily unreadable profile must never be interpreted as a new device.
            return

    def shutdown(self):
        self.timer.stop()
        self.poll.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.owner.unlock()
