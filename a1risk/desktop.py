"""Local Windows pairing, recorder startup and decoding for the desktop client."""

import hashlib
import io
import ipaddress
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import bambu_cloud, layer_stats, privacy, recording, updates
from .local_printer import credentials, telemetry
from .pair import target
from .store import open_store
from .vision import FRACTIONS

launch_lock = threading.Lock()
ALIAS = "设备别名.txt"


def _clean_alias(value):
    text = unicodedata.normalize("NFC", value.strip())
    if len(text) > 24 or any(not c.isprintable() for c in text):
        raise ValueError("名称最多 24 个字符，请使用单行可见文字")
    return text


def profile_alias(root):
    try:
        return _clean_alias((root / ALIAS).read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ""


def rename_profile(root, value):
    """Keep display names local, independent of printer identity and recorder writes."""
    name = _clean_alias(value)
    path = root / ALIAS
    if not name:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=root, delete=False) as f:
        pending = Path(f.name)
        f.write(name)
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def state(root):
    path = root / "连续采集.json"
    # Windows may briefly deny a reader while the recorder replaces this file.
    # A persistent access error must not look like an unpaired or idle device.
    for attempt in range(7):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except PermissionError:
            if attempt == 6:
                raise
            time.sleep(0.01 * 2**attempt)


def address(host):
    try:
        ip = ipaddress.IPv4Address(host)
        if ip.is_private and not (
            ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified
        ):
            return str(ip)
    except ValueError:
        pass
    raise ValueError("请输入打印机的局域网 IPv4 地址")


def profile_host(root):
    if root.parent.name == "多机" and re.fullmatch("云端A1-[0-9a-f]{12}", root.name):
        return root.name
    if root.parent.name == "多机" and root.name.startswith("A1-"):
        try:
            return address(root.name[3:])
        except ValueError:
            pass
    return ""


def home(root):
    return root.parent.parent if profile_host(root) else root


def profiles(root):
    base = home(root)
    yield base
    for path in sorted((base / "多机").glob("*")):
        if profile_host(path) and path.is_dir() and path.resolve() == path:
            yield path


def new_profile(root, host):
    host = address(host)
    base = home(root)
    if not (state(base).get("host") or state(base).get("source")):
        raise ValueError("请先在主库连接第一台 A1")
    if any((state(p).get("host") or profile_host(p)) == host for p in profiles(root)):
        raise ValueError("这台 A1 已在列表中，请打开对应的窗口")
    path = base / "多机" / ("A1-" + host)
    if path.resolve() != path:
        raise ValueError("多机目录不能使用链接")
    path.mkdir(parents=True, exist_ok=False)
    return path


