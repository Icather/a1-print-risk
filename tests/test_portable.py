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

        # Match portable.main() when Windows TEMP uses a short name or a junction.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "运行数据"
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

    def test_github_training_preview_login_and_encrypted_submission(self):
        from hashlib import sha256
        from io import BytesIO
        from PySide6.QtCore import QThreadPool

        from a1risk import github, training
        from a1risk.contributions import local_rows
        from a1risk.dashboard import rid
        from a1risk.github_ui import GitHubDialog

        def finish():
            self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
            self.app.processEvents()
            self.assertFalse(dlg.busy)

        dlg = GitHubDialog(None, self.root)
        self.assertEqual(dlg.mode, "public")
        self.assertTrue(dlg.training_send.isHidden())
        dlg.training_button.click()
        finish()
        self.assertIsNone(dlg.training_plan)
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.reject()
        self.add_run()
        gcode = (
            b"G90\nM83\n;CHANGE_LAYER\n;Z_HEIGHT:0.2\n;LAYER_HEIGHT:0.2\n"
            b";FEATURE: Outer wall\n;LINE_WIDTH:0.45\nG0 X1 Y1 Z0.2\n"
            b"G1 X11 Y1 E0.5 F1200\nG1 X11 Y11 E0.5 F1200\n"
        )
        digest = self.store.put(BytesIO(gcode))
        with self.store.db as db:
            db.execute("UPDATE plates SET package=?, toolpath=?", (digest, sha256(gcode).hexdigest()))
            db.execute("UPDATE archives SET package=?", (digest,))
        self.store.observe(
            "fixture",
            2,
            "human",
            "manual",
            "visibly_complete",
            evidence={"confirmed_without_video": True},
        )
        key = rid(next(iter(local_rows(self.store))))
        dlg = GitHubDialog(None, self.root, key)
        dlg.training_button.click()
        finish()
        self.assertIsInstance(dlg.training_plan, training.Plan, dlg.notice.text())
        self.assertIn('"target": 0', dlg.viewer.toPlainText())
        self.assertNotIn("G1 X11", dlg.viewer.toPlainText())
        self.assertFalse(dlg.training_send.isEnabled())
        with patch.object(github, "account", return_value=("fixture", 1)):
            dlg.signin.click()
            finish()
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_rights.setChecked(True)
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_permission.setChecked(True)
        self.assertTrue(dlg.training_send.isEnabled())
        with patch.object(training, "publish", return_value=github.WEB + "/pull/2") as send:
            dlg.training_send.click()
            finish()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], key)
            self.assertEqual(send.call_args.kwargs, {"consent": True})
            self.assertTrue(dlg.training_link.endswith("/pull/2"))
        dlg.reject()
        self.app.processEvents()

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
        self.store.observe(
            "fixture",
            2,
            "human",
            "review",
            "visibly_complete",
            evidence={"confirmed_without_video": True},
        )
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

    def test_live_frame_follows_index_not_record_version(self):
        from io import BytesIO
        from PIL import Image
        from a1risk import dashboard, desktop, recording
        from a1risk.portable import Window

        self.add_run()
        self.store.record_run("fixture", {"id": 3, "status": "printing"})
        live = {"stage": "printing", "source": "fixture", "run": 3, "video_enabled": True}
        (self.root / "连续采集.json").write_text(json.dumps(live), encoding="utf8")
        rec = desktop.discover.return_value
        rec.update(running=True, stage="printing", video_enabled=True, camera_frames=0)
        window = Window(self.root)
        self.addCleanup(window.tray.hide)
        self.addCleanup(window.deleteLater)
        window.show()
        self.wait_idle(window)
        window.jobs.setCurrentRow(next(i for i, row in enumerate(window.rows)
                                       if row["id"] == dashboard.rid(live)))
        self.assertIn("等待首帧", window.photo.text())
        version = window.row["version"]
        folder = recording.staging(self.root, live)
        folder.mkdir(parents=True)
        for seq, color in ((1, "blue"), (2, "red")):
            image = BytesIO()
            Image.new("RGB", (48, 32), color).save(image, "JPEG")
            name = f"{seq:05d}_层{seq}.jpg"
            (folder / name).write_bytes(image.getvalue())
            with (folder / "帧索引.jsonl").open("a", encoding="utf8") as f:
                print(json.dumps({"time": f"2026-12-12T11:42:0{seq}+08:00",
                                  "layer": seq, "frame": name}), file=f)
            window.refresh()
            self.wait_idle(window)
            self.assertEqual(window.row["version"], version)
            self.assertFalse(window.row["video"])
            self.assertIn(f"第 {seq} 层", window.capture_note.text())
            self.assertIn(f"已保留 {seq} 帧", window.capture_note.text())
            self.assertTrue(window.capture_note.isVisible())
            self.assertFalse(window.annotate.isEnabled())
            pixel = window.picture.toImage().pixelColor(0, 0)
            self.assertGreater(pixel.red() if seq == 2 else pixel.blue(), 220)
        summary = dashboard.api(self.store, "summary", {"desktop_preview": True})
        self.assertNotIn("jpeg", json.dumps(summary))
        window.jobs.setCurrentRow(next(i for i, row in enumerate(window.rows)
                                       if row["id"] != dashboard.rid(live)))
        self.assertTrue(window.capture_note.isHidden())
        self.assertIn("无录像", window.photo.text())
        self.assertIsNone(window.picture)
        rec.update(running=False)
        window.exiting = True
        window.close()

    def test_preview_quiet_stopped_or_archiving(self):
        from a1risk import dashboard, recording

        live = {"stage": "printing", "source": "fixture", "run": 5}
        rec = {"running": True, "camera_status": "等待本盘新鲜层号", "camera_frames": 4}
        self.assertIn("等待层号更新", dashboard.capture_status(self.root, live, rec)["text"])
        with patch.object(recording, "latest_preview") as peek:
            for extra in ({"paused": True}, {"running": False}, {"cloud": True},
                          {"video_enabled": False}):
                status = dashboard.capture_status(self.root, live, dict(rec, **extra), pixels=True)
                self.assertNotIn("jpeg", status)
            peek.assert_not_called()
        live["stage"] = "collecting"
        self.assertIn("正在归档", dashboard.capture_status(self.root, live, rec)["text"])
        folder = recording.staging(self.root, live)
        folder.mkdir(parents=True)
        index = folder / "帧索引.jsonl"
        row = {"layer": 1, "frame": "00001_层1.jpg", "time": "2026-01-01T12:00:00"}
        (folder / row["frame"]).write_bytes(b"\xff\xd8jpeg\xff\xd9")
        index.write_text(json.dumps(row) + '\n{"time":', encoding="utf8")
        self.assertEqual(recording.latest_preview(self.root, live)["count"], 1)
        row["frame"] = "../00001_层1.jpg"
        index.write_text(json.dumps(row) + "\n", encoding="utf8")
        self.assertIsNone(recording.latest_preview(self.root, live, pixels=True))

    def test_release_space_from_main_and_fleet(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton
        from a1risk.portable import Window

        window = Window(self.root)
        self.addCleanup(window.tray.hide)
        self.addCleanup(window.deleteLater)
        window.show()
        self.wait_idle(window)

        def find(parent, text):
            return next(b for b in parent.findChildren(QPushButton) if b.text() == text and b.isVisible())

        fleet = find(window, "多机管理")
        release = find(window, "释放空间")
        self.assertGreater(release.x(), fleet.x())
        with patch("a1risk.portable.clean_videos") as clean, patch(
            "a1risk.desktop.discover", return_value={
                "fleet": [(self.root, "test", False, "ready", "", "", "")],
                "running": False, "host": "", "error": "", "choices": [],
            },
        ):
            release.click()
            clean.assert_called_once_with(self.root, window)
            self.wait_idle(window)
            parents = []

            def in_fleet():
                dlg = self.app.activeModalWidget()
                try:
                    parents.append(dlg)
                    find(dlg, "释放空间").click()
                finally:
                    dlg.reject()

            QTimer.singleShot(80, in_fleet)
            fleet.click()
            self.wait_idle(window)
            self.assertEqual(clean.call_count, 2)
            clean.assert_called_with(self.root, parents[0])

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
        with patch("a1risk.portable.confirm", return_value=False):
            window.choices["visibly_complete"].click()
        self.assertFalse(window.eligible(window.row))
        with patch("a1risk.portable.confirm", return_value=True):
            window.choices["visibly_complete"].click()
        self.wait_idle(window)
        self.assertTrue(window.eligible(window.row))

        def pick_failure():
            dlg = self.app.activeModalWidget()
            for b in dlg.findChildren(QPushButton):
                if b.text() == "翘边":
                    b.click()
                    dlg.layer.setValue(23)
                    dlg.save()
                    return
            dlg.reject()

        QTimer.singleShot(50, pick_failure)
        with patch("a1risk.portable.confirm", return_value=True):
            window.choices["visible_failure"].click()
        self.wait_idle(window)
        self.assertEqual(window.row["reason"], "warp")
        self.assertEqual(window.row["annotation"]["layer"], 23)
        window.tabs[2].click()
        window.exclude.click()
        self.wait_idle(window)
        self.assertIsNone(window.row)
        window.tabs[0].click()
        self.assertTrue(window.row["excluded"])
        window.close()

    def test_video_is_read_only_and_layer_still_editable(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtTest import QTest

        from a1risk.annotation_ui import Review

        pix = QPixmap(800, 400)
        pix.fill(Qt.white)
        row = {"layers": 75, "video": True, "reason": None}
        dlg = Review(None, row, {12: pix, 95: pix}, 12)
        self.addCleanup(dlg.deleteLater)
        dlg.show()
        self.app.processEvents()
        canvas = dlg.canvas
        start = canvas.rect().center()
        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(canvas, start + QPoint(35, 20))
        QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, start + QPoint(35, 20))
        self.assertFalse(canvas.regions)
        dlg.frames[95].click()
        QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, start)
        self.assertFalse(canvas.regions)
        self.assertFalse(dlg.model.undo.isEnabled())
        dlg.layer.setValue(100)
        dlg.options["overhang"].click()
        dlg.options["nozzle_blob"].click()
        dlg.outcome.button(0).click()
        dlg.save()
        self.assertEqual(dlg.values["label"], "visibly_complete")
        self.assertFalse(dlg.values["share_annotation"])
        self.assertEqual(dlg.values["annotation"]["layer"], 75)
        self.assertEqual(dlg.values["annotation"]["issues"], ["overhang", "nozzle_blob"])

    def test_manual_issue_order_reopen_edit_and_clear(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from a1risk.annotation_ui import Review

        row = {"layers": 75, "video": False, "reason": None}
        dlg = Review(None, row, {}, None, fail=False)
        self.addCleanup(dlg.deleteLater)
        dlg.show()
        dlg.custom.setFocus()
        self.app.processEvents()
        dlg.outcome.button(1).click()
        QTest.keyClick(dlg.custom, Qt.Key_Return)
        self.assertEqual(dlg.outcome.checkedId(), 1)
        dlg.outcome.button(0).click()
        dlg.custom.setText("  ")
        dlg.save()
        self.assertIsNone(dlg.values)
        dlg.custom.setText("  接缝鼓包  ")
        self.assertIn("接缝鼓包", dlg.primary.text())
        self.assertFalse(dlg.options["other"].isEnabled())
        dlg.options["warp"].click()
        dlg.layer.setValue(12)
        dlg.save()
        self.assertEqual(dlg.values["label"], "visibly_complete")
        self.assertEqual(dlg.values["custom_issue"], "接缝鼓包")
        self.assertEqual(dlg.values["annotation"]["issues"], ["other", "warp"])
        reopened = Review(None, {**row, **dlg.values}, {}, None, fail=False)
        self.addCleanup(reopened.deleteLater)
        self.assertEqual(reopened.custom.text(), "接缝鼓包")
        reopened.custom.setText("接缝凹陷")
        self.assertIn("接缝凹陷", reopened.primary.text())
        reopened.custom.clear()
        self.assertEqual(reopened.issues, ["warp"])
        self.assertTrue(reopened.options["other"].isEnabled())
        reopened.save()
        self.assertIsNone(reopened.values["custom_issue"])
        self.assertEqual(reopened.values["annotation"]["layer"], 12)

    def test_prediction_persists_during_refresh(self):
        from a1risk.portable import Window

        path = self.root / "test.gcode"
        path.write_text(
            "; printer_model = Bambu Lab A1\n; total filament weight [g] : 2.5\n; max_z_height: 8\nG1 E1\n"
        )
        window = Window(self.root)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.tray.hide)
        window.show()
        self.wait_idle(window)
        window.predict_tab.click()
        window.prediction.load(path)
        self.wait_idle(window)
        self.assertEqual(window.prediction.estimate.text(), "样本不足")
        window.refresh()
        self.wait_idle(window)
        self.assertTrue(window.prediction.isVisible())
        window.review_tab.click()
        self.assertEqual(window.pages.currentIndex(), 0)
        window.close()

    def test_offline_preview_save_and_reimport_in_native_window(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        from a1risk.portable import Window

        self.add_run()
        self.store.observe(
            "fixture",
            2,
            "human",
            "review",
            "visibly_complete",
            evidence={"confirmed_without_video": True},
        )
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
