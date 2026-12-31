"""Native settings regressions using a synthetic summary and temporary user data."""

import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from a1risk import preferences

HAS_QT = importlib.util.find_spec("PySide6") is not None
if HAS_QT:
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from a1risk import quick_switch
    from a1risk.portable import Window


@unittest.skipUnless(HAS_QT, "install the desktop extra for native UI tests")
class PreferencesUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.scratch / "用户")}))
        os.environ.pop("A1_REDUCE_MOTION", None)
        for name in ("a1ReduceMotion", "a1FrameLimit", "a1SmoothWheel"):
            self.addCleanup(self.app.setProperty, name, self.app.property(name))

        self.summary = {
            "calibration": {"due": False},
            "recorder": {"running": False, "host": ""},
            "records": [],
            "error": "",
        }

        def complete_summary(window, action, params, callback, wait=""):
            self.assertEqual((action, params, wait), ("summary", {}, ""))
            window.completed((action, callback, wait, window.profile_epoch), self.summary, "")

        self.enterContext(patch.object(Window, "dispatch", autospec=True, side_effect=complete_summary))
        self.enterContext(patch("a1risk.portable.Recorders"))
        self.window = self.new_window("主库")

    def new_window(self, name):
        window = Window(self.scratch / name)
        self.addCleanup(self.dispose, window)
        window.poll.stop()
        window.ticker.stop()
        window.resize(1200, 700)
        window.show()
        window.activateWindow()
        self.app.processEvents()
        return window

    def dispose(self, window):
        window.exiting = True
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def assert_selected(self, *expected):
        win = self.window
        buttons = (win.review_tab, win.predict_tab, win.rail.settings, win.rail.manage)
        self.assertEqual(tuple(button for button in buttons if button.isChecked()), expected)

    def select_option(self, page, key, value):
        control = page.controls[key]
        index = control.findData(value)
        self.assertGreaterEqual(index, 0)
        control.setCurrentIndex(index)

    def assert_controls(self, page, value):
        for key in ("mode", "cap", "rail"):
            self.assertEqual(page.controls[key].currentData(), getattr(value, key))
        for key in ("smooth", "meter"):
            self.assertEqual(page.controls[key].isChecked(), getattr(value, key))

    def test_ctrl_comma_sidebar_and_manager_keep_one_selected_page(self):
        win = self.window
        self.assert_selected(win.review_tab)
        QTest.keyClick(win, Qt.Key_Comma, Qt.ControlModifier)
        page = win.settings_page
        self.assertIsNotNone(page)
        self.assertIs(win.pages.currentWidget(), page)
        self.assert_selected(win.rail.settings)
        self.assertTrue(win.windowTitle().endswith("设置"))
        self.assertEqual([page.tabs.button(i).text() for i in range(3)],
                         ["界面与动效", "打印与设备", "应用与数据"])
        for control in (win.record_btn, win.account_btn, win.cleanup_btn, win.upgrade, win.directory_btn):
            self.assertFalse(control.isVisible())

        page.tabs.button(2).click()
        self.assertEqual(page.stack.currentIndex(), 2)
        self.assertTrue(page.tabs.button(2).isChecked())
        win.rail.manage.click()
        self.assertIs(win.pages.currentWidget(), win.extensions.manager)
        self.assert_selected(win.rail.manage)
        win.rail.settings.click()
        self.assertIs(win.pages.currentWidget(), page)
        self.assert_selected(win.rail.settings)
        self.assertEqual(page.stack.currentIndex(), 2)

        win.predict_tab.click()
        self.assertIs(win.pages.currentWidget(), win.prediction)
        self.assert_selected(win.predict_tab)
        self.assertTrue(win.record_btn.isVisible())
        self.assertTrue(win.directory_btn.isVisible())

    def test_settings_and_tab_stay_selected_when_summary_changes(self):
        win = self.window
        win.rail.settings.click()
        page = win.settings_page
        page.tabs.button(1).click()

        self.summary["records"] = [{"review_group": "ready", "video": False}]
        with patch.object(win, "show_rows") as update_rows:
            win.refresh()
            update_rows.assert_called_once()
            self.assertIs(win.pages.currentWidget(), page)
            self.assertEqual(page.tabs.checkedId(), 1)
            self.assert_selected(win.rail.settings)

            win.review_tab.click()
            self.assertEqual(win.pages.currentIndex(), 1)
            self.assert_selected(win.review_tab)

    def test_quick_search_finds_settings_and_opens_with_enter(self):
        win = self.window
        QTest.keyClick(win, Qt.Key_K, Qt.ControlModifier)
        picker = win.findChild(quick_switch.Jump)
        self.assertIsNotNone(picker)
        self.assertTrue(picker.isVisible())
        QTest.keyClicks(picker.term, "fps")
        self.assertEqual([item[0] for item in picker.results], ["帧率上限"])
        QTest.keyClick(picker.term, Qt.Key_Return)
        self.assertIsNotNone(win.settings_page)
        self.assertEqual(win.settings_page.feedback.text(), "帧率上限")
        self.assertIs(win.pages.currentWidget(), win.settings_page)
        self.assert_selected(win.rail.settings)

    def test_farm_actions_use_existing_routes_only_after_a_click(self):
        win = self.window
        ext = win.extensions
        with patch.object(ext, "launch", return_value=True) as launch:
            win.rail.settings.click()
            page = win.settings_page
            page.tabs.button(1).click()
            self.assertFalse(page.actions["settings"].isEnabled())
            self.assertFalse(page.actions["network"].isEnabled())
            self.assertTrue(page.missing.isVisible())
            launch.assert_not_called()

            key = "a1_print_queue"
            metadata = {"name": "队列管理", "description": "离线测试用"}
            ext.entries[key] = (metadata, True, "")
            win.rail.rebuild([(key, metadata)], launch)
            win.rail.settings.click()
            self.assertTrue(page.actions["settings"].isEnabled())
            self.assertTrue(page.actions["network"].isEnabled())
            self.assertFalse(page.missing.isVisible())
            launch.assert_not_called()
            page.actions["settings"].click()
            page.actions["network"].click()
            self.assertEqual(launch.call_args_list, [call(key, "settings"), call(key, "network")])

            launch.reset_mock()
            routes = {route[0]: route[-1] for route in quick_switch.destinations(win)}
            routes["调度设置"]()
            routes["设备与网络"]()
            self.assertEqual(launch.call_args_list, [call(key, "settings"), call(key, "network")])
            self.assertFalse(ext.opened)

    def test_default_controls_save_immediately_and_reopen_in_another_library(self):
        win = self.window
        win.rail.settings.click()
        page = win.settings_page
        self.assert_controls(page, preferences.Preferences())
        self.assertFalse(page.defaults.isEnabled())
        self.assertFalse(preferences.path().exists())

        self.select_option(page, "mode", "full")
        self.select_option(page, "cap", 144)
        page.controls["smooth"].click()
        page.controls["meter"].click()
        self.select_option(page, "rail", "compact")
        value = preferences.Preferences("full", 144, False, True, "compact")

        self.assert_controls(page, value)
        self.assertEqual(preferences.load(), value)
        self.assertEqual(win.prefs, value)
        self.assertEqual(self.app.property("a1FrameLimit"), 144)
        self.assertFalse(self.app.property("a1SmoothWheel"))
        self.assertTrue(win.meter.isVisible())
        self.assertTrue(win.rail.compact)
        win.exiting = True
        win.close()

        reopened = self.new_window("另一台 A1")
        reopened.rail.settings.click()
        self.assert_controls(reopened.settings_page, value)
        self.assertEqual(reopened.prefs, value)
        self.assertTrue(reopened.meter.isVisible())
        self.assertTrue(reopened.rail.compact)

    def test_restore_updates_all_controls_and_persisted_values(self):
        win = self.window
        win.rail.settings.click()
        page = win.settings_page
        win.apply_preferences(preferences.Preferences("full", 120, False, True, "compact"))
        self.assertTrue(page.defaults.isEnabled())
        page.defaults.click()

        defaults = preferences.Preferences()
        self.assert_controls(page, defaults)
        self.assertEqual(win.prefs, defaults)
        self.assertEqual(preferences.load(), defaults)
        self.assertFalse(win.meter.isVisible())
        self.assertIsNone(win.rail.manual)
        self.assertFalse(page.defaults.isEnabled())

    def test_failed_save_reverts_controls_and_runtime_state(self):
        win = self.window
        win.rail.settings.click()
        page = win.settings_page
        old = preferences.Preferences("full", 90, True, False, "wide")
        win.apply_preferences(old)
        previous_bytes = preferences.path().read_bytes()

        with patch.object(preferences, "save", side_effect=OSError("filesystem refused write")) as save:
            page.controls["meter"].click()
            self.assertFalse(page.controls["meter"].isChecked())
            self.assertFalse(win.meter.isVisible())
            win.rail.collapse.click()
            self.assertFalse(win.rail.compact)
            self.assertEqual(save.call_count, 2)

        self.assertIn("保存失败", page.feedback.text())
        self.assert_controls(page, old)
        self.assertEqual(win.prefs, old)
        self.assertEqual(preferences.path().read_bytes(), previous_bytes)
        self.assertFalse(win.rail.manual)

    def test_narrow_window_keeps_settings_reachable_and_restores_explicit_choice(self):
        win = self.window
        win.rail.settings.click()
        page = win.settings_page
        self.select_option(page, "rail", "wide")
        self.assertTrue(win.rail.collapse.isVisible())
        self.assertFalse(win.rail.compact)

        win.resize(900, 660)
        self.app.processEvents()
        self.assertTrue(win.rail.compact)
        self.assertFalse(win.rail.collapse.isVisible())
        self.assertTrue(win.rail.settings.isVisible())
        self.assertEqual(preferences.load().rail, "wide")
        win.review_tab.click()
        win.rail.settings.click()
        self.assertIs(win.pages.currentWidget(), page)
        self.assert_selected(win.rail.settings)

        win.resize(1200, 700)
        self.app.processEvents()
        self.assertFalse(win.rail.compact)
        self.assertTrue(win.rail.collapse.isVisible())
        win.rail.collapse.click()
        self.assertEqual(preferences.load().rail, "compact")
        self.assertEqual(page.controls["rail"].currentData(), "compact")

    def test_setting_search_opens_row_without_triggering_action_and_returns(self):
        win = self.window
        win.predict_tab.click()
        win.open_settings()
        page = win.settings_page
        with patch.object(win, "clean_recordings") as cleanup:
            QTest.keyClick(win, Qt.Key_F, Qt.ControlModifier)
            picker = win.findChild(quick_switch.Jump)
            self.assertTrue(picker.isVisible())
            picker.term.setText("录像 空间")
            self.assertEqual([item[0] for item in picker.results], ["录像与空间"])
            QTest.keyClick(picker.term, Qt.Key_Return)
            self.assertEqual(page.stack.currentIndex(), 2)
            self.assertIs(win.focusWidget(), page.actions["storage"])
            cleanup.assert_not_called()
        self.assertFalse(preferences.path().exists())
        page.back.click()
        self.assertIs(win.pages.currentWidget(), win.prediction)
        self.assertFalse(win.settings_search.isEnabled())

    def test_escape_after_returning_from_settings_preserves_origin(self):
        win = self.window
        win.rail.manage.click()
        win.open_settings()
        win.open_settings()
        QTest.keyClick(win, Qt.Key_Escape)
        self.assertFalse(win.in_settings)
        self.assertIs(win.pages.currentWidget(), win.extensions.manager)
        win.open_settings()
        win._from_settings = ("offline-plugin", False)
        win.back_from_settings()
        self.assertTrue(win.review_tab.isChecked())

    def test_keyboard_choices_and_disabled_setting_search(self):
        win = self.window
        win.open_setting(0, "cap")
        page = win.settings_page
        mode = page.controls["mode"]
        self.assertFalse(page.controls["cap"].isEnabled())
        QTest.keyClick(mode.buttons.button(0), Qt.Key_Right)
        self.assertEqual(win.prefs.mode, "full")
        self.assertTrue(page.controls["cap"].isEnabled())
        win.open_setting(0, "cap")
        self.assertIs(win.focusWidget(), page.controls["cap"])
        QTest.keyClick(mode.buttons.button(1), Qt.Key_Right)
        self.assertEqual(win.prefs.mode, "off")
        self.assertFalse(page.test.isEnabled())
        self.assertFalse(page.controls["smooth"].isEnabled())

    def test_target_tracks_screen_without_writing_a_preference(self):
        win = self.window
        win.open_settings()
        page = win.settings_page
        self.select_option(page, "mode", "full")
        self.select_option(page, "cap", 144)
        with patch("a1risk.motion.screen_rate", return_value=240.):
            win.rate_changed()
            self.assertEqual(page.display.text(), "240 Hz")
            self.assertEqual(page.target.text(), "144 FPS")
            page.test.click()
            self.assertTrue(page.preview.running)
        with patch("a1risk.motion.screen_rate", return_value=59.94):
            win.rate_changed()
            self.assertEqual(page.display.text(), "60 Hz")
            self.assertEqual(page.target.text(), "60 FPS")
            self.assertFalse(page.preview.running)
            self.assertEqual(page.result.text(), "— FPS")
        self.assertEqual(preferences.load().cap, 144)
