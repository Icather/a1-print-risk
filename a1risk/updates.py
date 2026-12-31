"""Offline side-by-side portable updates. This module never stops a device worker."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

APP = "a1炸单检测套件"
EXE = APP + ".exe"
MANIFEST = "版本信息.json"
VERSIONS = "独立版本"
UI = "界面版本"
WORKER = "采集器版本"
SCHEMA = 1


def version_tuple(version):
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", version
    ):
        raise ValueError("版本号无效")
    return tuple(map(int, version.split(".")))


def suite_home(exe=None):
    folder = Path(exe or sys.executable).resolve().parent
    return folder.parent.parent if folder.parent.name == VERSIONS else folder


def version_of(exe=None):
    folder = Path(exe or sys.executable).resolve().parent
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf8"))
        version_tuple(data["version"])
        return data["version"]
    except (OSError, ValueError, TypeError, KeyError):
        match = re.search(r"_v(\d+\.\d+\.\d+)$", folder.name)
        return match[1] if match else "开发版"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def manifest(folder, version):
    version_tuple(version)
    files = {
        p.relative_to(folder).as_posix(): digest(p)
        for p in sorted(folder.rglob("*"))
        if p.is_file() and p.name != MANIFEST
    }
    return {"app": APP, "version": version, "schema": SCHEMA, "files": files}


def check_folder(folder, *, full=False):
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf8"))
        version_tuple(data["version"])
        files = data["files"]
        if (
            data["app"] != APP
            or data["schema"] != SCHEMA
            or EXE not in files
            or not (folder / "_internal").is_dir()
        ):
            raise ValueError("更新包与当前记录格式不兼容")
        if full:
            if manifest(folder, data["version"]) != data:
                raise ValueError("升级文件与版本清单不符")
        elif digest(folder / EXE) != files[EXE]:
            raise ValueError("版本校验失败，保留当前程序")
        return data["version"]
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        raise ValueError("版本信息缺失或损坏，请使用完整的便携版 ZIP") from exc


def resolve_version(home, version):
    version_tuple(version)
    if version == version_of(home / EXE):
        target = home
    else:
        target = home / VERSIONS / version
    if target.resolve() != target or check_folder(target) != version:
        raise ValueError("独立版本目录或版本号不符")
    return target / EXE


def select(home, role, exe):
    """Only a version selector changes. The running recorder keeps its original executable."""
    if role not in (UI, WORKER):
        raise ValueError("未知版本入口")
    version = check_folder(exe.parent)
    if resolve_version(home, version) != exe.resolve():
        raise ValueError("只能选择本套件目录中的独立版本")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf8", dir=home, delete=False
    ) as f:
        f.write(version)
    os.replace(f.name, home / (role + ".txt"))


def selected(home, role):
    pointer = home / (role + ".txt")
    if not pointer.is_file():
        return home / EXE
    return resolve_version(home, pointer.read_text(encoding="utf8").strip())


def recorder_executable():
    if not getattr(sys, "frozen", False):
        return sys.executable
    return str(selected(suite_home(), WORKER))


def stage(path, home, current):
    """Install an explicitly selected release in a fresh directory, never over a live EXE."""
    path, home = Path(path), Path(home).resolve()
    checksum = path.with_suffix(".sha256")
    if checksum.exists():
        parts = checksum.read_text(encoding="utf-8-sig").strip().split()
        if not parts or parts[0].lower() != digest(path):
            raise ValueError("ZIP 与同目录校验文件不符，未更新")
    base = home / VERSIONS
    if base.resolve() != base:
        raise ValueError("独立版本目录不能重定向")
    base.mkdir(exist_ok=True)
    try:
        with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory(dir=base) as temp:
            content = z.infolist()
            if (
                not 1 <= len(content) <= 12000
                or sum(f.file_size for f in content) > 2 * 1024**3
            ):
                raise ValueError("升级包大小或文件数量异常")
            stage_dir = Path(temp) / "release"
            filenames = set()
            package = None
            for f in content:
                entry = PurePosixPath(f.filename)
                if (
                    entry.is_absolute()
                    or len(entry.parts) < 2
                    or "\\" in f.filename
                    or ":" in f.filename
                    or any(
                        s in ("..", "运行数据", VERSIONS)
                        or s.endswith((" ", "."))
                        or (
                            os.path.isreserved(s)
                            if hasattr(os.path, "isreserved")
                            else PureWindowsPath(s).is_reserved()
                        )
                        for s in entry.parts
                    )
                    or stat.S_ISLNK(f.external_attr >> 16)
                ):
                    raise ValueError("升级包内包含不允许的路径")
                if package and entry.parts[0] != package:
                    raise ValueError("升级包包含多个根目录")
                package = entry.parts[0]
                relative = PurePosixPath(*entry.parts[1:])
                if (
                    relative.parts[0] in (UI + ".txt", WORKER + ".txt")
                    or str(relative).casefold() in filenames
                ):
                    raise ValueError("升级包包含重复文件或本机设置")
                filenames.add(str(relative).casefold())
                if f.is_dir():
                    continue
                dst = stage_dir.joinpath(*relative.parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                with z.open(f) as src, dst.open("xb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
            version = check_folder(stage_dir, full=True)
            if package != f"{APP}_便携版_v{version}" or version_tuple(
                version
            ) <= version_tuple(current):
                raise ValueError("请选择版本更高的正式 Windows 便携版 ZIP")
            final = base / version
            if final.exists():
                if (
                    resolve_version(home, version).parent != final
                    or check_folder(final, full=True) != version
                    or digest(stage_dir / MANIFEST) != digest(final / MANIFEST)
                ):
                    raise ValueError("目标版本已存在且内容有差异，未覆盖")
            else:
                stage_dir.rename(final)
            return final / EXE
    except zipfile.BadZipFile as exc:
        raise ValueError("更新包损坏，请重新下载") from exc


def start_interface(exe, root, wait_pid=0, *, plugin=None):
    cmd = [str(exe), "--data", str(root)]
    if plugin:
        cmd.extend(["--open-plugin", plugin])
    if wait_pid:
        cmd += ["--wait-ui", str(wait_pid)]
    return subprocess.Popen(
        cmd, cwd=exe.parent, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    )


def handoff(pid, home, exe, *, background_root=None):
    """Check the new UI has loaded before the old one releases its per-library lock."""
    import psutil

    check_folder(exe.parent)
    old = psutil.Process(pid)
    if (
        suite_home(old.exe()) != home
        or old.name().lower() != EXE.lower()
        or "--live" in old.cmdline()
    ):
        raise ValueError("无法核对原界面进程")
    ready = home / f".界面就绪-{os.getpid()}"
    ready.write_text("ready", encoding="ascii")
    try:
        if background_root is None:
            old.wait(60)
        else:
            from .ai_updates import resume_state
            deadline = time.monotonic() + 60
            while True:
                try:
                    old.wait(0.3)
                    break
                except psutil.TimeoutExpired:
                    if time.monotonic() >= deadline or not resume_state(background_root, pid, exe):
                        raise
    except psutil.TimeoutExpired as exc:
        raise ValueError("旧界面仍在使用，保留原版本。采集器未更改。") from exc
    finally:
        ready.unlink(missing_ok=True)


def launch_update(exe, root):
    home = suite_home()
    child = start_interface(exe, root, os.getpid())
    ready = home / f".界面就绪-{child.pid}"
    until = time.monotonic() + 35
    while time.monotonic() < until:
        if child.poll() is not None:
            break
        if ready.is_file() and ready.read_text(encoding="ascii") == "ready":
            return True
        time.sleep(0.15)
    raise ValueError("新版界面未就绪，当前界面和独立采集器继续运行")
