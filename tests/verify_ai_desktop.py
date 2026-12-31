"""Offline release check. Pass desktop_entry.py or the packaged desktop executable."""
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

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from a1risk import plugins

PROBE = """
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget
from pathlib import Path
def open_plugin(context):
    w = context.window
    timer = QTimer(w)
    def check():
        if (w.root / "done").is_file():
            timer.stop()
            w.exit_app()
    timer.timeout.connect(check)
    timer.start(100)
    (w.root / "ready").touch()
    return QWidget()
"""


def verify(exe, packages, work, previous=None):
    env = dict(os.environ, LOCALAPPDATA=str(work), APPDATA=str(work), QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1")
    root = work / "data"
    root.mkdir()
    reg = plugins.Registry(work / "A1PrintRisk" / "plugins-v1")
    with io.BytesIO() as buf:
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("plugin.json", json.dumps(dict(id="ai_probe", name="Probe", version="1.0.0",
                       description="Isolated test", api=2, ui={"icon":"grid"})))
            z.writestr("plugin/__init__.py", PROBE)
        probe = plugins.parse(buf.getvalue())
    reg.install(probe, probe.digest)
    for pkg in (previous or packages):
        package = plugins.inspect_package(pkg)
        reg.install(package, package.digest)
    if previous:
        from a1risk import farm_upgrade, updates
        assert exe.suffix == ".exe"
        approved = {p.key: p.digest for p in map(plugins.inspect_package, packages)}
        farm_upgrade.stage(updates.suite_home(exe), root, exe.parent / "_internal/a1risk/bundled",
                           approved, registry=reg)
        assert all(reg.read(key)[0].manifest["version"] == "2.6.0" for key in farm_upgrade.PAIR)
    cmd = ([sys.executable] if exe.suffix == ".py" else []) + [str(exe), "--data", str(root)]
    def call(*requests, mode="--ai"):
        data = b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in requests)
        p = subprocess.run(cmd + [mode], env=env, input=data, capture_output=True, timeout=25, check=True)
        assert p.stdout, p.stderr[-500:]
        return [json.loads(line) for line in p.stdout.splitlines()]

    server = subprocess.Popen(cmd + ["--open-plugin", "ai_probe"], env=env)
    try:
        for _ in range(150):
            if (root / "ready").exists():
                break
            assert server.poll() is None
            time.sleep(.1)
        assert (root / "ready").exists(), "desktop startup failed"
        if previous:
            receipt = json.loads((reg.root.parent / "farm-update.result.json").read_bytes())
            assert receipt["status"] == "installed", receipt
            assert all(reg.read(key)[0].digest == digest for key, digest in approved.items())
            installed, = call({"name": "plugins.list"})
            assert {p["plugin_id"] for p in installed["plugins"] if p["version"] == "2.6.1"
                    and p["enabled"] and not p["api_error"]} == set(approved), installed
            print("PASS cold activation, both reviewed 2.6.0 -> 2.6.1, no running registry changes", flush=True)
        base = {"jsonrpc": "2.0"}
        init, listing, reply = call(dict(base, id=1, method="initialize"),
            dict(base, method="notifications/initialized"), dict(base, id=2, method="tools/list"),
            dict(base, id=3, method="tools/call", params={"name": "app.status"}), mode="--mcp")
        names = {t["name"] for t in listing["result"]["tools"]}
        print("MCP", len(names), reply["result"]["content"][0]["text"], flush=True)
        assert {"records.list", "devices.list", "collector.start", "queue.jobs", "orders.targets",
                "camera.status", "camera.open", "camera.close", "queue.camera", "queue.preflight"} <= names
        brief, = call({"name": "queue.preflight", "arguments": {"wait_ms": 5000}})
        assert brief["status"] == "completed" and brief["result"]["jobs"] == [], brief
        peek, = call({"method": "tools/list", "params": {"prefix": "camera.", "names_only": True}})
        assert set(peek["tools"]) >= {"camera.status", "camera.open", "camera.close"}
        catalog, saved, projects, jobs, targets, records = call({"name": "plugins.catalog"},
            {"name": "queue.save_project", "arguments": {"name": "临时用例"}}, {"name": "queue.projects"},
            {"name": "queue.jobs"}, {"name": "orders.targets"}, {"name": "records.summary"})
        print("isolated", saved, projects, jobs, str(targets)[:160], records, flush=True)
        assert "临时用例" in str(projects) and "临时用例" in str(targets)
        assert "error" not in records
        if exe.suffix == ".exe":
            assert all(p["bundled"] for p in catalog["plugins"])
        check, = call({"name": "queue.operation", "arguments":{"operation_id": jobs["operation_id"]}})
        assert check["status"] == "completed", check
        descriptors = {t["name"]: t for t in listing["result"]["tools"]}
        assert "queue.plan" not in names
        direct = ("queue.dispatch", "queue.direct_print", "queue.authorize", "queue.clear_beds",
                  "queue.control", "queue.camera", "queue.cancel_job", "orders.draft_clear",
                  "orders.draft_repeat")
        for key in direct:
            spec = descriptors[key]
            assert spec["annotations"]["destructiveHint"] and not spec["annotations"]["readOnlyHint"]
            assert "需本机人工批准" not in spec["description"]
        camera = descriptors["camera.open"]
        assert not camera["annotations"]["readOnlyHint"]
        assert "需本机人工批准" not in camera["description"]
        # This isolated profile has no printers. Invalid targets must fail without opening any UI.
        missing = "studio-123456abcdef"
        checks = [
            ("queue.authorize", {"device_ids": [missing], "enabled": True}),
            ("queue.clear_beds", {"device_ids": [missing]}),
            ("queue.control", {"device_ids": [missing], "action": "light", "params": {"on": True}}),
            ("queue.camera", {"device_id": missing}),
            ("camera.open", {"queue_device_id": missing}),
        ]
        replies = call(*({"name": n, "arguments": a} for n, a in checks))
        assert len(replies) == len(checks)
        for (name, _), result in zip(checks, replies):
            assert not result.get("request_id") and result.get("error") != "awaiting_user", (name, result)
            assert result.get("status") == "failed" or result.get("error"), (name, result)
        print("PASS direct print commands, invalid targets rejected without dialogs", flush=True)
        # No printers or jobs in this isolated profile. Both calls must return without a prompt.
        no_job, invalid_device = call(
            {"name": "queue.dispatch", "arguments": {"job_ids": ["no-such-job"]}},
            {"name": "queue.direct_print", "arguments": {"plate_id": "test", "device_id": "no-such-device"}},
        )
        assert no_job["status"] == "accepted" and "operation_id" in no_job, no_job
        assert invalid_device["status"] == "failed", invalid_device
        outcome, = call({"name": "queue.operation", "arguments": {"operation_id": no_job["operation_id"]}})
        assert outcome["status"] == "failed", outcome
        print("PASS dispatch without approval, no available target", flush=True)
        reg.enable("a1_print_queue", False)
        time.sleep(.7)
        disabled, = call({"name": "queue.projects"})
        assert disabled["error"] == "unknown_tool", disabled
        print("PASS shared project, async result, disabled plugin", flush=True)
    finally:
        (root / "done").touch()
        try:
            server.wait(5)
        except subprocess.TimeoutExpired:
            server.terminate()
            server.wait()
    assert server.returncode == 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host", type=Path)
    parser.add_argument("plugins", type=Path, nargs=2)
    parser.add_argument("--previous", type=Path, nargs=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        verify(args.host.resolve(), args.plugins, Path(folder), args.previous)
