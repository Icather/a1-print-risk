"""A UI update uses no recording lock and never touches the worker's files."""

import hashlib
import json
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from a1risk import updates
from a1risk.privacy import paused


def build(folder, version):
    (folder / "_internal").mkdir(parents=True)
    (folder / updates.EXE).write_bytes(b"fixture-" + version.encode())
    (folder / "_internal" / "dependencies.bin").write_bytes(b"library")
    (folder / updates.MANIFEST).write_text(
        json.dumps(updates.manifest(folder, version)), encoding="utf8"
    )


class PortableUpdates(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "portable"
        build(self.home, "0.8.0")
        version = "0.9.0"
        src = self.base / f"{updates.APP}_便携版_v{version}"
        build(src, version)
        self.zip = self.base / "upgrade.zip"
        with zipfile.ZipFile(self.zip, "w") as z:
            for f in src.rglob("*"):
                if f.is_file():
                    z.write(f, f.relative_to(self.base))

    def test_recording_continues_while_switching_frontend(self):
        root = self.home / "运行数据"
        root.mkdir()
        sequence = []
        ready = threading.Event()
        keep_running = threading.Event()

        def recorder():
            with (root / "设备采集.lock").open("ab") as lock:
                for i in range(101):
                    if i == 5:
                        ready.set()
                        self.assertTrue(keep_running.wait(5))
                    self.assertFalse(paused(root))
                    self.assertFalse((root / "停止设备采集").exists())
                    sequence.append(i)
                    lock.write(bytes([i]))
                    lock.flush()
                    time.sleep(0.001)

        worker = threading.Thread(target=recorder)
        worker.start()
        self.addCleanup(worker.join, 8)
        self.assertTrue(ready.wait(5))
        try:
            keep_running.set()
            target = updates.stage(self.zip, self.home, "0.8.0")
            updates.select(self.home, updates.UI, target)
            self.assertEqual(updates.selected(self.home, updates.UI), target)
            self.assertEqual(
                updates.selected(self.home, updates.WORKER), self.home / updates.EXE
            )
            self.assertEqual(updates.suite_home(target), self.home)
            self.assertEqual(updates.stage(self.zip, self.home, "0.8.0"), target)
            self.assertEqual((self.home / updates.EXE).read_bytes(), b"fixture-0.8.0")
            updates.select(self.home, updates.WORKER, target)
            self.assertEqual(updates.selected(self.home, updates.WORKER), target)
        finally:
            keep_running.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(sequence, list(range(101)))
        self.assertEqual((root / "设备采集.lock").read_bytes(), bytes(range(101)))

    def test_upgraded_gui_and_recorder_stay_independent(self):
        exe = updates.stage(self.zip, self.home, "0.8.0")
        updates.select(self.home, updates.UI, exe)
        with (
            patch.object(updates.sys, "frozen", True, create=True),
            patch.object(updates.sys, "executable", str(exe)),
        ):
            from a1risk import desktop

            self.assertEqual(
                updates.recorder_executable(), str(self.home / updates.EXE)
            )
            self.assertEqual(updates.suite_home(), self.home)
            with (
                patch.object(
                    desktop, "launch", return_value={"started": True}
                ) as launch,
                patch.object(desktop, "discover", return_value={"running": False}),
                patch.object(desktop, "pairing_lock"),
                patch.object(desktop.bambu_cloud, "credentials"),
            ):
                desktop.start_cloud(self.home / "运行数据")
                args = launch.call_args.args[1]
                self.assertEqual(args[0], str(self.home / updates.EXE))
                self.assertIn("--cloud-record", args)

    def test_reject_conflicting_versions_checksum_and_paths(self):
        with self.assertRaises(ValueError):
            updates.stage(self.zip, self.home, "0.9.0")
        self.zip.with_suffix(".sha256").write_text("0" * 64)
        with self.assertRaises(ValueError):
            updates.stage(self.zip, self.home, "0.8.0")
        for name in (
            "../outside.bin",
            "data/../../outside.bin",
            "other/运行数据/a",
            "C:/escape",
        ):
            with zipfile.ZipFile(self.zip, "w") as z:
                z.writestr(name, b"x")
            self.zip.with_suffix(".sha256").write_text(
                hashlib.sha256(self.zip.read_bytes()).hexdigest()
            )
            with self.assertRaises(ValueError):
                updates.stage(self.zip, self.home, "0.8.0")
        self.assertFalse((self.base / "outside.bin").exists())
        self.assertEqual(
            updates.selected(self.home, updates.UI), self.home / updates.EXE
        )