@contextmanager
def pairing_lock(root):
    # Serialise initial identity checks across independently opened Windows clients.
    with launch_lock, (home(root) / "设备配对.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError("另一台设备正在配对，请稍后重试") from exc
        yield


def check_identity(root, host, serial):
    source = "studio-" + hashlib.sha256(serial.encode()).hexdigest()[:12]
    for p in profiles(root):
        live = state(p)
        if p == root:
            if live.get("source", source) != source:
                raise ValueError("地址对应的设备已变化，无法写入原有样本库")
        elif (
            live.get("source") == source
            or (live.get("host") or profile_host(p)) == host
        ):
            raise ValueError("这台打印机已绑定其他样本库")


def print_progress(live):
    """Format one device snapshot. Cloud collectors keep minutes in layer_status."""
    if live.get("stage") != "printing":
        return ""
    report = live.get("report", {})
    values = layer_stats.fields(report)
    sample = live.get("layer_status", {})
    if live.get("run") is not None and sample.get("run") == live["run"]:
        values = {**layer_stats.fields(sample), **values}
    percent = values.get("mc_percent")
    minutes = values.get("mc_remaining_time")
    progress = f"{percent}%" if percent is not None else "进度待上报"
    if report.get("gcode_state") == "PAUSE":
        return f"{progress} · 已暂停"
    if minutes is None:
        return f"{progress} · 剩余时间待上报"
    if minutes == 0:
        return f"{progress} · 剩余不足 1 分钟"
    hours, minutes = divmod(minutes, 60)
    duration = " ".join(filter(None, (
        f"{hours} 小时" if hours else "",
        f"{minutes} 分钟" if minutes else "",
    )))
    return f"{progress} · 剩余约 {duration}"


def camera_warning(root, live):
    if (live.get("stage") != "printing" or not live.get("video_enabled", True)
            or live.get("report", {}).get("gcode_state") != "RUNNING"
            or not live.get("source") or not live.get("run")
            or (root / "停止本盘跟拍").exists() or privacy.paused(root)):
        return ""
    status = live.get("camera_status") or ""
    if any(key in status for key in ("中断", "失败", "异常", "不足", "回退", "等待重连", "已停止")):
        return status
    if live.get("camera_frames"):
        frame = recording.latest_preview(root, live)
        if frame and time.time() - datetime.fromisoformat(frame["time"]).timestamp() > 120:
            return "录像超过 2 分钟未更新"
    return ""


def discover(root, *, fleet=False, live=None):
    import psutil

    if live is None:
        live = state(root)
    hosts = set()
    ca = None
    workers = set()
    recorder_version = ""
    active_ca = None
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
            if (
                name in ("a1打印贡献中心.exe", "a1炸单检测套件.exe")
                or name.startswith("python")
                or (
                    getattr(sys, "frozen", False)
                    and name == Path(sys.executable).name.lower()
                )
            ):
                cmd = p.cmdline()
                if "--live" in cmd and any(
                    arg in cmd
                    for arg in (
                        "a1risk.acceptance",
                        "--record",
                        "--cloud-record",
                        "a1risk.bambu_cloud",
                    )
                ):
                    data = (
                        cmd[cmd.index("--data") + 1] if "--data" in cmd else "运行数据"
                    )
                    worker_root = (Path(p.cwd()) / data).resolve()
                    workers.add(worker_root)
                    if worker_root == root.resolve() and p.info.get("exe"):
                        recorder_version = updates.version_of(p.info["exe"])
                    if worker_root == home(root) and "--ca" in cmd:
                        active_ca = (
                            Path(p.cwd()) / cmd[cmd.index("--ca") + 1]
                        ).resolve()
        except (psutil.Error, OSError, ValueError, IndexError):
            continue
    if not ca or not ca.is_file():
        ca = (
            Path(os.getenv("PROGRAMFILES", ""))
            / "Bambu Studio/resources/cert/printer.cer"
        )
    if not ca.is_file() and active_ca and active_ca.is_file():
        ca = active_ca
    for cached in (root / "打印机证书.cer", home(root) / "打印机证书.cer"):
        if cached.is_file():
            ca = cached
            break
    host = (
        live.get("host")
        or profile_host(root)
        or (next(iter(hosts)) if len(hosts) == 1 else "")
    )
    cloud = (root / bambu_cloud.SESSION).is_file()
    if cloud:
        host = live.get("cloud_label", "云端 A1")
    result = {
        "host": host,
        "choices": sorted(hosts),
        "ca": str(ca) if ca.is_file() else "",
        "running": root.resolve() in workers,
        "recorder_version": recorder_version,
        "cloud": cloud,
        "paused": privacy.paused(root),
        "video_enabled": live.get("video_enabled", True) and not cloud,
        "camera_status": camera_warning(root, live) or live.get("camera_status"),
        "camera_frames": live.get("camera_frames", 0),
        "watch": live.get("studio_watch", not profile_host(root)),
        "stage": live.get("stage"),
        "error": live.get("last_error"),
        "progress": live.get("report", {}).get("mc_percent"),
        "progress_text": print_progress(live),
    }
    if fleet:
        result["fleet"] = []
        result["camera_warnings"] = {}
        for path in profiles(root):
            data = state(path)
            if path in workers and (notice := camera_warning(path, data)):
                result["camera_warnings"][path] = notice
            name = (
                data.get("cloud_label")
                if (path / bambu_cloud.SESSION).exists()
                else data.get("host")
            )
            result["fleet"].append(
                (
                    path,
                    name or profile_host(path),
                    path in workers,
                    data.get("stage"),
                    data.get("report", {}).get("mc_percent"),
                    bool(data.get("last_error")),
                    print_progress(data),
                )
            )
    return result


def start(root, host, code, *, certificate="", watch=True, video=True):
    import win32cred

    with pairing_lock(root):
        info = discover(root)
        if info["running"]:
            raise ValueError("这个样本库的采集器已经启动")
        if info["cloud"]:
            raise ValueError("此设备已选择拓竹账号模式，请使用桌面版开启记录")
        host = address(host)
        live = state(root)
        if (live.get("host") or profile_host(root) or host) != host:
            raise ValueError("当前库已绑定另一台打印机，请从多机管理添加")
        cert = certificate or info["ca"]
        if not cert:
            raise ValueError(
                "请选择受信任的打印机 CA 证书，或打开 Bambu Studio 自动查找"
            )
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding

        raw = Path(cert).read_bytes()
        try:
            certs = (
                x509.load_pem_x509_certificates(raw)
                if b"-----BEGIN" in raw
                else [x509.load_der_x509_certificate(raw)]
            )
            pem = b"".join(c.public_bytes(Encoding.PEM) for c in certs)
        except ValueError as exc:
            raise ValueError("请使用有效的打印机 CA 证书") from exc
        if code and (len(code) != 8 or not code.isascii() or not code.isalnum()):
            raise ValueError("请输入 8 位局域网访问码")
        cached = root / "打印机证书.cer"
        with tempfile.TemporaryDirectory(dir=root) as temp:
            pending = Path(temp) / "printer.cer"
            pending.write_bytes(pem)
            try:
                serial, password, ctx = credentials(host, pending, supplied=code)
            except Exception as exc:
                raise ValueError(
                    "无法核对 A1 身份或读取已保存的访问码，请检查证书、地址和配对信息"
                ) from exc
            check_identity(root, host, serial)
            pending.replace(cached)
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
        cmd = [updates.recorder_executable()]
        if getattr(sys, "frozen", False):
            cmd.append("--record")
        else:
            cmd += ["-m", "a1risk.acceptance"]
        cmd += [
            "--live",
            *(["--studio-watch"] if watch else []),
            *([] if video else ["--no-video"]),
            "--data",
            str(root.resolve()),
            "--host",
            host,
            "--ca",
            str(cached),
            "--metadata",
            folder,
        ]
        return launch(root, cmd)


def start_cloud(root):
    with pairing_lock(root):
        if discover(root)["running"]:
            raise ValueError("此设备已有记录进程")
        bambu_cloud.credentials(root)
        args = (
            ["--cloud-record"]
            if getattr(sys, "frozen", False)
            else ["-m", "a1risk.bambu_cloud"]
        )
        return launch(
            root, [updates.recorder_executable(), *args, "--live", "--data", str(root)]
        )


def launch(root, cmd):
    with open_store(root) as store:
        privacy.resume(store)
    try:
        with (root / "采集服务.log").open("ab") as log:
            child = subprocess.Popen(
                cmd,
                stdout=log,
                stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW,
                env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
            )
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        return {"started": True}
    except OSError:
        privacy.pause(root)
        raise
    privacy.pause(root)
    raise ValueError("采集器未能启动，请查看设备提示或采集服务日志")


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
