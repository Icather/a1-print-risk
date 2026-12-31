"""Background maintenance of the desktop plugin registry."""

from copy import deepcopy
from dataclasses import dataclass
import os
from pathlib import Path
import re

from . import plugin_catalog, plugins
from .ai_protocol import validate
from .ai_updates import farm_change_block
from .ai_records_io import local_path


_INSTALL = "plugins.install"
_CATALOG = "plugins.install_catalog"
_ENABLE = "plugins.set_enabled"
_REMOVE = "plugins.remove"
_INSTALLS = (_INSTALL, _CATALOG)
_FARM = {"a1_print_queue", "a1_print_orders"}
_KEY = {"type": "string", "minLength": 3, "maxLength": 48, "pattern": r"^[a-z][a-z0-9_]{2,47}$"}
_SHA256 = r"[0-9a-fA-F]{64}"


def _tool(description, properties, required, *, worker=False):
    spec = {
        "description": description,
        "mode": "write",
        "external": True,
        "inputSchema": {
            "type": "object", "properties": properties, "required": required, "additionalProperties": False,
        },
    }
    if worker:
        spec["worker"] = True
    return spec


_TOOLS = {
    _INSTALL: _tool(
        "后台安装或更新可信的本机插件包。需提供 SHA-256，或在安装包同目录放置同名校验文件。",
        {
            "path": {"type": "string", "minLength": 1, "maxLength": 1024,
                     "description": "本机 .a1plugin 文件的绝对路径。"},
            "sha256": {"type": "string", "minLength": 64, "maxLength": 64, "pattern": "^" + _SHA256 + "$",
                       "description": "可信来源提供的 SHA-256。省略时读取同目录的 .a1plugin.sha256 或 .sha256。"},
        },
        ["path"], worker=True,
    ),
    _CATALOG: _tool(
        "后台安装或更新内置目录的插件。优先使用随附包，其余项目只从目录固定的 GitHub 发布下载并校验。",
        {"plugin_id": _KEY}, ["plugin_id"], worker=True,
    ),
    _ENABLE: _tool("后台启用或停用指定插件。插件以当前用户权限运行。",
                   {"plugin_id": _KEY, "enabled": {"type": "boolean"}}, ["plugin_id", "enabled"]),
    _REMOVE: _tool("后台卸载指定插件，保留本机数据。", {"plugin_id": _KEY}, ["plugin_id"]),
}


@dataclass(frozen=True)
class Prepared:
    package: plugins.Package
    approved_digest: str
    source: str


def ai_tools():
    return [dict(name=name, **deepcopy(spec)) for name, spec in _TOOLS.items()]


def _arguments(name, args):
    if name not in _TOOLS:
        return {"error": "unknown_tool"}
    try:
        validate(args, _TOOLS[name]["inputSchema"])
        if "plugin_id" in args:
            plugins._check_id(args["plugin_id"])
    except (ValueError, OverflowError):
        return {"error": "invalid_arguments"}
    return None


def _local_package_path(value, extension):
    if os.name == "nt":
        from ctypes import windll

        anchor = Path(value).anchor
        if not re.fullmatch(r"[A-Za-z]:\\", anchor) or windll.kernel32.GetDriveTypeW(anchor) not in (2, 3, 6):
            raise ValueError("需要本机磁盘路径")
    return local_path(value, extensions=(extension,))


def _checksum(path):
    found = set()
    for sidecar in (path.with_suffix(path.suffix + ".sha256"), path.with_suffix(".sha256")):
        if not sidecar.exists():
            continue
        file = _local_package_path(sidecar, ".sha256")
        with file.open("rb") as stream:
            value = stream.read(4097)
        if len(value) > 4096:
            raise ValueError("校验文件过长")
        match = re.fullmatch(rf"({_SHA256})(?:[ \t]+\*?([^\r\n]+))?", value.decode("utf-8-sig").strip())
        if not match or (match[2] and os.path.normcase(match[2]) != os.path.normcase(path.name)):
            raise ValueError("校验文件格式无效")
        found.add(match[1].lower())
    if len(found) > 1:
        raise ValueError("两个校验文件内容不同")
    return next(iter(found), None)


