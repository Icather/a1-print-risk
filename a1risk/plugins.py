"""Versioned local extensions. Reading an archive never executes its code."""

from __future__ import annotations

import hashlib
import importlib
import importlib.abc
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

API = 2
GLYPHS = {"puzzle", "layers", "send", "grid", "chart", "box", "tune", "book", "clock", "check"}
MAX_SIZE = 8 * 1024 * 1024
ID = re.compile(r"[a-z][a-z0-9_]{2,47}")
MODULE = re.compile(r"plugin/([a-z_][a-z0-9_]*)\.py")
ENTRY = "plugin/__init__.py"


def user_plugins():
    """Trust is specific to this OS user. Do not discover code in imported data."""
    base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "A1PrintRisk" / "plugins-v1"


def _check_id(value):
    if (
        not isinstance(value, str)
        or not ID.fullmatch(value)
        or re.fullmatch(r"con|aux|nul|prn|lpt\d|com\d", value)
    ):
        raise ValueError("插件标识无效")
    return value


@dataclass(frozen=True)
class Package:
    manifest: dict
    digest: str
    raw: bytes
    sources: dict

    @property
    def key(self):
        return self.manifest["id"]

    def open(self, context):
        return self.module().open_plugin(context)

    def module(self):
        name = "_a1ext_" + self.key + "_" + self.digest
        if name not in sys.modules:
            loader = _Loader(name, self.sources)
            sys.meta_path.insert(0, loader)
            try:
                module = importlib.import_module(name)
                if not callable(getattr(module, "open_plugin", None)):
                    raise ValueError("插件没有提供 open_plugin(context) 入口")
            except BaseException:
                sys.meta_path.remove(loader)
                for key in list(sys.modules):
                    if key == name or key.startswith(name + "."):
                        del sys.modules[key]
                raise
        return sys.modules[name]


