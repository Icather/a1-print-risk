"""Offline, packaged ZIP handoff with an already printing synthetic farm job."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import zipfile
from contextlib import closing

from verify_background_update import SOURCE, copy_release, migration, probe, test_procs, wait_for
from a1risk import farm_upgrade, plugins, updates


def verify(work, previous, release, archive):
    data = work / "测试库"
    data.mkdir()
    os.environ.update(LOCALAPPDATA=str(work), APPDATA=str(work), USERPROFILE=str(work),
                      QT_QPA_PLATFORM="offscreen", PYINSTALLER_RESET_ENVIRONMENT="1")
    registry = plugins.Registry()
    assert registry.root.resolve().is_relative_to(work)
    probe(registry)
    home = work / "suite"
    old = copy_release(previous, home)
    assert updates.version_of(old) == "0.16.0"
    version = updates.version_of(release / updates.EXE)
    for role in (updates.UI, updates.WORKER):
        updates.select(home, role, old)
    target = home / updates.VERSIONS / version / updates.EXE
    for key in farm_upgrade.PAIR:
        pkg = plugins.inspect_package(home / "_internal" / "a1risk" / "bundled" / (key + ".a1plugin"))
        registry.install(pkg, pkg.digest)
    bundled = release / "_internal" / "a1risk" / "bundled"
    approved = {k: updates.digest(bundled / (k + ".a1plugin")) for k in farm_upgrade.PAIR}
    farm_upgrade.stage(home, data, bundled, approved, registry=registry)
    dbpath = data / "插件数据" / "a1_local_farm" / "farm.sqlite3"

    def call(name, **args):
        return migration.request(old, data, name, **args)

    def finish(ticket):
        assert ticket.get("request_id") and ticket["status"] == "running", ticket
        code = ticket["request_id"]
        def check():
            try:
                result = json.loads((data / ".ai-desktop-update.json").read_bytes())["response"]
            except (OSError, KeyError, ValueError):
                return None
            return result if result["request_id"] == code and result["status"] != "running" else None
        receipt = wait_for(check, timeout=85)
        assert receipt["status"] == "completed", receipt
        assert call("app.request_status", request_id=code) == receipt
        return receipt["result"]

    def farm_row():
        with closing(sqlite3.connect(dbpath)) as db:
            return db.execute("SELECT * FROM runs WHERE id='offline-test-run'").fetchone()

    try:
        process = subprocess.Popen([str(old), "--data", str(data), "--open-plugin", "ai_probe"])
        wait_for(lambda: (data / "ready").exists())
        (data / "hide").touch()
        wait_for(lambda: call("app.status").get("visible") is False)
        (data / "hide").unlink()
        assert "error" not in call("queue.projects")
        assert dbpath.is_file() and dbpath.resolve().is_relative_to(work)
        with closing(sqlite3.connect(dbpath)) as db, db:
            assert not db.execute("SELECT * FROM jobs").fetchone()
            db.execute("INSERT INTO jobs VALUES('fixture','dummy','离线测试',1,0,1,'[]','','{}','held',1,'')")
            db.execute("INSERT INTO runs VALUES('offline-test-run','fixture','simulated','printing',1,0,"
                       "'wifi',1,NULL,NULL,2,3,'A1TEST','offline.3mf','',4)")
        before = farm_row()
        assert before is not None
        assert call("app.restart").get("error") == "farm_device_session_active"
        staged = finish(call("app.upgrade", path=str(archive), when="next_launch"))
        assert staged["status"] == "next_launch" and staged["version"] == version
        assert updates.selected(home, updates.UI) == target
        print("old host staged ZIP by path with job in progress", flush=True)
        result = migration.transition(old, data, version, updates.digest(release / updates.MANIFEST))
        assert result["status"] == "completed", result
        assert process.wait(timeout=10) == 0 and farm_row() == before
        assert call("app.status")["version"] == version and not call("app.status")["visible"]
        assert set(registry.keys()) == {"ai_probe", *farm_upgrade.PAIR}
        assert all(registry.read(k)[0].digest == approved[k] for k in farm_upgrade.PAIR)
        assert updates.selected(home, updates.WORKER) == old
        assert dbpath.with_name("管理会话.lock").is_file()
        print("handoff: hidden, both plugins up to date, farm row and worker unchanged", flush=True)

        # Only the temporary registry and test archive see this synthetic higher version.
        info = json.loads((release / updates.MANIFEST).read_bytes())
        v = version.split(".")
        v[-1] = str(int(v[-1]) + 1)
        alt = info["version"] = ".".join(v)
        label = f"{updates.APP}_便携版_v{alt}"
        zpath = work / "离线升级 包.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            for name in info["files"]:
                z.write(release / name, label + "/" + name)
            z.writestr(label + "/" + updates.MANIFEST, json.dumps(info))
        zpath.with_suffix(".zip.sha256").write_text(updates.digest(zpath), encoding="ascii")
        # The normal API must decline an unresolved command, even in the new version.
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("UPDATE runs SET state='unknown' WHERE id='offline-test-run'")
        blocked = call("app.upgrade", path=str(zpath))
        assert blocked.get("error") == "farm_unconfirmed_run" and "request_id" not in blocked, blocked
        assert updates.selected(home, updates.UI) == target
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("UPDATE runs SET state='printing' WHERE id='offline-test-run'")
        final = finish(call("app.upgrade", path=str(zpath)))
        assert final["status"] == "active" and final["version"] == alt, final
        status = call("app.status")
        assert status["version"] == alt and not status["visible"] and not status["busy"], status
        assert farm_row() == before and updates.selected(home, updates.WORKER) == old
        assert updates.version_of(updates.selected(home, updates.UI)) == alt
        assert dbpath.with_name("管理会话.lock").is_file()
        print("PASS: no foreground, unknown blocked, path-only ZIP restarted, queue retained", flush=True)
    finally:
        (data / "done").touch()
        try:
            wait_for(lambda: not test_procs(work), timeout=9)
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
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=SOURCE / "build", prefix="ai-path-") as temp:
        verify(Path(temp).resolve(), args.previous.resolve(), args.release.resolve(), args.archive.resolve())
