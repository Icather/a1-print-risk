"""Reproducible Windows folder layout. Never zip an existing user's directory."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from importlib import metadata
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
APP = "a1炸单检测套件"
FOLDER = f"{APP}_便携版_v{VERSION}"
NOTICE_HASHES = {
    "LGPL-3.0-only": "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
    "GPL-3.0-only": "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
}


def notices(dest):
    dest.mkdir()
    for name, expected in NOTICE_HASHES.items():
        path = BUILD / (name + ".txt")
        if not path.exists():
            with urlopen(
                "https://raw.githubusercontent.com/qt/qtbase/v6.10.3/LICENSES/" + path.name, timeout=25
            ) as r:
                data = r.read()
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("许可文本校验失败")
            path.write_bytes(data)
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"请检查许可文本 {path}")
        shutil.copyfile(path, dest / path.name)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", dest / "Python.txt")
    lines = [
        "a1炸单检测套件 v" + VERSION,
        "项目代码采用 MIT。第三方组件遵循其各自许可，相关文本随附于本目录。",
        "Qt、PySide6、Shiboken6 与 FFmpeg 采用独立的动态库，允许按相应许可替换和调试。",
        "Qt 源码 https://download.qt.io/official_releases/qt/",
        "PySide6 和 Shiboken6 源码 https://code.qt.io/cgit/pyside/pyside-setup.git/",
        "PyAV 及 FFmpeg 构建信息 https://github.com/PyAV-Org/pyav-ffmpeg",
        "FFmpeg 源码 https://ffmpeg.org/download.html",
        "Python " + sys.version.split()[0],
    ]
    import av

    lines.append("FFmpeg " + av.ffmpeg_version_info)
    for name in (
        "PySide6-Essentials",
        "shiboken6",
        "av",
        "pillow",
        "numpy",
        "moderngl",
        "glcontext",
        "psutil",
        "paho-mqtt",
        "pywin32",
        "cryptography",
        "cffi",
        "pycparser",
        "pyinstaller",
    ):
        package = metadata.distribution(name)
        lines.append(name + " " + package.version)
        for file in package.files or ():
            if ".dist-info" not in file.parts[0] or not (
                "licenses" in file.parts or file.name.upper().startswith(("LICENSE", "COPYING"))
            ):
                continue
            target = dest / name / Path(*file.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(package.locate_file(file), target)
    (dest / "组件说明.txt").write_text("\n".join(lines), encoding="utf-8-sig")


def bundle_github(folder):
    name = "gh_2.107.0_windows_amd64.zip"
    expected = "c3614688f33174151507c695fecdcf6cb66455106a6c6bcd765d6b1ef71c2135"
    archive = BUILD / name
    if not archive.exists():
        with urlopen("https://github.com/cli/cli/releases/download/v2.107.0/" + name, timeout=90) as r:
            archive.write_bytes(r.read())
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        raise ValueError("GitHub CLI 发行包校验失败")
    target = folder / "_internal" / "github"
    target.mkdir()
    with zipfile.ZipFile(archive) as release:
        (target / "gh.exe").write_bytes(release.read("bin/gh.exe"))
        (folder / "第三方许可" / "GitHub CLI 2.107.0.txt").write_bytes(release.read("LICENSE"))


def build(packages=()):
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise SystemExit("请使用 Windows x64 Python 环境")
    BUILD.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)
    app_dir = DIST / FOLDER
    archive = DIST / f"{FOLDER}_Windows_x64.zip"
    if app_dir.exists() or archive.exists():
        raise SystemExit(f"目标已存在，请先另存旧版及运行数据，或更新版本号。{app_dir}")
    from PySide6.QtWidgets import QApplication

    from a1risk.desktop_ui import artwork

    app = QApplication([])
    with tempfile.TemporaryDirectory(dir=BUILD) as work:
        stage = Path(work)
        icon = stage / "app.png"
        if not artwork(True).save(str(icon)):
            raise OSError("图标生成失败")
        app.quit()
        notices(stage / "第三方许可")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--log-level",
                "WARN",
                "--name",
                APP,
                "--windowed",
                "--onedir",
                "--noupx",
                "--icon",
                str(icon),
                "--add-data",
                "a1risk/web:a1risk/web",
                "--collect-all",
                "av",
                "--collect-all",
                "glcontext",
                "--hidden-import",
                "_moderngl",
                "--hidden-import",
                "PIL.Image",
                "--hidden-import",
                "PIL.JpegImagePlugin",
                "--hidden-import",
                "win32timezone",
                "--hidden-import", "PySide6.QtNetwork",
                "--hidden-import", "http.cookies",
                "--hidden-import", "http.server",
                "--hidden-import", "xml.etree.ElementTree",
                "--hidden-import", "cryptography.hazmat.primitives.asymmetric.ec",
                "--hidden-import", "cryptography.x509.oid",
                "--hidden-import", "concurrent.futures.thread",
                "--exclude-module",
                "tkinter",
                "--specpath",
                str(ROOT),
                "--distpath",
                str(stage),
                "--workpath",
                str(stage / "work"),
                "desktop_entry.py",
            ],
            cwd=ROOT,
            check=True,
        )
        folder = stage / APP
        shutil.copytree(stage / "第三方许可", folder / "第三方许可")
        bundle_github(folder)
        if packages:
            from a1risk import plugin_catalog, plugins

            included = folder / "_internal" / "a1risk" / "bundled"
            included.mkdir(parents=True, exist_ok=True)
            known = {item.key for item in plugin_catalog.catalog()} | {"a1_print_board"}
            for package in packages:
                pkg = plugins.inspect_package(package)
                target = included / (pkg.key + ".a1plugin")
                if pkg.key not in known or target.exists() or pkg.manifest["api"] != 2:
                    raise ValueError("请每种工作区插件只提供一个已核对的包")
                target.write_bytes(pkg.raw)
        shutil.copyfile(ROOT / "LICENSE", folder / "LICENSE.txt")
        shutil.copyfile(ROOT / "AI接口.md", folder / "AI接口.md")
        (folder / "使用说明.txt").write_text(
            (ROOT / "便携版使用说明.txt").read_text(encoding="utf-8"), encoding="utf-8-sig"
        )
        from a1risk.updates import MANIFEST, manifest

        (folder / MANIFEST).write_text(json.dumps(manifest(folder,VERSION),ensure_ascii=False), encoding="utf-8")
        with zipfile.ZipFile(stage / archive.name, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    rel = file.relative_to(folder)
                    if "运行数据" in rel.parts or file.suffix.lower() in (
                        ".sqlite",
                        ".sqlite3",
                        ".a1data",
                        ".mp4",
                        ".3mf",
                        ".stl",
                        ".gcode",
                        ".avi",
                        ".log",
                        ".dpapi",
                    ):
                        raise ValueError(f"构建目录意外包含用户数据 {rel}")
                    output.write(file, Path(FOLDER) / rel)
        with zipfile.ZipFile(stage / archive.name) as check:
            if check.testzip() or f"{FOLDER}/{APP}.exe" not in check.namelist():
                raise ValueError("便携包校验失败")
        folder.rename(app_dir)
        (stage / archive.name).rename(archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    print(archive, digest)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin", type=Path, action="append", default=[])
    build(parser.parse_args().plugin)