class _Loader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Only import the exact, approved bytes. Never extract files or extend sys.path."""

    def __init__(self, name, sources):
        self.name = name
        self.sources = {name if k == "__init__" else name + "." + k: v for k, v in sources.items()}

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.sources:
            return importlib.util.spec_from_loader(fullname, self, is_package=fullname == self.name)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__file__ = f"<{module.__name__}>"
        exec(
            compile(self.sources[module.__name__], module.__file__, "exec", dont_inherit=True),
            module.__dict__,
        )


def parse(raw):
    if not 0 < len(raw) <= MAX_SIZE:
        raise ValueError("插件包为空或超过 8 MiB")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            files = z.infolist()
            if len(files) > 128 or sum(i.file_size for i in files) > MAX_SIZE:
                raise ValueError("插件包超过文件或解压大小限制")
            sources, manifest, seen = {}, None, set()
            for i in files:
                name = i.filename
                if (
                    name in seen
                    or i.orig_filename != name
                    or i.flag_bits & 1
                    or i.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                    or (i.external_attr >> 16) & 0o170000 not in (0, 0o100000)
                ):
                    raise ValueError("插件包包含重名、链接或不支持的条目")
                seen.add(name)
                if name == "plugin.json" and i.file_size <= 8192:
                    manifest = json.loads(z.read(i).decode("utf-8"))
                elif match := MODULE.fullmatch(name):
                    sources[match[1]] = z.read(i).decode("utf-8")
                else:
                    raise ValueError("插件包只允许清单和 plugin 目录内的 Python 模块")
    except (zipfile.BadZipFile, EOFError, RuntimeError, UnicodeError, RecursionError) as exc:
        raise ValueError("插件包损坏") from exc
    if not isinstance(manifest, dict) or ENTRY not in seen:
        raise ValueError("缺少插件清单或入口")
    base = {"api", "id", "name", "version", "description"}
    version = manifest.get("api")
    if type(version) is not int or version not in (1, API):
        raise ValueError("此插件需要其他版本的接口")
    if set(manifest) != (base if version == 1 else base | {"ui"}):
        raise ValueError("插件清单字段有误")
    if version == 2:
        ui = manifest["ui"]
        if not isinstance(ui, dict) or not set(ui) <= {"icon", "order", "prediction", "formats"}:
            raise ValueError("请检查插件工作区配置")
        if not isinstance(ui.get("icon"), str) or ui["icon"] not in GLYPHS:
            raise ValueError("请选择支持的入口图标")
        rank = ui.get("order", 100)
        if type(rank) is not int or not 0 <= rank <= 9999:
            raise ValueError("请填写有效的导航顺序")
        if "prediction" in ui:
            value = ui["prediction"]
            if (
                not isinstance(value, str)
                or not value.strip()
                or not value.isprintable()
                or len(value) > 16
                or any(c in value for c in "<>&")
            ):
                raise ValueError("预测页按钮名称无效")
        if "formats" in ui and (
            "prediction" not in ui
            or not isinstance(ui["formats"], list)
            or not 1 <= len(ui["formats"]) <= 2
            or any(v not in (".3mf", ".gcode") for v in ui["formats"])
        ):
            raise ValueError("预测页文件类型无效")
    _check_id(manifest["id"])
    if not isinstance(manifest["version"], str) or not re.fullmatch(
        r"\d{1,5}\.\d{1,5}\.\d{1,5}", manifest["version"], re.ASCII
    ):
        raise ValueError("插件版本号无效")
    for field, limit in (("name", 32), ("description", 180)):
        value = manifest[field]
        if (
            not isinstance(value, str)
            or not value.strip()
            or not value.isprintable()
            or len(value) > limit
            or any(c in value for c in "<>&")
        ):
            raise ValueError("插件名称或说明无效")
    return Package(manifest, hashlib.sha256(raw).hexdigest(), raw, sources)


def inspect_package(path):
    with Path(path).open("rb") as f:
        return parse(f.read(MAX_SIZE + 1))


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        source = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            source.unlink(missing_ok=True)
            raise
    try:
        source.replace(path)
    finally:
        source.unlink(missing_ok=True)


class Registry:
    def __init__(self, root=None):
        self.root = Path(root or user_plugins())

    def keys(self):
        return sorted(p.stem for p in self.root.glob("*.json") if ID.fullmatch(p.stem))

    def _record(self, key):
        record = json.loads((self.root / (_check_id(key) + ".json")).read_text(encoding="utf-8"))
        if (
            not isinstance(record, dict)
            or type(record.get("enabled")) is not bool
            or not isinstance(record.get("digest"), str)
            or not re.fullmatch("[0-9a-f]{64}", record["digest"])
        ):
            raise ValueError("安装记录损坏")
        return record

    def read(self, key):
        record = self._record(key)
        package = inspect_package(self.root / (key + "." + record["digest"] + ".a1plugin"))
        if package.digest != record["digest"] or package.key != key:
            raise ValueError("插件与批准安装的内容不一致，请重新安装")
        return package, record["enabled"]

    def install(self, package, approved_digest):
        package = parse(package.raw)
        if package.digest != approved_digest:
            raise ValueError("待安装文件与确认内容不一致")
        key = package.key
        _atomic(self.root / (key + "." + package.digest + ".a1plugin"), package.raw)
        self._write(key, package.digest, True)
        self._prune(key, package.digest)

    def _write(self, key, digest, enabled):
        data = json.dumps({"digest": digest, "enabled": bool(enabled)})
        _atomic(self.root / (_check_id(key) + ".json"), data.encode())

    def enable(self, key, value):
        package, _ = self.read(key)
        self._write(key, package.digest, value)

    def _prune(self, key, keep=""):
        for p in self.root.glob(key + ".*.a1plugin"):
            digest = p.name.split(".")[1]
            if digest != keep and re.fullmatch(key + r"\.[0-9a-f]{64}\.a1plugin", p.name):
                p.unlink(missing_ok=True)

    def uninstall(self, key):
        (self.root / (_check_id(key) + ".json")).unlink(missing_ok=True)
        self._prune(key)

    def launch(self, key, context):
        package, enabled = self.read(key)
        if not enabled:
            raise ValueError("此插件已停用")
        return package.open(context)
