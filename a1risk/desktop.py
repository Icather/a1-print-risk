"""Local Windows pairing, recorder startup and decoding for the desktop client."""

import io
import ipaddress
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time

from .local_printer import Storage, credentials, telemetry
from .pair import target
from .vision import FRACTIONS

launch_lock = threading.Lock()


def state(root):
    path = root / "连续采集.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def discover(root):
    import psutil

    live = state(root)
    hosts = set()
    ca = None
    workers = []
    for p in psutil.process_iter(["name", "exe"]):
        try:
            name = (p.info["name"] or "").lower()
            if name == "bambu-studio.exe":
                ca = Path(p.info["exe"]).parent / "resources/cert/printer.cer"
                for conn in p.net_connections(kind="tcp"):
                    if (
                        conn.raddr
                        and conn.raddr.port == 8883
                        and ipaddress.ip_address(conn.raddr.ip).is_private
                    ):
                        hosts.add(conn.raddr.ip)
            if name in ("a1打印贡献中心.exe", "a1炸单检测套件.exe") or name.startswith("python") or (
                getattr(sys, "frozen", False) and name == Path(sys.executable).name.lower()
            ):
                cmd = p.cmdline()
                if "--live" in cmd and ("a1risk.acceptance" in cmd or "--record" in cmd):
                    data = cmd[cmd.index("--data") + 1] if "--data" in cmd else "运行数据"
                    if (Path(p.cwd()) / data).resolve() == root.resolve():
                        workers.append(p.pid)
        except (psutil.Error, OSError, ValueError, IndexError):
            continue
    if not ca or not ca.is_file():
        ca = Path(os.getenv("PROGRAMFILES", "")) / "Bambu Studio/resources/cert/printer.cer"
    host = live.get("host") or (next(iter(hosts)) if len(hosts) == 1 else "")
    return {
        "host": host,
        "choices": sorted(hosts),
        "ca": str(ca) if ca.is_file() else "",
        "running": bool(workers),
        "stage": live.get("stage"),
        "error": live.get("last_error"),
        "progress": live.get("report", {}).get("mc_percent"),
    }


def start(root, host, code):
    import win32cred

    with launch_lock:
        info = discover(root)
        if info["running"]:
            raise ValueError("这个样本库的采集器已经启动")
        ip = ipaddress.ip_address(host)
        if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local:
            raise ValueError("请输入打印机的局域网 IPv4 地址")
        live = state(root)
        if live and live.get("host") != host:
            raise ValueError("当前库已绑定另一台打印机，请用独立数据目录接入")
        if not info["ca"]:
            raise ValueError("请先打开 Bambu Studio，以便找到设备验证证书")
        if code and (len(code) != 8 or not code.isascii() or not code.isalnum()):
            raise ValueError("请输入 8 位局域网访问码")
        try:
            serial, password, ctx = credentials(host, info["ca"], supplied=code)
        except Exception as exc:
            raise ValueError("无法核对 A1 身份或读取已保存的访问码，请检查地址和配对信息") from exc
        with Storage(host, password, ctx) as ftp:
            ftp.timelapses()
        q = queue.Queue()
        client = telemetry(host, serial, password, ctx, q)
        try:
            until = time.monotonic() + 15
            while time.monotonic() < until:
                try:
                    event = q.get(timeout=1)
                except queue.Empty:
                    continue
                if event.get("gcode_state"):
                    break
            else:
                raise ValueError("未能获取打印机实时状态，请核对局域网权限")
        finally:
            client.disconnect()
            client.loop_stop()
        if code:
            win32cred.CredWrite(
                {
                    "Type": win32cred.CRED_TYPE_GENERIC,
                    "TargetName": target(host),
                    "UserName": "bblp",
                    "CredentialBlob": code,
                    "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                },
                0,
            )
        folder = live.get("folder") or str(Path(tempfile.gettempdir()) / "bamboo_model")
        # A migrated library may reference another computer's Studio spool.
        if not Path(folder).is_dir():
            folder = str(Path(tempfile.gettempdir()) / "bamboo_model")
        cmd = [sys.executable]
        if getattr(sys, "frozen", False):
            cmd.append("--record")
        else:
            cmd += ["-m", "a1risk.acceptance"]
        cmd += [
            "--live",
            "--studio-watch",
            "--data",
            str(root.resolve()),
            "--host",
            host,
            "--ca",
            info["ca"],
            "--metadata",
            folder,
        ]
        with (root / "采集服务.log").open("ab") as log:
            child = subprocess.Popen(cmd, stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return {"started": True}
        raise ValueError("采集器异常退出，请查看数据目录中的采集服务日志")


def sample_video(path):
    """Decode in-memory thumbnails only for a selected local record."""
    import av

    if not path.is_file():
        raise ValueError("录像文件缺失，请核对附件目录")
    with av.open(str(path)) as video:
        if not video.streams.video or not video.duration:
            raise ValueError("录像暂时无法解码")
        for fraction in FRACTIONS:
            wanted = int(video.duration * fraction)
            video.seek(wanted, backward=True)
            chosen = None
            for frame in video.decode(video=0):
                chosen = frame
                if frame.time is None or frame.time >= wanted / av.time_base:
                    break
            if chosen is not None:
                stream = io.BytesIO()
                image = chosen.to_image()
                image.thumbnail((800, 500))
                image.save(stream, "JPEG", quality=85)
                yield round(wanted / av.time_base, 3), stream.getvalue()
            else:
                yield round(wanted / av.time_base, 3), b""
