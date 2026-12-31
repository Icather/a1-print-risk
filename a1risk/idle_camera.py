"""One optional LAN preview. No recording, capture directory or background reconnect."""

import socket
import threading
import time
from datetime import datetime

from . import bambu_cloud, desktop, passive, privacy
from .local_printer import credentials, request_status, telemetry

IDLE = {"IDLE", "FINISH", "FAILED"}
BUSY = "已有打印任务或正在归档，空闲后可开启串流"
LOST = "无法确认设备空闲，串流已关闭"


def unavailable(root, live, running):
    if (root / bambu_cloud.SESSION).exists():
        return "云端连接不提供相机画面，请先通过局域网配对"
    if not live.get("source") or not live.get("host"):
        return "请先完成这台 A1 的局域网配对"
    if running and (live.get("stage") in ("printing", "collecting", "ambiguous")
                    or live.get("report", {}).get("gcode_state") in ("RUNNING", "PREPARE", "SLICING", "PAUSE")):
        return BUSY
    if running and (privacy.paused(root) or (root / privacy.STOP).exists()):
        return "记录正在停止，请稍候"
    return ""


def _policy(root):
    # Opening an explicit, view-only session never resumes recording. A new privacy
    # action in any window terminates the session, including while the socket blocks.
    flags = []
    for name in (privacy.PAUSE, privacy.STOP, "停止本盘跟拍"):
        try:
            flags.append((root / name).stat().st_mtime_ns)
        except FileNotFoundError:
            flags.append(None)
    return tuple(flags)


class IdleStream:
    def __init__(self, root, running):
        self.root, self.running = root, running
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.ready = threading.Event()
        self.message = "正在核对设备和空闲状态…"
        self.frame = self.sock = None
        self.confirmed = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="A1 live preview")

    def start(self):
        self.thread.start()

    def stop(self, message="串流已关闭"):
        with self.lock:
            if self.done.is_set():
                return
            self.message = message
            self.frame = None
            self.done.set()
            self.ready.set()
            sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError):
                pass

    def take(self):
        with self.lock:
            frame, self.frame = self.frame, None
            return self.message, frame, self.done.is_set()

    def put(self, event):
        """Called by the MQTT subscriber. Stop even if the camera is blocked in read()."""
        if "connection" in event:
            self.stop(LOST)
        elif "gcode_state" in event:
            if event["gcode_state"] not in IDLE:
                self.stop("设备已离开空闲状态，串流已关闭")
                return
            with self.lock:
                self.confirmed = time.monotonic()
                self.ready.set()

    def _bind(self, sock):
        with self.lock:
            if self.done.is_set():
                return False
            self.sock = sock
            self.message = "已确认空闲，正在读取相机…"
            return True

    def _watch(self, client, serial, live, flags):
        due = time.monotonic()
        try:
            while not self.done.wait(0.3):
                now = time.monotonic()
                state = desktop.state(self.root)
                if _policy(self.root) != flags:
                    self.stop("记录开关已改变，串流已关闭")
                    return
                if (state.get("source") != live["source"] or state.get("host") != live["host"]
                        or not client.is_connected() or now - self.confirmed > 15):
                    self.stop(LOST)
                    return
                reason = unavailable(self.root, state, self.running or state.get("run") != live.get("run"))
                if reason:
                    self.stop(reason)
                    return
                if now >= due and now - self.confirmed > 7:
                    request_status(client, serial)
                    due = now + 7
        except (OSError, RuntimeError, TypeError, ValueError):
            self.stop(LOST)

    def _run(self):
        client = None
        try:
            flags = _policy(self.root)
            live = desktop.state(self.root)
            reason = unavailable(self.root, live, self.running)
            if reason:
                self.stop(reason)
                return
            host = desktop.address(live["host"])
            ca = self.root / "打印机证书.cer"
            if not ca.is_file():
                ca = desktop.discover(self.root)["ca"]
            if not ca or self.done.is_set():
                self.stop("缺少设备证书，请在此设备窗口重新配对")
                return
            serial, code, ctx = credentials(host, ca)
            if bambu_cloud.source(serial) != live["source"]:
                self.stop("设备身份与所选打印机不一致，请检查地址")
                return
            if self.done.is_set() or flags != _policy(self.root):
                return
            client = telemetry(host, serial, code, ctx, self)
            client.on_disconnect = lambda *_: self.stop(LOST)
            if (not self.ready.wait(12) or self.done.is_set() or not client.is_connected()
                    or self.confirmed is None or flags != _policy(self.root)):
                self.stop(LOST)
                return
            threading.Thread(target=self._watch, args=(client, serial, live, flags),
                             daemon=True, name="A1 idle status").start()
            stream = passive.pictures(host, ctx, code, on_stream=self._bind)
            try:
                for data, _ in stream:
                    with self.lock:
                        if self.done.is_set():
                            break
                        # The UI consumes only the latest frame, even if it falls behind.
                        self.frame = data, datetime.now().strftime("%H:%M:%S"), time.monotonic()
            finally:
                stream.close()
            self.stop("相机连接已结束")
        except Exception:
            # Never expose local credentials, endpoint details or raw errors in the UI.
            self.stop("无法读取相机，请检查设备连接、配对信息或相机占用")
        finally:
            self.stop()
            if client is not None:
                try:
                    client.disconnect()
                finally:
                    client.loop_stop()
