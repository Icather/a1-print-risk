"""Local diagnostics and passive address hints for an already paired A1."""

import errno
import hashlib
import os
import re
import shutil
import socket
import sqlite3
import time
from datetime import datetime


def storage_full(exc):
    return (
        getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
        or getattr(exc, "errno", None) == errno.ENOSPC
        or getattr(exc, "winerror", None) == 112
    )


def retry_storage(root, work, stop):
    """Reopen the store after SQLITE_FULL. A privacy stop must also interrupt backoff."""
    while not (root / stop).exists() and not (root / "记录已关闭").exists():
        try:
            return work()
        except (sqlite3.OperationalError, OSError) as exc:
            if not storage_full(exc):
                raise
            try:
                print("数据库或磁盘已满，30 秒后重试", flush=True)
            except OSError:
                pass
        for _ in range(30):
            if (root / stop).exists() or (root / "记录已关闭").exists():
                return
            time.sleep(1)


def storage_warning(root):
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        return ""
    if free < 1024**3:
        return f"数据盘仅余 {free / 1024**2:.0f} MiB，跟拍可能暂停。请检查「释放空间」。"
    return ""


def stopped_reason(root, rec):
    if rec.get("paused") or (root / "停止设备采集").exists():
        return "本机记录已关闭。重新启动只影响这台设备，不会控制打印。"
    # Read only the final exception. Never echo raw logs or a previous session's traceback.
    try:
        with (root / "采集服务.log").open("rb") as log:
            stat = os.fstat(log.fileno())
            log.seek(max(0, stat.st_size - 8192))
            last = log.read(8192).decode("utf8", "replace").rstrip().split("\n")[-1]
        snapshot = root / "连续采集.json"
        if snapshot.exists() and snapshot.stat().st_mtime > stat.st_mtime:
            last = ""
        when = datetime.fromtimestamp(stat.st_mtime).strftime("%m/%d %H:%M")
        if "database or disk is full" in last or "[Errno 28]" in last or "[WinError 112]" in last or "数据库或磁盘已满" in last:
            return f"{when} 采集日志显示数据库或磁盘已满。检查数据盘空间后再启动。"
        if "database is locked" in last:
            return f"{when} 采集日志显示数据库被占用。请稍后重试。"
        if last.startswith("PermissionError:"):
            return f"{when} 采集日志显示访问被拒绝。请检查目录权限和文件占用。"
    except OSError:
        pass
    if rec.get("cloud"):
        return "未找到明确的退出原因。可能尚未启动或进程已退出，请检查账号登录状态。"
    return "未找到明确的退出原因。可能是电脑重启后未开启记录，或采集进程异常退出。连接失败时可查找新地址。"


def worker_locked(root):
    """Probe only just before startup, never race workers on periodic UI refresh."""
    path = root / "设备采集.lock"
    if os.name != "nt" or not path.exists():
        return False
    import msvcrt

    with path.open("r+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
    return False


def source_id(serial):
    return "studio-" + hashlib.sha256(serial.encode("ascii")).hexdigest()[:12]


def matches(packet, source):
    if b"bambu" not in packet.lower():
        return False
    return any(source_id(sn.decode("ascii")) == source
               for sn in re.findall(rb"039[A-Za-z0-9]{12}", packet))


def listen(source, timeout=16):
    """Only return a sender address. The caller must validate its certificate before use."""
    if not re.fullmatch(r"studio-[0-9a-f]{12}", source):
        raise ValueError("本机尚未配对，请先连接打印机。")
    end = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 2021))
            while (remaining := end - time.monotonic()) > 0:
                sock.settimeout(remaining)
                packet, sender = sock.recvfrom(8192)
                if matches(packet, source):
                    return sender[0]
    except TimeoutError:
        pass
    except OSError as exc:
        raise ValueError("无法接收局域网广播，请在连接窗口手动填写打印机地址。") from exc
    raise ValueError("未收到这台 A1 的广播。请检查是否在同一局域网，或在连接窗口手动填写地址。")
