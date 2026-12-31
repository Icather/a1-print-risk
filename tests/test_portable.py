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

    def add_run(self, store=None, material="PLA"):
        store = store or self.store
        props = {
            "printer_model": "Bambu Lab A1",
            "layer_count": 75,
            "max_z_mm": 15,
            "estimated_grams": 5.1,
            "filament_type": [material],
        }
        with store.db as db:
            db.execute("INSERT INTO plates VALUES(?,?,?,?)", ("b" * 64, 1, "d" * 64, json.dumps(props)))
            db.execute("INSERT INTO archives VALUES(?,?,?,NULL)", ("fixture", 7, "b" * 64))
        store.record_run(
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
            self.assertTrue(send.call_args.kwargs["consent"])
            self.assertIsNotNone(send.call_args.kwargs["progress"])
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

    def dispose_window(self, window):
        # No outer Qt event loop runs during unittest. Drain workers and deliver
        # DeferredDelete before TemporaryDirectory removes this window's library.
        from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool

        window.ticker.stop()
        window.poll.stop()
        window.settings_idle.stop()
        window.exiting = True
        window.close()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(10000))
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    def wait_idle(self, window):
        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 8
        while window.refreshing or window.busy:
            self.assertLess(time.monotonic(), deadline)
            QTest.qWait(15)
        self.assertFalse(window.warning.isVisible(), window.warning.text())

    def test_desktop_only_offers_github_contributions(self):
        from PySide6.QtWidgets import QPushButton

        from a1risk.portable import Window

        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)

        def visible_buttons():
            return {
                button.text(): button
                for button in window.findChildren(QPushButton)
                if button.isVisible()
            }

        legacy_entries = ("私下交换", "导入贡献包", "接收库", "同步设置", "自动同步")
        welcome = visible_buttons()
        self.assertIn("GitHub 贡献", welcome)
        self.assertFalse(any(entry in caption for entry in legacy_entries for caption in welcome))
        self.add_run()
        window.refresh()
        self.wait_idle(window)
        self.assertEqual(window.pages.currentIndex(), 1)
        workspace = visible_buttons()
        self.assertTrue(window.pages.currentWidget().isAncestorOf(workspace["打印机切换"]))
        self.assertFalse(any(entry in caption for entry in legacy_entries for caption in workspace))
        with patch("a1risk.portable.GitHubDialog") as dialog:
            workspace["GitHub 贡献"].click()
            dialog.assert_called_once_with(window, self.root, window.row["id"])
            dialog.return_value.exec.assert_called_once_with()
            self.wait_idle(window)
        window.close()

    def printer_window(self):
        from a1risk import desktop
        from a1risk.portable import Window

        self.other = self.root / "多机" / "A1-192.168.4.12"
        self.other.mkdir(parents=True)
        desktop.rename_profile(self.root, "一号机")
        desktop.rename_profile(self.other, "二号机")
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        return window

    def select_printer(self, window, path):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton

        page = window.pages.currentWidget()
        top = {w for w in self.app.topLevelWidgets() if w.isVisible()}
        switch = next(b for b in page.findChildren(QPushButton) if b.text() == "打印机切换")
        QTest.mouseClick(switch, Qt.LeftButton)
        self.app.processEvents()
        bar = window.welcome_bar if window.pages.currentIndex() == 0 else window.review_bar
        self.assertTrue(bar.tabs.isVisible())
        self.assertEqual(bar.tabs.tabData(bar.tabs.currentIndex()), window.root)
        index = next(i for i in range(bar.tabs.count()) if bar.tabs.tabData(i) == path)
        QTest.mouseClick(bar.tabs, Qt.LeftButton, pos=bar.tabs.tabRect(index).center())
        self.wait_idle(window)
        self.assertEqual(window.root, path)
        self.assertEqual(window.app_root, self.root)
        self.assertEqual(window.directory_btn.toolTip(), str(path))
        self.assertFalse(bar.tabs.isVisible())
        self.assertIsNone(self.app.activeModalWidget())
        self.assertEqual({w for w in self.app.topLevelWidgets() if w.isVisible()}, top)

    def test_switch_printer_is_inline_and_writes_only_selected_library(self):
        from a1risk import contributions, dashboard
        from a1risk.plugin_ui import PluginContext
        from a1risk.store import open_store

        self.add_run()
        w = self.printer_window()
        extension = PluginContext(w, "test_switch")
        with open_store(self.other) as other:
            contributions.init(other)
            self.add_run(other, "PETG")
        w.show_rows(1)
        original = (w.row["id"], w.row["version"])
        old_epoch, old_info = w.profile_epoch, w.info
        with patch("subprocess.Popen") as popen, patch("a1risk.desktop.start") as start:
            self.select_printer(w, self.other)
            self.assertEqual((w.row["id"], w.row["version"]), original)
            self.assertEqual(w.filter, 0)
            self.assertIn("二号机", w.windowTitle())
            self.assertEqual(w.review_bar.current.text(), "二号机")
            self.assertIn("PETG", w.title.text())
            self.assertEqual(extension.profile_dir, self.other)
            self.assertEqual(w.recorders.root, self.root)
            w.completed(("summary", w.render, "", old_epoch), old_info, "")
            w.completed(("frames", lambda *_: self.fail("late frames"), "", old_epoch), {}, "")
            self.assertIn("PETG", w.title.text())
            with patch("a1risk.portable.confirm", return_value=True):
                w.choices["visibly_complete"].click()
            self.wait_idle(w)
            self.assertTrue(w.eligible(w.row))
            self.select_printer(w, self.root)
            self.assertEqual(w.filter, 1)
            self.assertEqual(w.row["id"], original[0])
            self.assertIn("PLA", w.title.text())
            self.assertFalse(w.eligible(w.row))
            self.assertEqual(extension.profile_dir, self.root)
            with open_store(self.other) as other:
                self.assertEqual(dashboard.api(other, "summary", {})["records"][0]["label"], "visibly_complete")
            popen.assert_not_called()
            start.assert_not_called()

    def test_switch_empty_printer_back_and_cancel_from_keyboard(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from a1risk import ai_devices

        self.add_run()
        w = self.printer_window()
        w.resize(840, 570)
        w.start_error = "旧设备提示"
        w.frames[25] = object()
        w.show_printer_choices()
        QTest.keyClick(w.review_bar.tabs, Qt.Key_End)
        self.assertEqual(w.review_bar.tabs.currentIndex(), 1)
        self.assertEqual(w.root, self.root)
        QTest.keyClick(w.review_bar.tabs, Qt.Key_Escape)
        self.assertTrue(w.review_bar.tabs.isHidden())
        self.assertEqual(w.root, self.root)
        self.select_printer(w, self.other)
        self.assertEqual(w.pages.currentIndex(), 0)
        self.assertIsNone(w.row)
        self.assertFalse(w.frames)
        self.assertFalse(w.start_error)
        self.assertFalse(w.jobs.count())
        self.assertIsNone(w.replay.clip)
        self.assertEqual(w.welcome_bar.current.text(), "二号机")
        self.select_printer(w, self.root)
        self.assertEqual(w.pages.currentIndex(), 1)
        w.switch(True)
        with patch.object(w, "restore"), patch("subprocess.Popen") as popen:
            result = ai_devices.ai_call(w, "devices.open", {"device_id": self.other.name})
            self.wait_idle(w)
            popen.assert_not_called()
        self.assertTrue(result["requested"])
        self.assertEqual(w.root, self.other)
        self.assertEqual(w.pages.currentIndex(), 0)

    def test_switch_missing_device_keeps_previous_library_without_dialog(self):
        from PySide6.QtTest import QTest

        self.add_run()
        w = self.printer_window()
        before = w.row
        w.show_printer_choices()
        self.other.rename(self.other.with_name("已移除"))
        with patch("a1risk.portable.QMessageBox.warning") as warning:
            w.review_bar.choose(1)
            deadline = time.monotonic() + 8
            while w.busy:
                self.assertLess(time.monotonic(), deadline)
                QTest.qWait(15)
            warning.assert_not_called()
        self.assertEqual(w.root, self.root)
        self.assertIs(w.row, before)
        self.assertTrue(w.centralWidget().isEnabled())
        self.assertIn("设备列表", w.warning.text())
        self.assertFalse(self.other.exists())

    def test_switch_protects_calibration_edits_and_keeps_per_device_vision(self):
        from unittest.mock import Mock
        from a1risk import contributions, dashboard
        from a1risk.store import open_store

        w = self.printer_window()
        w.show_calibration()
        dialog = w.calibration_dialog
        dialog.limits[0].setValue(dialog.limits[0].value() + 1)
        self.assertFalse(w.switch_printer(self.other))
        self.assertEqual(w.root, self.root)
        self.assertIs(w.calibration_dialog, dialog)
        dialog.reject()
        with open_store(self.other) as other:
            contributions.init(other)
            dashboard.configure(other, model="fixture")
        worker = Mock()
        with patch("a1risk.portable.threading.Thread", return_value=worker) as launch:
            for path in (self.other, self.root, self.other):
                self.assertTrue(w.switch_printer(path))
                self.wait_idle(w)
            launch.assert_called_once_with(target=dashboard.automatic_vision, args=(self.other,), daemon=True)
            worker.start.assert_called_once_with()

    def test_manager_and_account_reuse_review_and_keep_device_scoped_controls(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QLineEdit, QPushButton, QTableWidget
        from a1risk import desktop
        from a1risk.bambu_ui import Account

        self.add_run()
        w = self.printer_window()
        (self.root / "连续采集.json").write_text('{"host":"192.168.4.11"}', encoding="utf-8")
        def info(root, **kwargs):
            rows = [(p, desktop.profile_host(p) or "192.168.4.11", False, "ready", "", "", "")
                    for p in desktop.profiles(root)]
            return dict(running=False, host=desktop.profile_host(root), error="", choices=[], fleet=rows)

        def choose_other():
            dlg = self.app.activeModalWidget()
            table = dlg.findChild(QTableWidget)
            table.setCurrentCell(1, 0)
            table.itemDoubleClicked.emit(table.item(1, 0))

        def add_another():
            dlg = self.app.activeModalWidget()
            dlg.findChild(QLineEdit).setText("192.168.4.13")
            next(b for b in dlg.findChildren(QPushButton) if b.text() == "添加并配对 A1").click()

        with patch("a1risk.desktop.discover", side_effect=info), patch("subprocess.Popen") as popen:
            w.open_settings()
            QTimer.singleShot(40, choose_other)
            w.settings_page.fleet()
            self.wait_idle(w)
            self.assertEqual(w.root, self.other)
            self.assertEqual(w.pages.currentIndex(), 0)
            w.open_settings()
            self.assertEqual(w.settings_page.actions["root"].toolTip(), str(self.other))
            w.switch(False)
            QTimer.singleShot(40, add_another)
            with patch.object(w, "pair") as pair:
                w.show_fleet()
                self.wait_idle(w)
                pair.assert_called_once_with(suggested="192.168.4.13")
            self.assertEqual(w.root.name, "A1-192.168.4.13")
            self.assertEqual(w.info["recorder"]["host"], "192.168.4.13")
            cloud = self.other.with_name("云端A1-012345abcdef")
            cloud.mkdir()
            account = Account(w)
            QTimer.singleShot(35, lambda: account.attached(cloud))
            account.exec()
            self.wait_idle(w)
            self.assertEqual(w.root, cloud)
            self.assertIsNone(self.app.activeModalWidget())
            popen.assert_not_called()

    def test_shared_pages_hide_local_controls_and_restore_review(self):
        from a1risk.portable import Window
        from PySide6.QtWidgets import QWidget, QPushButton
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        for name in ("a1_print_orders", "a1_print_queue"):
            page = QWidget()
            window.pages.addWidget(page)
            window.extensions._select(name, page)
            self.assertTrue(window.farm_banner.isVisible())
            self.assertIn("全部设备", window.windowTitle())
            window.render(window.info)
            self.assertFalse(window.record_btn.isVisible())
            self.assertFalse(window.connect_btn.isVisible())
            self.assertFalse(any(b.isVisible() and b.text()=="打印机切换"
                                 for b in window.findChildren(QPushButton)))
            window.switch(False)
            self.assertTrue(window.record_btn.isVisible())
            self.assertFalse(window.farm_banner.isVisible())
        window.close()

    def test_welcome_resumes_paired_printer_once_and_only_prompts_when_needed(self):
        from a1risk import desktop
        from a1risk.portable import Window

        rec = desktop.discover.return_value
        rec.update(host="192.168.1.5", ca="saved", paired_lan=True, watch=False, video_enabled=False)
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        self.assertTrue(window.start.isVisible())
        self.assertEqual(window.start.text(), "开启本机记录")
        self.assertFalse(window.resume_btn.isVisible())
        with patch.object(window, "pair") as pair, patch.object(desktop, "start", return_value={}) as start:
            window.start.click()
            window.start.click()
            self.wait_idle(window)
            pair.assert_not_called()
            start.assert_called_once_with(self.root, code="", host=rec["host"], certificate="saved",
                                          watch=False, video=False)
            for state, caption in ((dict(running=True), "查看采集状态"),
                                   (dict(running=False, paired_lan=False), "连接 A1")):
                rec.update(state)
                window.refresh()
                self.wait_idle(window)
                self.assertEqual(window.start.text(), caption)
                window.start.click()
                pair.assert_called_once_with()
                pair.reset_mock()
            self.assertEqual(start.call_count, 1)

    def test_upgrade_dialog_has_one_exit_and_escape_also_cancels(self):
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from a1risk.portable import Window

        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        self.wait_idle(window)
        captions = []

        def close_dialog():
            dlg = self.app.activeModalWidget()
            controls = [b for b in dlg.findChildren(QPushButton) if b.text() in ("取消", "关闭")]
            captions.append([b.text() for b in controls])
            if len(captions) == 1 and controls:
                controls[0].click()
            else:
                QTest.keyClick(dlg, Qt.Key_Escape)

        with patch.object(window, "dispatch") as dispatch:
            for _ in range(2):
                QTimer.singleShot(30, close_dialog)
                window.upgrade_dialog()
                self.assertIsNone(self.app.activeModalWidget())
            dispatch.assert_not_called()
        self.assertEqual(captions, [["关闭"], ["关闭"]])

    def test_one_matching_slice_attaches_directly_while_an_ambiguous_choice_can_be_cancelled(self):
        from a1risk.portable import Window, QFileDialog, QInputDialog, QMessageBox
        from test_pipeline import sliced

        self.store.record_run("fixture", {"id": 2, "status": "completed", "plate_id": 4})
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        self.assertEqual(window.row["chosen_plate"], 4)
        self.assertIsNone(window.row["plate"])
        path = self.root / "sample.gcode.3mf"
        with (patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")),
              patch.object(QInputDialog, "getItem", return_value=("", False)) as choose,
              patch.object(QMessageBox, "question", return_value=QMessageBox.No) as conflict):
            path.write_bytes(sliced((3, 4)))
            window.choose_slice()
            self.wait_idle(window)
            choose.assert_called_once()
            conflict.assert_not_called()
            self.assertIsNone(window.row["plate"])
            path.write_bytes(sliced((3,)))
            window.choose_slice()
            self.wait_idle(window)
            conflict.assert_called_once()
            self.assertIsNone(window.row["plate"])
            path.write_bytes(sliced((4,)))
            window.choose_slice()
            self.wait_idle(window)
            self.assertEqual((choose.call_count, conflict.call_count), (1, 1))
            self.assertEqual(window.row["plate"], 4)

    def test_start_banner_keeps_device_settings_and_hides_after_refresh(self):
        from a1risk import desktop
        from a1risk.portable import Window

        self.store.record_run("fixture", {"id": 3, "status": "printing"})
        live = {"stage": "printing", "source": "fixture", "run": 3}
        (self.root / "连续采集.json").write_text(json.dumps(live), encoding="utf8")
        (self.root / "采集服务.log").write_text("sqlite3.OperationalError: database or disk is full\n")
        rec = desktop.discover.return_value
        rec.update(host="192.168.1.5", ca="cert", paired_lan=True, watch=False, video_enabled=False)
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        self.assertTrue(window.resume_btn.isVisible())
        self.assertTrue(window.find_btn.isVisible())
        self.assertIn("磁盘已满", window.reason.text())
        self.assertIn("状态待核", window.subtitle.text())
        self.assertIn("状态待核", window.jobs.item(0).text())
        with patch.object(desktop, "start", side_effect=ValueError("本次连接失败")) as start:
            window.resume_btn.click()
            self.assertFalse(window.resume_btn.isEnabled())
            self.wait_idle(window)
            start.assert_called_once_with(self.root, code="", host=rec["host"], certificate="cert", watch=False, video=False)
            self.assertTrue(window.resume_btn.isEnabled())
            self.assertIn("本次连接失败", window.reason.text())
        rec.update(paused=True)
        window.refresh()
        self.wait_idle(window)
        with patch.object(window, "pair") as pair, patch.object(desktop, "start") as resume:
            window.resume_btn.click()
            self.wait_idle(window)
            pair.assert_not_called()
            resume.assert_called_once_with(self.root, code="", host=rec["host"], certificate="cert",
                                           watch=False, video=False)
        rec.update(paused=False, running=True)
        window.refresh()
        self.wait_idle(window)
        self.assertFalse(window.resume_btn.isVisible())
        self.assertNotIn("待核", window.subtitle.text())
        rec.update(running=False)
        window.exiting = True
        window.close()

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
        self.addCleanup(self.dispose_window, window)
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
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)

        def find(parent, text):
            return next(b for b in parent.findChildren(QPushButton) if b.text() == text and b.isVisible())

        fleet = find(window, "打印机切换")
        release = find(window, "释放空间")
        self.assertTrue(window.pages.currentWidget().isAncestorOf(fleet))
        window.switch(True)
        self.assertFalse(fleet.isVisible())
        self.assertTrue(release.isVisible())
        window.switch(False)
        self.assertTrue(fleet.isVisible())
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

            fleet.click()
            self.assertIsNone(self.app.activeModalWidget())
            QTimer.singleShot(80, in_fleet)
            find(window, "管理设备").click()
            self.wait_idle(window)
            self.assertEqual(clean.call_count, 2)
            clean.assert_called_with(self.root, parents[0])

    def test_confirmed_contribution_filter_and_detail_survive_reload(self):
        from a1risk import contributions as c, github
        from a1risk.portable import Window
        self.add_run()
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        record = window.row["id"]
        with patch("a1risk.portable.confirm", return_value=True):
            window.choices["visibly_complete"].click()
        self.wait_idle(window)
        for channel in ("training", "originals", "originals"):
            c.save_receipts(self.store, [record], channel, "d"*64, github.WEB + "/pull/43")
        window.refresh()
        self.wait_idle(window)
        window.tabs[2].click()
        self.assertEqual(window.jobs.count(), 0)
        window.tabs[3].click()
        self.assertEqual(window.jobs.count(), 1)
        self.assertIn("原件 #43", window.verdict.text())
        self.assertIn("训练表 #43", window.verdict.text())
        self.assertEqual(c.review_counts(self.root, with_contributed=True), (0, 0, 1))

    def test_native_review_filter_and_exclusion(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton

        from a1risk.portable import Window

        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        self.assertEqual(window.pages.currentIndex(), 0)
        self.add_run()
        window.refresh()
        self.wait_idle(window)
        self.assertEqual(window.pages.currentIndex(), 1)
        self.assertEqual(window.jobs.count(), 1)
        with patch("a1risk.portable.confirm", return_value=False) as prompt:
            window.choices["visibly_complete"].click()
            prompt.assert_not_called()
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
        with patch("a1risk.portable.confirm", return_value=False) as prompt:
            window.choices["visible_failure"].click()
            prompt.assert_not_called()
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
        from PySide6.QtWidgets import QCheckBox

        from a1risk.annotation_ui import Review

        pix = QPixmap(800, 400)
        pix.fill(Qt.white)
        row = {"layers": 75, "video": True, "reason": None, "share_annotation": True}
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
        self.assertFalse(any(
            "分享" in box.text() or "私下交换" in box.text()
            for box in dlg.findChildren(QCheckBox)
        ))
        self.assertNotIn("share_annotation", dlg.values)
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
        self.assertIn("接缝鼓包", dlg.entry_list.item(0).text())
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
        self.assertIn("接缝凹陷", reopened.entry_list.item(0).text())
        reopened.custom.clear()
        self.assertEqual(reopened.issues, ["warp"])
        self.assertTrue(reopened.options["other"].isEnabled())
        reopened.save()
        self.assertIsNone(reopened.values["custom_issue"])
        self.assertEqual(reopened.values["annotation"]["layer"], 12)

    def test_layer_drafts_save_reopen_and_delete_only_one(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMessageBox
        from a1risk.annotation_ui import Review
        from a1risk.dashboard import api, public_row, local_rows

        self.add_run()

        def current():
            return public_row(local_rows(self.store)[0])

        def edit(row):
            dlg = Review(None, row, {}, None, fail=False)
            self.addCleanup(dlg.deleteLater)
            dlg.show()
            self.app.processEvents()
            return dlg

        def commit(dlg):
            dlg.save()
            self.assertTrue(dlg.values, dlg.hint.text())
            row = current()
            api(self.store, "review", dict(id=row["id"], version=row["version"],
                                           confirmed_without_video=True, **dlg.values))
            return current()

        dlg = edit(current())
        dlg.layer.setValue(8)
        dlg.options["warp"].click()
        dlg.add_entry.click()
        self.assertEqual((dlg.issues, dlg.layer.value()), ([], 0))
        dlg.layer.setValue(42)
        dlg.options["shift"].click()
        dlg.custom.setText("左后方外壁错位")
        dlg.options["underextrusion"].click()
        view = dlg.entry_list
        for i in (0, 1, 0):
            QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=view.visualItemRect(view.item(i)).center())
            self.assertEqual(dlg.layer.value(), [8, 42][i])
            self.assertEqual(dlg.custom.text(), ["", "左后方外壁错位"][i])
            self.assertEqual(dlg.options["warp"].isChecked(), i == 0)
        row = commit(dlg)
        self.assertEqual(row["label"], "visibly_complete")
        self.assertEqual([e["issues"] for e in row["annotation"]["entries"]],
                         [["warp"], ["shift", "other", "underextrusion"]])
        reopened = edit(row)
        reopened.entry_list.setCurrentRow(1)
        self.assertEqual((reopened.layer.value(), reopened.custom.text()), (42, "左后方外壁错位"))
        reopened.layer.setValue(43)
        self.assertFalse(hasattr(reopened, "promote"))
        self.assertIn("第 1 条", reopened.entry_list.item(0).text())
        self.assertIn("第 2 条", reopened.entry_list.item(1).text())
        reopened.outcome.button(1).click()
        row = commit(reopened)
        self.assertEqual((row["reason"], row["annotation"]["layer"]), (None, None))
        self.assertEqual([e["layer"] for e in row["annotation"]["entries"]], [8, 43])
        self.assertCountEqual(row["annotation"]["issues"], ["warp", "shift", "other", "underextrusion"])
        cancelled = edit(row)
        cancelled.custom.clear()
        cancelled.layer.setValue(2)
        cancelled.reject()
        self.assertEqual(row, current())
        final = edit(row)
        final.entry_list.setCurrentRow(1)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            final.remove_entry.click()
        self.assertEqual(final.layer.value(), 8)
        self.assertEqual(commit(final)["annotation"], {"issues": ["warp"], "layer": 8, "regions": []})

    def test_old_annotation_can_be_extended_without_overwriting_or_empty_drafts(self):
        from a1risk.annotation_ui import Review

        row = dict(layers=75, video=False, reason="warp",
                   annotation=dict(issues=["warp", "shift"], layer=10, regions=[]))
        dlg = Review(None, row, {}, None)
        self.addCleanup(dlg.deleteLater)
        dlg.add_entry.click()
        dlg.save()
        self.assertIsNone(dlg.values)
        self.assertIn("第 2 条", dlg.hint.text())
        dlg.options["warp"].click()
        dlg.layer.setValue(31)
        dlg.save()
        first, second = dlg.values["annotation"]["entries"]
        self.assertEqual((first["issues"], first["layer"]), (["warp", "shift"], 10))
        self.assertEqual((second["issues"], second["layer"]), (["warp"], 31))
        self.assertNotIn("entries", row["annotation"])

    def test_prediction_can_retry_the_same_file_and_plate_after_failure(self):
        from a1risk.portable import Window, QMessageBox
        from test_pipeline import sliced

        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
        window.show()
        self.wait_idle(window)
        window.predict_tab.click()
        path = self.root / "retry.3mf"
        path.write_bytes(b"unfinished")
        with patch.object(QMessageBox, "warning") as warning:
            window.prediction.load(path, plate=4)
            self.wait_idle(window)
            warning.assert_not_called()
        self.assertTrue(window.prediction.load_error.isVisible())
        self.assertIn(path.name, window.prediction.load_error.text())
        self.assertTrue(window.prediction.retry.isVisible())
        path.write_bytes(sliced((3, 4)))
        window.prediction.retry.click()
        self.wait_idle(window)
        self.assertTrue(window.prediction.load_error.isHidden())
        self.assertTrue(window.prediction.results.isVisible())
        self.assertEqual(window.prediction.plates.currentData(), 4)

    def test_prediction_persists_during_refresh(self):
        from a1risk.portable import Window

        path = self.root / "test.gcode"
        path.write_text(
            "; printer_model = Bambu Lab A1\n; total filament weight [g] : 2.5\n; max_z_height: 8\nG1 E1\n"
        )
        window = Window(self.root)
        self.addCleanup(self.dispose_window, window)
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