def prepare(name, args):
    """Read and verify an install package without calling any Qt or registry API."""
    if error := _arguments(name, args):
        return error
    if name == _CATALOG:
        key = args["plugin_id"]
        try:
            release = next((item for item in plugin_catalog.catalog() if item.key == key), None)
            if release is None:
                return {"error": "plugin_not_found", "plugin_id": key}
            package = plugin_catalog.download(release)
        except Exception:
            return {"error": "catalog_package_unavailable", "plugin_id": key}
        return Prepared(package, release.digest, "bundled" if release.bundled else "catalog")
    if name != _INSTALL:
        return {"error": "unknown_tool"}
    try:
        path = _local_package_path(args["path"], ".a1plugin")
    except (OSError, ValueError):
        return {"error": "invalid_package_path", "message": "请提供可读取的本机插件包绝对路径。"}
    try:
        digest = args["sha256"].lower() if "sha256" in args else _checksum(path)
    except (OSError, ValueError):
        return {"error": "invalid_checksum", "message": "同名校验文件无法读取、格式有误或内容冲突。"}
    if digest is None:
        return {"error": "checksum_required", "message": "请提供 SHA-256 或同名校验文件。"}
    try:
        package = plugins.inspect_package(path)
    except (OSError, ValueError):
        return {"error": "invalid_package", "message": "插件包无法读取或未通过格式校验。"}
    if package.digest != digest:
        return {"error": "checksum_mismatch", "message": "插件包与提供的 SHA-256 不一致。"}
    return Prepared(package, digest, "local")


def _result(package, enabled, *, changed, **extra):
    return {"status": "completed", "plugin_id": package.key, "version": package.manifest["version"],
            "sha256": package.digest, "enabled": enabled, "changed": changed, **extra}


def _busy(key, reason):
    return {"error": "plugin_busy", "plugin_id": key, "reason": reason}


def _close_for_change(ext, key):
    if reason := ext.background_change_block(key):
        return _busy(key, reason)
    if key in _FARM:
        if reason := farm_change_block(ext, key):
            return _busy(key, reason)
    elif key in ext.opened:
        return _busy(key, "workspace_open")
    if key in ext.opened and not ext.close_page(key, quiet=True, background=True):
        return _busy(key, "workspace_close_refused")
    return None


def _apply(window, name, args, prepared=None):
    if getattr(window, "_background_update", None):
        return {"error": "update_in_progress"}
    ext = window.extensions
    registry = ext.registry
    key = prepared.package.key if prepared else args["plugin_id"]
    try:
        exists = key in registry.keys()
        current, enabled = None, None
        if exists:
            try:
                current, enabled = registry.read(key)
            except (ValueError, FileNotFoundError):
                if name == _ENABLE:
                    return {"error": "installed_package_invalid", "plugin_id": key}

        if name == _REMOVE and not exists:
            return {"status": "completed", "plugin_id": key, "removed": False, "changed": False}
        if name == _ENABLE and not exists:
            return {"error": "plugin_not_found", "plugin_id": key}
        if name == _ENABLE and enabled == args["enabled"]:
            return _result(current, enabled, changed=False)
        if prepared:
            target = prepared.package
            if current and name == _CATALOG:
                current_version = tuple(map(int, current.manifest["version"].split(".")))
                target_version = tuple(map(int, target.manifest["version"].split(".")))
                if current_version > target_version:
                    return _result(current, enabled, changed=False, reason="newer_version_installed")
            if current and current.digest == target.digest and enabled:
                return _result(current, True, changed=False, source=prepared.source)

        requires_close = (name == _REMOVE or (name == _ENABLE and not args["enabled"])
                          or (prepared and (not current or current.digest != prepared.package.digest)))
        if requires_close:
            if error := _close_for_change(ext, key):
                return error
        elif reason := ext.background_change_block(key):
            return _busy(key, reason)

        if name == _REMOVE:
            registry.uninstall(key)
            result = {"status": "completed", "plugin_id": key, "removed": True, "changed": True}
        elif name == _ENABLE:
            registry.enable(key, args["enabled"])
            result = _result(current, args["enabled"], changed=True)
        else:
            registry.install(prepared.package, prepared.approved_digest)
            result = _result(prepared.package, True, changed=True, source=prepared.source)
        ext.watch()
        ext.reload(preserve_open=True)
        return result
    except Exception:
        return {"error": "plugin_change_failed", "plugin_id": key,
                "message": "插件操作未完成，请查询本机插件状态后再重试。"}


def finish(window, name, args, prepared):
    """Apply a worker's verified package on the Qt thread and return a JSON result."""
    if isinstance(prepared, dict):
        return prepared
    if getattr(window, "exiting", False):
        return {"error": "desktop_unavailable"}
    if not isinstance(prepared, Prepared) or name not in _INSTALLS:
        return {"error": "invalid_prepared_package"}
    if name == _CATALOG and prepared.package.key != args["plugin_id"]:
        return {"error": "invalid_prepared_package"}
    return _apply(window, name, args, prepared)


def ai_call(window, name, args):
    if error := _arguments(name, args):
        return error
    if getattr(window, "exiting", False):
        return {"error": "desktop_unavailable"}
    if name in _INSTALLS:
        return finish(window, name, args, prepare(name, args))
    return _apply(window, name, args)
