"""Use only local fixtures. No printers, saved credentials or real collector processes."""
import json
import os
import ssl
import tempfile
import time
import unittest
import importlib.util

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QMainWindow, QPushButton, QTableWidget
from a1risk import desktop, fleet_recorders as fr, privacy
from a1risk.camera_ui import Cameras
from a1risk.desktop_ui import STYLE
from a1risk.fleet_ui import manage


class FleetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "连续采集.json").write_text(json.dumps({"host": "192.168.25.11"}), "utf8")
        self.other = desktop.new_profile(self.root, "192.168.25.12")
        self.rows = []
        for i, path in enumerate((self.root, self.other)):
            host = f"192.168.25.{11+i}"
            (path / "连续采集.json").write_text(json.dumps(dict(
                host=host, source=f"studio-{i:012d}", studio_watch=False, video_enabled=False)), "utf8")
            (path / "打印机证书.cer").touch()
            self.rows.append((path, host, not i, "ready", 0, False, ""))
        self.window = QMainWindow()
        self.window.setStyleSheet(STYLE)
        self.window.root = self.root
        self.window.refresh = Mock()
        self.window.exiting = False
        self.window.cameras = Cameras(self.window)
        self.window.recorders = self.rec = fr.Recorders(self.window)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.rec.shutdown)
        self.start = self.enterContext(patch.object(desktop, "start", return_value={"started": True}))
        self.cloud = self.enterContext(patch.object(desktop, "start_cloud"))
        self.enterContext(patch("a1risk.fleet_ui.review_counts", return_value=(0, 0, 0)))

        def discover(path, *, fleet=False):
            if fleet:
                return {"fleet": self.rows}
            return dict(host=desktop.state(path)["host"], cloud=(path / fr.bambu_cloud.SESSION).exists(),
                        paired_lan=True, ca="local.cer", running=path == self.root,
                        watch=False, video_enabled=False)
        self.discover = self.enterContext(patch.object(desktop, "discover", side_effect=discover))

    def finish(self):
        for future in self.rec.pending.values():
            future.result(timeout=3)
        self.rec.finish()

    def test_selection_and_settings(self):
        snapshots = []
        def inspect():
            dlg = self.app.activeModalWidget()
            try:
                grid = dlg.findChild(QTableWidget)
                btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "启动采集器")
                check = dlg.findChild(QCheckBox)
                snapshots.append(btn.isEnabled())
                grid.setCurrentCell(1, 0)
                snapshots.append(btn.isEnabled())
                check.click()
                snapshots.append(check.isChecked())
                if os.getenv("FLEET_PREVIEW"):
                    dlg.grab().save(os.environ["FLEET_PREVIEW"])
                btn.click()
                btn.click()
                snapshots.append(btn.isEnabled())
                grid.setCurrentCell(0, 0)
                snapshots.append(check.isChecked())
                self.finish()
                snapshots.append(grid.currentRow())
            finally:
                dlg.reject()
        QTimer.singleShot(0, inspect)
        manage(self.window)
        self.assertEqual(snapshots, [False, True, True, False, False, 0])
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.args, (self.other, "192.168.25.12", ""))
        self.assertFalse(self.start.call_args.kwargs["video"])
        self.assertFalse(self.start.call_args.kwargs["watch"])
        self.assertFalse(fr.configured(self.root))
        self.assertTrue(fr.configured(self.other))

    def test_manual_cloud_resume_is_one_click_and_automatic_retry_stays_off(self):
        (self.other / fr.bambu_cloud.SESSION).write_bytes(b"offline")
        privacy.pause(self.other)
        fr.configure(self.other, True)
        self.rec.tick()
        self.cloud.assert_not_called()

        def start():
            dlg = self.app.activeModalWidget()
            try:
                dlg.findChild(QTableWidget).setCurrentCell(1, 0)
                next(b for b in dlg.findChildren(QPushButton) if b.text() == "启动采集器").click()
                self.finish()
            finally:
                dlg.reject()

        with patch("a1risk.fleet_ui.QMessageBox.question") as prompt:
            QTimer.singleShot(0, start)
            manage(self.window)
            prompt.assert_not_called()
        self.cloud.assert_called_once_with(self.other, guard=None)
        self.start.assert_not_called()

    def test_retry_restart_backoff_stop_and_recovery(self):
        for path in (self.root, self.other):
            fr.configure(path, True)
        self.start.side_effect = [TimeoutError(), desktop.RetryLater("等待"), {"started": True}]
        for n, delay in enumerate((15, 30, 60), 1):
            self.rec.tick()
            self.finish()
            self.assertEqual(self.start.call_count, n)
            self.assertAlmostEqual(self.rec.due[self.other] - time.monotonic(), delay, delta=1)
            self.rec.tick()
            self.assertFalse(self.rec.pending)
            self.rec.due[self.other] = 0
        self.rows[1] = (self.other, "", True, "ready", 0, False, "")
        self.rec.tick()
        self.assertNotIn(self.other, self.rec.due)
        self.rows[1] = (self.other, "", False, "", 0, False, "")
        privacy.pause(self.other)
        self.rec.tick()
        self.assertFalse(self.rec.pending)
        self.assertEqual(self.start.call_count, 3)
        self.assertTrue(privacy.paused(self.other))

    def test_late_stop_and_opt_out_never_clear_pause(self):
        fr.configure(self.other, True)
        for stop in (lambda: fr.configure(self.other, False), lambda: privacy.pause(self.other)):
            fr.configure(self.other, True)
            fr.start_saved(self.other, automatic=True)
            guard = self.start.call_args.kwargs["guard"]
            stop()
            with patch.object(desktop.subprocess, "Popen") as spawn, self.assertRaises(ValueError):
                desktop.launch(self.other, [], guard=guard)
            spawn.assert_not_called()
        self.assertTrue(privacy.paused(self.other))

    def test_auth_error_does_not_loop(self):
        fr.configure(self.other, True)
        self.start.side_effect = ssl.SSLCertVerificationError()
        self.rec.tick()
        self.finish()
        self.rec.tick()
        self.assertFalse(self.rec.pending)
        self.assertNotIn(self.other, self.rec.due)
        self.start.assert_called_once()

    def test_cloud_and_identity_change(self):
        fr.configure(self.other, True)
        (self.other / fr.bambu_cloud.SESSION).touch()
        with self.assertRaises(ValueError):
            fr.start_saved(self.other, automatic=True)
        self.cloud.assert_not_called()
        fr.configure(self.other, True)
        fr.start_saved(self.other, automatic=True)
        self.cloud.assert_called_once()
        self.start.assert_not_called()

    def test_manual_pause_requires_explicit_resume(self):
        privacy.pause(self.other)
        with self.assertRaises(ValueError):
            fr.start_saved(self.other)
        self.start.assert_not_called()
        fr.start_saved(self.other, resume=True)
        self.assertIsNone(self.start.call_args.kwargs["guard"])

    def test_disabled_profiles_do_not_trigger_or_lock(self):
        self.rec.tick()
        self.assertFalse(self.rec.owner.isLocked())
        self.assertFalse(self.rec.pending)
        self.discover.assert_not_called()

    def test_cross_window_owner(self):
        fr.configure(self.other, True)
        other = fr.Recorders(self.window)
        self.addCleanup(other.shutdown)
        self.rec.tick()
        other.tick()
        self.assertFalse(other.pending)
        self.finish()
        self.start.assert_called_once()
