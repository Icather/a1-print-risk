"""Synthetic LAN clients only. No credentials, printers or user libraries are accessed."""

import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1risk import bambu_cloud, desktop, privacy

GUI = all(importlib.util.find_spec(n) for n in ("PySide6", "PIL"))


class ProfileTests(unittest.TestCase):
    def test_names_are_per_profile_and_independent_of_identity(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        original = '{"host":"192.168.5.10","source":"a","stage":"printing"}'
        (root / "连续采集.json").write_text(original)
        second = desktop.new_profile(root, "192.168.5.11")
        desktop.rename_profile(root, "  主机 A ")
        desktop.rename_profile(second, "靠窗 B")
        self.assertEqual([desktop.profile_alias(p) for p in desktop.profiles(second)], ["主机 A", "靠窗 B"])
        self.assertEqual((root / "连续采集.json").read_text(), original)
        self.assertEqual(desktop.profile_host(second), "192.168.5.11")
        for value in ("a\nb", "A" * 25, "a\u202eb"):
            with self.assertRaises(ValueError):
                desktop.rename_profile(second, value)
        self.assertEqual(desktop.profile_alias(second), "靠窗 B")
        desktop.rename_profile(second, " ")
        self.assertEqual(desktop.profile_alias(second), "")
        self.assertEqual(desktop.profile_alias(root), "主机 A")


@unittest.skipUnless(GUI, "install desktop dependencies")
class StreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        import io
        from PIL import Image
        from a1risk import idle_camera as camera

        self.camera = camera
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.live = {"host": "192.168.5.10", "source": bambu_cloud.source("fixture"),
                     "stage": "ready", "report": {"gcode_state": "IDLE"}}
        (self.root / "连续采集.json").write_text(json.dumps(self.live), encoding="utf8")
        (self.root / "打印机证书.cer").touch()
        data = io.BytesIO()
        Image.new("RGB", (32, 32), "orange").save(data, "JPEG")
        self.jpeg = data.getvalue()
        self.status = "IDLE"
        self.received = threading.Event()
        self.closed = threading.Event()
        self.client = Mock()
        self.client.is_connected.return_value = True
        self.auth = self.enterContext(patch.object(camera, "credentials", return_value=("fixture", "test", None)))

        def subscribe(host, serial, code, context, dst):
            self.sink = dst
            dst.put({"gcode_state": self.status})
            return self.client

        def stream(host, ctx, code, *, on_stream):
            sock = Mock()
            sock.shutdown.side_effect = lambda _: self.closed.set()
            if on_stream(sock):
                yield self.jpeg, (32, 32)
                self.received.set()
                self.closed.wait(5)

        self.subscribe = self.enterContext(patch.object(camera, "telemetry", side_effect=subscribe))
        self.pictures = self.enterContext(patch.object(camera.passive, "pictures", side_effect=stream))
        self.addCleanup(self.closed.set)

    def begin(self, running=True):
        viewer = self.camera.IdleStream(self.root, running)
        self.addCleanup(viewer.thread.join, 2)
        self.addCleanup(viewer.stop)
        viewer.start()
        return viewer

    def test_transition_frees_blocked_camera_without_persisting(self):
        files = set(self.root.iterdir())
        viewer = self.begin()
        self.assertTrue(self.received.wait(2))
        packet = viewer.take()[1]
        self.assertEqual(packet[0], self.jpeg)
        self.assertLessEqual(packet[2], time.monotonic())
        self.assertIsNone(viewer.take()[1])
        self.sink.put({"gcode_state": "PREPARE"})
        self.assertTrue(self.closed.wait(0.5))
        viewer.thread.join(2)
        self.assertFalse(viewer.thread.is_alive())
        self.assertTrue(viewer.take()[2])
        self.client.disconnect.assert_called_once()
        self.assertEqual(files, set(self.root.iterdir()))

    def test_do_not_open_for_active_cloud_wrong_identity_or_unknown(self):
        for state in ("PREPARE", "RUNNING", "PAUSE", "SLICING", "UNKNOWN"):
            self.status = state
            self.assertTrue(self.begin().done.wait(2))
        self.auth.return_value = ("other", "test", None)
        self.status = "IDLE"
        self.assertTrue(self.begin().done.wait(2))
        self.auth.reset_mock()
        (self.root / bambu_cloud.SESSION).touch()
        self.assertTrue(self.begin().done.wait(2))
        self.auth.assert_not_called()
        self.pictures.assert_not_called()

    def test_privacy_change_stops_camera_and_clears_pending_image(self):
        viewer = self.begin()
        self.assertTrue(self.received.wait(2))
        privacy.pause(self.root)
        self.assertTrue(self.closed.wait(2))
        self.assertIsNone(viewer.take()[1])
        self.assertTrue(privacy.paused(self.root))

    def test_view_only_does_not_resume_recording_and_disconnect_stops(self):
        privacy.pause(self.root)
        viewer = self.begin(running=False)
        self.assertTrue(self.received.wait(2))
        self.client.on_disconnect()
        self.assertTrue(self.closed.wait(1))
        self.assertTrue(privacy.paused(self.root))
        self.assertIsNone(viewer.take()[1])

    def test_camera_error_reports_no_raw_details_and_releases_connection(self):
        self.pictures.side_effect = RuntimeError("private network details")
        viewer = self.begin()
        viewer.thread.join(2)
        self.assertFalse(viewer.thread.is_alive())
        message, frame, ended = viewer.take()
        self.assertTrue(ended)
        self.assertIsNone(frame)
        self.assertIn("无法读取相机", message)
        self.assertNotIn("private network details", message)
        self.client.disconnect.assert_called_once()

    def test_viewer_toggle_and_per_device_lock(self):
        from PySide6.QtWidgets import QWidget, QPushButton, QMessageBox
        from PySide6.QtTest import QTest
        from a1risk.camera_ui import Cameras

        parent = QWidget()
        btn = QPushButton(parent)
        self.addCleanup(parent.deleteLater)
        cameras = Cameras(parent)
        self.addCleanup(cameras.close_all)
        cameras.update_button(btn, self.root, True)
        self.assertTrue(btn.isEnabled())
        cameras.toggle(parent, self.root, True)
        view = cameras.windows[self.root]
        self.assertTrue(self.received.wait(2))
        QTest.qWait(200)
        self.assertIsNotNone(view.pix)
        self.assertIsNotNone(view.frame_received)
        cameras.update_button(btn, self.root, True)
        self.assertTrue(btn.isChecked())
        with patch.object(QMessageBox, "information") as message:
            competing = Cameras(parent)
            competing.toggle(parent, self.root, True)
            message.assert_called_once()
            message.reset_mock()
            with self.assertRaisesRegex(ValueError, "已在其他窗口打开"):
                competing.toggle(parent, self.root, True, interactive=False)
            message.assert_not_called()
        self.assertEqual(self.pictures.call_count, 1)
        cameras.toggle(parent, self.root, True)
        self.assertTrue(self.closed.wait(1))
        self.assertNotIn(self.root, cameras.windows)
        self.assertIsNone(view.pix)
        self.assertIsNone(view.frame_received)
        self.assertFalse((self.root / "空闲相机.lock").exists())
        (self.root / "连续采集.json").write_text(json.dumps(dict(self.live, stage="printing")))
        cameras.update_button(btn, self.root, True)
        self.assertFalse(btn.isEnabled())
        self.assertFalse(btn.isChecked())

    def test_fleet_counts_refresh_by_device_without_changing_selection(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QLabel, QMainWindow, QTableWidget
        from a1risk.camera_ui import Cameras
        from a1risk.fleet_ui import manage

        other = desktop.new_profile(self.root, "192.168.5.11")
        window = QMainWindow()
        window.root = self.root
        window.cameras = Cameras(window)
        self.addCleanup(window.deleteLater)
        rows = [(self.root, self.live["host"], True, "ready", 0, False, ""),
                (other, "192.168.5.11", False, "", None, False, "")]
        result = {self.root: (1, 2, 3), other: None}
        snapshots = []

        def inspect():
            dlg = self.app.activeModalWidget()
            table = dlg.findChild(QTableWidget)
            if table.item(1, 3).text() == "…" or (
                    snapshots and table.item(1, 3).text() == "—"):
                QTimer.singleShot(25, inspect)
                return
            labels = [lb.text() for lb in dlg.findChildren(QLabel) if "合计" in lb.text()]
            snapshots.append((table.currentRow(), table.item(1, 3).text(), table.item(1, 4).text(), labels))
            if len(snapshots) == 1:
                table.setCurrentCell(1, 3)
                result[other] = (4, 3, 5)
                timer = next(t for t in dlg.findChildren(QTimer) if t.interval() == 6000)
                timer.timeout.emit()
                QTimer.singleShot(25, inspect)
            else:
                dlg.reject()

        with (patch.object(desktop, "discover", return_value={"fleet": rows}),
              patch("a1risk.fleet_ui.review_counts", side_effect=lambda path, **kw: result.get(path))):
            QTimer.singleShot(0, inspect)
            watchdog = QTimer()
            watchdog.setSingleShot(True)
            watchdog.timeout.connect(lambda: self.app.activeModalWidget().reject())
            watchdog.start(4000)
            manage(window)
            watchdog.stop()
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(snapshots[0][:3], (0, "—", "—"))
        self.assertIn("1 台暂未计入", snapshots[0][3][0])
        self.assertEqual(snapshots[1][:3], (1, "4", "3"))
        self.assertIn("待复核 5 条", snapshots[1][3][0])
        self.assertIn("可贡献 5 条", snapshots[1][3][0])
        self.assertIn("已贡献 8 条", snapshots[1][3][0])

    def test_fleet_dialog_renames_selected_profile(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QMainWindow, QPushButton, QTableWidget, QLineEdit
        from a1risk.camera_ui import Cameras
        from a1risk.fleet_ui import manage

        other = desktop.new_profile(self.root, "192.168.5.11")
        window = QMainWindow()
        window.root = self.root
        window.cameras = Cameras(window)
        self.addCleanup(window.deleteLater)
        observed = []

        def press(dlg, text):
            next(btn for btn in dlg.findChildren(QPushButton) if btn.text() == text).click()

        def edit():
            dlg = self.app.activeModalWidget()
            dlg.findChild(QLineEdit).setText("第二台")
            press(dlg, "保存名称")

        def choose():
            dlg = self.app.activeModalWidget()
            try:
                listing = dlg.findChild(QTableWidget)
                listing.setCurrentCell(1, 0)
                QTimer.singleShot(0, edit)
                press(dlg, "重命名")
                observed.append((listing.item(1, 0).text(), listing.item(1, 2).text()))
            finally:
                dlg.reject()

        rows = [(self.root, self.live["host"], True, "ready", 0, False, ""),
                (other, "192.168.5.11", True, "printing", 30, False, "30% · 剩余约 17 分钟")]
        with patch.object(desktop, "discover", return_value={"fleet": rows}):
            QTimer.singleShot(0, choose)
            manage(window)
        self.assertIn("第二台", observed[0][0])
        self.assertIn("打印中 30% · 剩余约 17 分钟", observed[0][1])
        self.assertEqual(desktop.profile_alias(other), "第二台")
        self.assertFalse(desktop.profile_alias(self.root))
