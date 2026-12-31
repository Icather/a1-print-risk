"""Exercise legacy confirm-mode calls through the actual desktop, entirely offline."""
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile

from verify_ai_desktop import PROBE, plugins

EXTRA = """
from PySide6.QtWidgets import QApplication
def ai_tools(plugin_id):
    return [dict(name="proof.apply", description="Offline test", mode="confirm",
                 inputSchema={"type":"object","required":["enabled"],"additionalProperties":False,
                              "properties":{"enabled":{"type":"boolean"}}})]

def ai_call(page, name, args):
    page.calls = getattr(page, "calls", 0) + 1
    if page.calls == 3:
        ext = page.window().extensions
        ext.launch("a1_print_board")
        board = ext.opened["a1_print_board"]
        board.create_project()
        page.editor = board.dialog
        page.editor.name.setText("未保存的项目名")
    if page.calls == 4:
        active = QApplication.activeModalWidget() is page.editor
        draft = page.editor.name.text()
        page.editor.reject()
        return dict(draft=draft, modal=active)
    return dict(calls=page.calls, enabled=args["enabled"], modal=bool(QApplication.activeModalWidget()))
"""


def check(exe, work, board_path=None):
    root = work / "data"
    root.mkdir()
    env = dict(os.environ, LOCALAPPDATA=str(work), APPDATA=str(work), QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    reg = plugins.Registry(work / "A1PrintRisk" / "plugins-v1")
    with io.BytesIO() as buf:
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("plugin.json", json.dumps(dict(id="direct_probe", name="Test", version="1.0.0",
                       description="Isolated test", api=2, ui={"icon": "grid"})))
            z.writestr("plugin/__init__.py", PROBE + EXTRA)
        probe = plugins.parse(buf.getvalue())
    reg.install(probe, probe.digest)
    expected_plugins = {probe.key}
    if board_path:
        board = plugins.inspect_package(board_path)
        assert board.key == "a1_print_board"
        reg.install(board, board.digest)
        expected_plugins.add(board.key)
    command = ([sys.executable] if exe.suffix == ".py" else []) + [str(exe), "--data", str(root)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def call(*requests, mode="--ai"):
        data = b"".join(json.dumps(r).encode() + b"\n" for r in requests)
        proc = subprocess.run(command + [mode], env=env, input=data, capture_output=True,
                              creationflags=flags, timeout=25, check=True)
        assert proc.stdout, proc.stderr[-500:]
        return [json.loads(line) for line in proc.stdout.splitlines()]

    server = subprocess.Popen(command + ["--open-plugin", probe.key], env=env, creationflags=flags)
    try:
        for _ in range(240):
            if (root / "ready").exists():
                break
            assert server.poll() is None, "desktop exited early"
            time.sleep(.1)
        assert (root / "ready").exists(), "isolated desktop did not start"
        status, installed, listing, invalid, applied = call(
            {"name": "app.status"}, {"name": "plugins.list"},
            {"method": "tools/list", "params": {"prefix": "proof."}},
            {"name": "proof.apply", "arguments": {"enabled": "no"}},
            {"name": "proof.apply", "arguments": {"enabled": True}, "wait_ms": 4000})
        assert status["active_plugin"] == probe.key, status
        assert {item["plugin_id"] for item in installed["plugins"]} == expected_plugins, installed
        spec, = listing["tools"]
        assert spec["annotations"]["destructiveHint"] and "app.request_status" in spec["description"]
        assert "批准" not in spec["description"]
        assert invalid["error"] == "invalid_arguments", invalid
        assert applied["status"] == "completed", applied
        assert applied["result"] == dict(calls=1, enabled=True, modal=False), applied
        query = {"name": "app.request_status", "arguments": {"request_id": applied["request_id"]}}
        one, two, submitted = call(query, query, {"name": "proof.apply", "arguments": {"enabled": False}})
        assert one == two == applied
        assert submitted["status"] == "running" and submitted["request_id"] != applied["request_id"]
        result, = call({"name": "app.request_status", "arguments": {"request_id": submitted["request_id"]},
                        "wait_ms": 4000})
        assert result["status"] == "completed", result
        assert result["result"] == dict(calls=2, enabled=False, modal=False), result
        base = {"jsonrpc": "2.0"}
        replies = call(dict(base, id=1, method="initialize"), dict(base, method="notifications/initialized"),
                       dict(base, id=2, method="tools/list"), mode="--mcp")
        tools = next(r["result"]["tools"] for r in replies if r.get("id") == 2)
        assert next(t for t in tools if t["name"] == "proof.apply") == spec
        assert "须在套件内完成" not in next(t["description"] for t in tools if t["name"] == "app.request_status")
        print("PASS", status["version"], "CLI + MCP / 2 calls / no dialog / invalid input rejected / stable receipts")
        if board_path:
            create = {"name": "board.project", "arguments": {"name": "进度核对", "request_id": "probe-one"}}
            project, = call(create)
            assert project.get("saved"), project
            state, = call({"name": "board.overview"})
            item, = state["projects"]
            opened, = call({"name": "proof.apply", "arguments": {"enabled": True}, "wait_ms": 4000})
            assert opened["result"]["modal"], opened
            update = {"name": "board.project", "arguments": {"project_id": item["id"], "revision": item["revision"],
                      "next_step": "进度已更新", "request_id": "probe-two"}}
            first, replay, state, editor = call(update, update, {"name": "board.overview"},
                {"name": "proof.apply", "arguments": {"enabled": False}, "wait_ms": 4000})
            assert first.get("saved") and not first["replayed"] and replay.get("replayed"), (first, replay)
            saved, = state["projects"]
            assert saved["revision"] == item["revision"] + 1 and saved["next_step"] == "进度已更新"
            assert editor["result"] == {"draft": "未保存的项目名", "modal": True}, editor
            print("PASS", board.manifest["version"], "open board editor / background change / replay / draft retained")
    finally:
        (root / "done").touch()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.terminate()
            server.wait(timeout=5)
            raise
    assert server.returncode == 0, server.returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("exe", type=Path)
    parser.add_argument("--board", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        check(args.exe.resolve(strict=True), Path(directory), args.board)
