"""Run two packaged desktop handoffs with an isolated user, registry, library and process tree."""
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import psutil

from verify_ai_desktop import PROBE, SOURCE
from a1risk import plugins, updates
import migrate_desktop_0120 as migration
from mcp_peer import Client


def copy_release(src, dst):
    info = json.loads((src / updates.MANIFEST).read_text("utf8"))
    for name in (*info["files"], updates.MANIFEST):
        target = dst / name
        assert target.resolve().is_relative_to(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        if name.startswith("_internal/") and src.drive == dst.drive:
            os.link(src / name, target)
        else:
            shutil.copyfile(src / name, target)
    assert updates.check_folder(dst, full=True) == info["version"]
    return dst / updates.EXE


def probe(registry):
    code = PROBE.replace('if (w.root / "done").is_file():', '''if (w.root / "hide").is_file():
            w.hide()
        if (w.root / "draft").is_file():
            page.cart = [1]
        else:
            page.cart = []
        if (w.root / "done").is_file():''').replace('return QWidget()', 'page = QWidget()\n    return page')
    with io.BytesIO() as buf:
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("plugin.json", json.dumps(dict(id="ai_probe", name="Probe", version="1.0.0",
                       description="Isolated test", api=2, ui={"icon":"grid"})))
            z.writestr("plugin/__init__.py", code)
        pkg = plugins.parse(buf.getvalue())
    registry.install(pkg, pkg.digest)


def wait_for(func, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := func():
            return value
        time.sleep(.15)
    raise TimeoutError("handoff timed out")


def test_procs(work):
    return [p for p in psutil.process_iter(["exe", "name"])
            if p.info["name"] == updates.EXE and p.info["exe"] and Path(p.info["exe"]).is_relative_to(work)]


def verify(work, previous, packaged):
    data = work / "data"
    data.mkdir()
    os.environ.update(LOCALAPPDATA=str(work), APPDATA=str(work), USERPROFILE=str(work),
                      QT_QPA_PLATFORM="offscreen", PYINSTALLER_RESET_ENVIRONMENT="1")
    reg = plugins.Registry()
    assert reg.root.resolve().is_relative_to(work)
    probe(reg)
    home = work / "suite"
    old = copy_release(previous, home)
    version = updates.version_of(packaged / updates.EXE)
    new = copy_release(packaged, home / updates.VERSIONS / version)
    for role in (updates.UI, updates.WORKER):
        updates.select(home, role, old)
    receipt = data / ".ai-desktop-update.json"

    def request(name, /, **args):
        return migration.request(new, data, name, **args)

    def result(name, /, **args):
        res = request(name, **args)
        if isinstance(res, dict) and res.get("status") == "running" and res.get("request_id"):
            key = res["request_id"]
            def poll():
                step = request("app.request_status", request_id=key)
                return step if step.get("status") != "running" else None
            job = wait_for(poll)
            assert job["status"] == "completed", job
            res = job["result"]
        assert "error" not in res, (name, res)
        return res

    def handoff_done():
        if receipt.exists():
            record = json.loads(receipt.read_text("utf8"))["response"]
            if record.get("status") != "running":
                return record
        return None

    try:
        process = subprocess.Popen([str(old), "--data", str(data), "--open-plugin", "ai_probe"])
        wait_for(lambda: (data / "ready").exists())
        prior = migration.request(old, data, "app.status")
        print("original", prior, flush=True)
        assert prior["active_plugin"] == "ai_probe" and prior["visible"]
        first = migration.transition(old, data, version, updates.digest(new.parent / updates.MANIFEST))
        print("transition", first, flush=True)
        assert first["status"] == "completed", first
        assert process.wait(timeout=10) == 0
        assert request("app.request_status", request_id=first["request_id"]) == first
        assert set(reg.keys()) == {"ai_probe"}
        status = request("app.status")
        print("handoff status", status, flush=True)
        assert status["version"] == version and status["visible"] and status["active_plugin"] == "ai_probe"
        assert updates.selected(home, updates.WORKER) == old
        (data / "draft").touch()
        time.sleep(.3)
        assert request("app.switch_version", version=version).get("error") == "draft_open"
        (data / "draft").unlink()
        (data / "hide").touch()
        wait_for(lambda: not request("app.status")["visible"])
        (data / "hide").unlink()
        assert result("app.switch_version", version=prior["version"], when="next_launch")["status"] == "next_launch"
        assert updates.selected(home, updates.UI) == old and request("app.status")["version"] == version
        assert result("app.switch_version", version=version)["status"] == "active"
        assert updates.selected(home, updates.UI) == new
        queue, orders = "a1_print_queue", "a1_print_orders"
        catalog = result("plugins.catalog")["plugins"]
        assert catalog and all(item["bundled"] for item in catalog)
        bundled = new.parent / "_internal" / "a1risk" / "bundled"
        board = "a1_print_board"
        newer = (bundled / (board + ".a1plugin")).is_file()
        if newer:
            assert len(catalog) == 1 and board in str(catalog)
        else:
            assert result("plugins.install_catalog", plugin_id=queue)["changed"]
        switchable = board if newer else orders
        package = bundled / (switchable + ".a1plugin")
        assert result("plugins.install", path=str(package), sha256=updates.digest(package))["changed"]
        assert not result("plugins.set_enabled", plugin_id=switchable, enabled=False)["enabled"]
        assert result("plugins.set_enabled", plugin_id=switchable, enabled=True)["enabled"]
        assert result("plugins.remove", plugin_id=switchable)["removed"]
        assert not request("app.status")["visible"]
        print("draft, selectors and plugin lifecycle OK", flush=True)
        if newer:
            assert result("plugins.install_catalog", plugin_id=board)["changed"]
            saved = result("board.project", name="换版验证", request_id="first-project")
            assert saved["saved"] and saved["request_id"] == "first-project", saved
        else:
            saved = result("queue.save_project", name="换版验证")
        listing = "board.overview" if newer else "queue.projects"
        assert "换版验证" in str(result(listing)), saved

        # Repackage only this isolated copy as a higher version. Never publish this archive.
        info = json.loads((new.parent / updates.MANIFEST).read_text("utf8"))
        alt = ".".join(version.split(".")[:2] + [str(int(version.split(".")[2]) + 1)])
        info["version"] = alt
        package = f"{updates.APP}_便携版_v{alt}"
        archive = work / (package + ".zip")
        with zipfile.ZipFile(archive, "w") as z:
            for name in info["files"]:
                z.write(new.parent / name, package + "/" + name)
            z.writestr(package + "/" + updates.MANIFEST, json.dumps(info))
        ticket = request("app.upgrade", path=str(archive), sha256=updates.digest(archive))
        assert ticket.get("request_id") and ticket["status"] == "running", ticket
        completed = wait_for(handoff_done, timeout=65)
        print("native", completed, flush=True)
        assert completed["status"] == "completed" and completed["request_id"] == ticket["request_id"]
        assert request("app.request_status", request_id=ticket["request_id"]) == completed
        after = request("app.status")
        assert after["version"] == alt and not after["visible"] and after["active_plugin"] == "ai_probe", after
        assert updates.selected(home, updates.WORKER) == old
        assert updates.selected(home, updates.UI) == home / updates.VERSIONS / alt / updates.EXE
        # Reading a plugin creates its desktop page. Verify enable/disable before that first read.
        assert result("app.versions")["current"] == alt
        print("hidden update, queue, worker, request status OK", flush=True)
        with Client(new, data) as peer:
            initial = set(peer.catalog())
            assert "app.restart" in initial and "orders.targets" not in initial
            before = peer.notices
            if newer:
                assert "board.tasks" in initial and not any(x.startswith(("queue.", "orders.")) for x in initial)
                assert result("plugins.set_enabled", plugin_id=board, enabled=False)["changed"]
            else:
                assert "queue.jobs" in initial
                assert result("plugins.install_catalog", plugin_id=orders)["changed"]
            peer.changed(before)
            fresh = set(peer.catalog())
            if newer:
                assert "board.tasks" not in fresh and fresh < initial
            else:
                assert "orders.targets" in fresh and fresh > initial
            before = peer.notices
            assert result("plugins.set_enabled", plugin_id=switchable, enabled=newer)["changed"]
            peer.changed(before)
            assert set(peer.catalog()) == initial
            assert "换版验证" in str(result(listing))
            if newer:
                blocked = request("plugins.set_enabled", plugin_id=board, enabled=False)
                assert blocked.get("reason") == "workspace_open", blocked
            before = peer.notices
            ui = updates.selected(home, updates.UI)
            pids = {p.pid for p in test_procs(work) if Path(p.exe()) == ui}
            assert len(pids) == 1, pids
            ticket = peer.call("app.restart")
            assert ticket.get("request_id") and ticket["status"] == "running", ticket
            peer.changed(before)
            reply = peer.call("app.request_status", request_id=ticket["request_id"])
            assert reply["status"] == "completed" and reply["result"]["status"] == "restarted", reply
            assert set(peer.catalog()) == initial and peer.call("app.status") == after
            assert updates.selected(home, updates.WORKER) == old
            assert updates.selected(home, updates.UI) == ui
            assert "换版验证" in str(peer.call(listing))
            pids_after = {p.pid for p in test_procs(work) if Path(p.exe()) == ui}
            assert len(pids_after) == 1 and pids.isdisjoint(pids_after)
            print("MCP single connection, notices", peer.notices, "PID", pids, "->", pids_after, flush=True)
    finally:
        (data / "done").touch()
        try:
            wait_for(lambda: not test_procs(work), timeout=7)
        except TimeoutError:
            for child in test_procs(work):
                if Path(child.exe()).is_relative_to(work) and str(data) in child.cmdline():
                    child.terminate()
                    child.wait(timeout=10)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("previous", type=Path)
    parser.add_argument("release", type=Path)
    args = parser.parse_args()
    base = SOURCE / "build"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix="check-") as work:
        verify(Path(work).resolve(), args.previous.resolve(), args.release.resolve())
