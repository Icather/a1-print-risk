"""Exercise the native client using only synthetic fixtures and a temporary library."""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HAS_QT = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(HAS_QT, "install the desktop extra for native UI tests")
class PortableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from a1risk.contributions import init
        from a1risk.store import open_store

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "运行数据"
        self.store = self.enterContext(open_store(self.root))
        init(self.store)
        self.enterContext(
            patch(
                "a1risk.dashboard.desktop.discover",
                return_value={
                    "running": False,
                    "host": "",
                    "error": "",
                    "choices": [],
                },
            )
        )

    def add_run(self):
        props = {
            "printer_model": "Bambu Lab A1",
            "layer_count": 75,
            "max_z_mm": 15,
            "estimated_grams": 5.1,
            "filament_type": ["PLA"],
        }
        with self.store.db as db:
            db.execute("INSERT INTO plates VALUES(?,?,?,?)", ("b" * 64, 1, "d" * 64, json.dumps(props)))
            db.execute("INSERT INTO archives VALUES(?,?,?,NULL)", ("fixture", 7, "b" * 64))
        self.store.record_run(
            "fixture", {"id": 2, "status": "completed", "archive_id": 7, "plate_id": 1}
        )

    def test_executable_relative_root_and_single_instance(self):
        from a1risk.portable import default_root, single_instance

        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "executable", str(self.root.parent / "主程序.exe")),
        ):
            self.assertEqual(default_root(), self.root.resolve())
        with single_instance(self.root) as started:
            self.assertTrue(started)
            if os.name == "nt":
                with single_instance(self.root) as duplicate:
                    self.assertFalse(duplicate)
                self.assertTrue((self.root / "显示贡献中心").exists())
        with single_instance(self.root) as restarted:
            self.assertTrue(restarted)

    def test_signed_export_import_and_existing_file(self):
        from a1risk.dashboard import api
        from a1risk.portable import read_bundle, save_bundle

        self.add_run()
        self.store.observe("fixture", 2, "human", "review", "visibly_complete")
        bundle = api(self.store, "preview", {})["bundle"]
        dest = self.root / "打印 01.a1data"
        save_bundle(dest, bundle)
        with self.assertRaises(FileExistsError):
            save_bundle(dest, bundle)
        with self.assertRaises(ValueError):
            save_bundle(self.root / "index.sqlite3", bundle)
        params = {"bundle": read_bundle(dest)}
        self.assertEqual(api(self.store, "import", params)["added"], 1)
        self.assertEqual(api(self.store, "import", params)["skipped"], 1)
        result = api(self.store, "export-pool", {})
        self.assertEqual(result["samples"], 1)
        self.assertEqual(Path(result["file"]).parent, self.root.resolve())
        bundle["records"][0]["rev"] += 1
        dest.write_text(json.dumps(bundle), encoding="utf-8")
        with self.assertRaises(ValueError):
            read_bundle(dest)

    def wait_idle(self, window):
        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 8
        while window.refreshing or window.busy:
            self.assertLess(time.monotonic(), deadline)
            QTest.qWait(15)
        self.assertFalse(window.warning.isVisible(), window.warning.text())

    def test_native_review_filter_and_exclusion(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton

        from a1risk.portable import Window

        window = Window(self.root)
        self.addCleanup(window.tray.hide)
        self.addCleanup(window.deleteLater)
        window.show()
        self.wait_idle(window)
        self.assertEqual(window.pages.currentIndex(), 0)
        self.add_run()
        window.refresh()
        self.wait_idle(window)
        self.assertEqual(window.pages.currentIndex(), 1)
        self.assertEqual(window.jobs.count(), 1)
        window.choices["visibly_complete"].click()
        self.wait_idle(window)
        self.assertTrue(window.eligible(window.row))

        def pick_failure():
            dlg = self.app.activeModalWidget()
            for b in dlg.findChildren(QPushButton):
                if b.text() == "翘边":
                    b.click()
                    return
            dlg.reject()

        QTimer.singleShot(50, pick_failure)
        window.choices["visible_failure"].click()
        self.wait_idle(window)
        self.assertEqual(window.row["reason"], "warp")
        window.tabs[2].click()
        window.exclude.click()
        self.wait_idle(window)
        self.assertIsNone(window.row)
        window.tabs[0].click()
        self.assertTrue(window.row["excluded"])
        window.close()

    def test_offline_preview_save_and_reimport_in_native_window(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        from a1risk.portable import Window

        self.add_run()
        self.store.observe("fixture", 2, "human", "review", "visibly_complete")
        dest = self.root / "离线贡献样本.a1data"
        window = Window(self.root)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.tray.hide)
        window.show()
        self.wait_idle(window)
        dialogs = []
        timer = QTimer(window)

        def approve():
            dlg = self.app.activeModalWidget()
            if dlg:
                dialogs.append(dlg.windowTitle())
                dlg.accept()

        timer.timeout.connect(approve)
        timer.start(30)
        with (
            patch.object(QFileDialog, "getSaveFileName", return_value=(str(dest), "")),
            patch.object(QFileDialog, "getOpenFileName", return_value=(str(dest), "")),
            patch.object(QMessageBox, "information") as notify,
            patch("a1risk.dashboard.deliver") as remote,
        ):
            window.share()
            self.wait_idle(window)
            self.assertTrue(dest.is_file())
            window.import_file()
            self.wait_idle(window)
            timer.stop()
            self.assertEqual(len(dialogs), 3)
            self.assertEqual(notify.call_count, 2)
            self.assertEqual(window.info["received"], 1)
            remote.assert_not_called()
        window.close()
