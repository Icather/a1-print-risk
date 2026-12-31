"""One-time background handoff for older desktop builds to an installed successor.

Uses the old desktop's documented, per-user API 2 extension registry. Nothing is downloaded.
The temporary extension only accepts an explicit request for the exact staged release.
"""
import argparse
import io
import json
from pathlib import Path
import secrets
import subprocess
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from a1risk import updates, plugins

LEGACY = ("0.12.0", "0.12.1")
BEFORE_FARM_HANDOFF = ("0.16.0", "0.16.1", "0.16.2", "0.16.3")


def supported_source(version, home, target):
    # These builds already install ZIPs. Only hand off to the exact newer
    # release selected by their own updater, never to an arbitrary executable.
    return version in LEGACY or (
        version in BEFORE_FARM_HANDOFF and updates.version_tuple(updates.version_of(target)) >= (0, 16, 4)
        and updates.selected(home, updates.UI) == target
    )


ENTRY = '''from pathlib import Path
from PySide6.QtWidgets import QWidget
from a1risk import updates
from . import ai_updates

def open_plugin(context):
    page = QWidget()
    page.owner = context.window
    return page

def ai_tools(plugin_id):
    return [{"name": "migration.switch_desktop", "mode": "write",
             "description": "为当前旧版执行一次指定套件的后台升级",
             "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]

def ai_call(page, name, args):
    if (name != "migration.switch_desktop" or args or updates.version_of() != SOURCE_VERSION
            or str(page.owner.root.resolve()) != DATA or str(updates.suite_home()) != HOME):
        return {"error": "different_desktop"}
    target = updates.resolve_version(updates.suite_home(), TARGET)
    if STAGED_ONLY and updates.selected(updates.suite_home(), updates.UI) != target:
        return {"error": "changed_selection"}
    if updates.digest(target.parent / updates.MANIFEST) != DIGEST:
        return {"error": "different_package"}
    return ai_updates.ai_call(page.owner, "app.switch_version", {"version": TARGET})
'''


def package(key, data, home, version, digest, source_version):
    manifest = {"api": 2, "id": key, "version": "1.0.0", "name": "旧版界面交接",
                "description": "一次性切换到已核对的本机界面版本，交接后移除", "ui": {"icon": "grid"}}
    body = ENTRY + f"\nDATA={str(data)!r}\nHOME={str(home)!r}\nTARGET={version!r}\nDIGEST={digest!r}\n"
    body += f"SOURCE_VERSION={source_version!r}\nSTAGED_ONLY={source_version in BEFORE_FARM_HANDOFF!r}\n"
    with io.BytesIO() as raw:
        with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("plugin.json", json.dumps(manifest, ensure_ascii=False))
            archive.writestr("plugin/__init__.py", body)
            archive.writestr("plugin/ai_updates.py", (ROOT / "a1risk" / "ai_updates.py").read_bytes())
        return plugins.parse(raw.getvalue())


def request(exe, data, name, /, **args):
    raw = json.dumps({"name": name, "arguments": args}).encode("utf8") + b"\n"
    run = subprocess.run([str(exe), "--data", str(data), "--ai"], input=raw,
                         capture_output=True, check=True, timeout=22)
    return json.loads(run.stdout)


def transition(old, data, target_version, manifest_digest):
    old, data = old.resolve(), data.resolve()
    home = updates.suite_home(old)
    if updates.version_tuple(target_version) < (0, 12, 2):
        raise ValueError("目标版本不支持后台交接")
    target = updates.resolve_version(home, target_version)
    if (updates.check_folder(target.parent, full=True) != target_version
            or updates.digest(target.parent / updates.MANIFEST) != manifest_digest):
        raise ValueError("本机版本与指定清单不符")
    current = request(old, data, "app.status")
    if current.get("version") == target_version:
        return {"status": "active", "version": target_version}
    if (not supported_source(current.get("version"), home, target) or current.get("busy")
            or updates.resolve_version(home, current["version"]) != old):
        raise ValueError("旧界面不可用或正在处理其他操作")
    registry = plugins.Registry()
    key = "desktop_handoff_" + secrets.token_hex(5)
    pkg = package(key, data, home, target_version, manifest_digest, current["version"])
    if key in registry.keys():
        raise ValueError("临时插件标识重复")
    registry.install(pkg, pkg.digest)
    try:
        for _ in range(12):
            time.sleep(.3)
            items = request(old, data, "plugins.list").get("plugins", [])
            if any(p["plugin_id"] == key and p["enabled"] and not p["api_error"] for p in items):
                break
        else:
            raise RuntimeError("旧窗口未加载兼容接口")
        ticket = request(old, data, "migration.switch_desktop")
        if not ticket.get("request_id"):
            return ticket
        print("Background handoff", ticket["status"], flush=True)
        receipt = data / ".ai-desktop-update.json"
        for _ in range(360):
            time.sleep(.25)
            try:
                result = json.loads(receipt.read_text(encoding="utf8"))["response"]
            except (KeyError, ValueError, OSError):
                continue
            if result.get("request_id") != ticket["request_id"]:
                raise RuntimeError("交接单号已变化")
            if result.get("status") != "running":
                if result.get("status") == "completed":
                    status = request(target, data, "app.status")
                    if status.get("version") != target_version:
                        raise RuntimeError("未核实新窗口")
                return result
        raise TimeoutError("未收到换版回执，请先核实状态")
    finally:
        if key in registry.keys() and registry.read(key)[0].digest == pkg.digest:
            registry.uninstall(key)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-exe", required=True, type=Path)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    opts = parser.parse_args()
    reply = transition(opts.from_exe, opts.data, opts.version, opts.manifest_sha256.lower())
    print(json.dumps(reply, ensure_ascii=False))
    if reply.get("status") not in ("active", "completed"):
        raise SystemExit(1)
