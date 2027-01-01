"""Clock timing and rendering regressions. No real screens or printers required."""
import importlib.util
import os
import unittest
from unittest.mock import Mock, patch

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from a1risk import motion
from a1risk.preferences_ui import FrameMeter, Preview, fps
from a1risk.workspace_ui import SideRail, WorkspaceBody


class TimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        motion.install(cls.app)

    def setUp(self):
        for name in ("a1ReduceMotion", "a1FrameLimit", "a1SmoothWheel"):
            self.addCleanup(self.app.setProperty, name, self.app.property(name))
        self.enterContext(patch.dict(os.environ, {"A1_REDUCE_MOTION": "0"}))
        motion.configure(self.app, mode="full")

    def show(self, widget):
        widget.show()
        self.app.processEvents()
        self.addCleanup(self.dispose, widget)
        return widget

    def dispose(self, widget):
        widget.close()
        widget.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def test_one_clock_retimes_a_running_animation_for_the_display(self):
        with patch("a1risk.motion.screen_rate", return_value=240.) as display:
            widget = self.show(QWidget())
            motion.animate(widget, "test", 0., 1., lambda v: None)
            clock = widget._ease_test.clock
            self.assertAlmostEqual(clock.interval, 1/240)
            motion.animate(widget, "another", 0., 1., lambda v: None)
            self.assertIs(widget._ease_another.clock, clock)
            motion.configure(self.app, cap=120)
            self.assertAlmostEqual(clock.interval, 1/120)
            display.return_value = 59.94
            clock.retime()
            self.assertAlmostEqual(clock.interval, 1/59.94)
            motion.cancel(widget, "another")
            motion.cancel(widget, "test")
            self.assertFalse(clock.playing)
            self.assertFalse(clock.timer.isActive())

    def test_disabling_motion_finishes_once_and_environment_wins(self):
        widget = self.show(QWidget())
        values, done = [], []
        motion.animate(widget, "slide", 0., 1., values.append, 350, lambda: done.append(True))
        os.environ["A1_REDUCE_MOTION"] = "1"
        motion.configure(self.app, mode="full")
        self.assertFalse(motion.enabled(widget))
        self.assertEqual(values, [0., 1.])
        self.assertEqual(done, [True])
        self.assertIsNone(widget._ease_slide)
        self.assertFalse(motion.clock().playing)

    def test_retiming_stops_only_inertial_scrolling_when_requested(self):
        widget = self.show(QWidget())
        motion.animate(widget, "wheel", 0, 300, lambda v: None)
        motion.animate(widget, "width", 1., 0., lambda v: None)
        motion.configure(self.app, smooth=False)
        self.assertIsNone(widget._ease_wheel)
        self.assertIn(widget._ease_width, motion.clock().playing)
        motion.cancel(widget, "width")

    def test_navigation_does_not_skip_its_opening_after_layout(self):
        widget = self.show(QWidget())
        values = []
        motion.animate(widget, "page", 0., 1., values.append, 250, curve=motion.QEasingCurve.Linear)
        run = widget._ease_page
        run.pause()
        run.advance(run.began+.052, 1/240)
        self.assertGreater(values[-1], 0.)
        self.assertLess(values[-1], .10)
        run.advance(run.began+.33, 1/240)
        self.assertEqual(values[-1], 1.)
        self.assertIsNone(widget._ease_page)

    def test_hidden_or_destroyed_track_cannot_keep_clock_alive(self):
        burn = self.show(QWidget())
        done = Mock()
        motion.animate(burn, "slide", 0., 1., lambda v: None, done=done)
        burn.hide()
        burn._ease_slide.advance(burn._ease_slide.began+.004, 1/240)
        done.assert_called_once()
        disposable = QWidget()
        disposable.show()
        motion.animate(disposable, "slide", 0., 1., lambda v: None)
        run = disposable._ease_slide
        disposable.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        run.advance(run.began+.02, 1/240)
        self.assertNotIn(run, motion.clock().playing)

    def test_preview_samples_distinct_painted_positions_only_and_cancels(self):
        p = self.show(Preview())
        p.start()
        p._ease_preview.pause()
        self.assertEqual(p.samples, [])
        p._step(.1)
        p._step(.2)
        p.grab()
        p.grab()
        self.assertEqual(len(p.samples), 1)
        p._step(.4)
        p.grab()
        self.assertEqual(len(p.samples), 2)
        p.hide()
        self.assertFalse(p.running)
        self.assertIsNone(p._ease_preview)
        self.assertFalse(p.samples)

    def test_preview_finishes_without_restart_on_repaint(self):
        p = self.show(Preview())
        finished = []
        p.completed.connect(lambda: finished.append(True))
        p.start()
        run = p._ease_preview
        run.pause()
        for t in (0, 500, 1100, 2200):
            run.setCurrentTime(t)
            p.grab()
        p.grab()
        self.assertEqual(finished, [True])
        self.assertFalse(p.running)
        self.assertEqual(len(p.samples), 4)

    def test_meter_uses_elapsed_time_and_rejects_duplicate_updates(self):
        self.assertEqual(fps([0., .02, .04, .06]), "50 FPS")
        self.assertEqual(fps([1.]), "— FPS")
        meter = self.show(FrameMeter())
        clock = Mock()
        with patch("a1risk.motion.clock", return_value=clock), patch(
                "a1risk.preferences_ui.perf_counter", side_effect=[1., 1.01, 1.02, 1.03]):
            for seq in (1, 1, 2, 2, 3, 4, 4):
                clock.sequence = seq
                meter.record()
        self.assertEqual(meter.text(), "100 FPS")
        self.assertEqual(len(meter.samples), 4)
        meter.hide()
        self.assertFalse(meter.idle.isActive())
        self.assertEqual(meter.text(), "— FPS")

    def test_rail_snapshot_cannot_receive_click_for_underlying_control(self):
        rail = SideRail()
        rail.finish()
        body = self.show(WorkspaceBody(self.show(rail)))
        body.resize(640, 400)
        rail.toggle()
        self.assertIsNotNone(body.image)
        self.assertTrue(body.cover.isVisible())
        QTest.mouseClick(body.cover, Qt.LeftButton)
        self.assertIsNone(body.image)
        self.assertEqual(body.rect(), body.client.geometry())
        self.assertEqual(rail.width(), 86)
        self.assertFalse(body.cover.isVisible())

    def test_snapshot_does_not_call_a_plugin_render_handler(self):
        class DevicePanel(QWidget):
            visits = 0

            def render(self, *_):
                self.visits += 1

        page = DevicePanel()
        page.setStyleSheet("background:#40759c;")
        self.show(page)
        pixmap = motion.snapshot(page)
        self.assertEqual(pixmap.toImage().pixelColor(4, 4).name(), "#40759c")
        self.assertEqual(page.visits, 0)

    def test_destination_cache_preserves_selection_after_the_outline_fades(self):
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QColor, QPainter
        from a1risk.workspace_ui import WorkspaceStack

        class Selected(QWidget):
            def paintEvent(self, event):
                with QPainter(self) as painter:
                    lit = stack._slide.selection_strength == 1.
                    painter.fillRect(self.rect(), QColor("#141517"))
                    if lit:
                        painter.fillRect(QRect(140, 10, 70, 23), QColor("#70b3fe"))

        stack = WorkspaceStack()
        stack.addWidget(QWidget())
        stack.addWidget(Selected())
        self.show(stack)
        stack.setCurrentIndex(1)
        slide = stack._slide
        slide.track_selection(QRect(40, 60, 100, 20), QRect(140, 10, 70, 23))
        run = slide._ease_page
        run.pause()
        run.setCurrentTime(39)
        self.assertEqual(slide.selection_strength, 0.)
        self.assertIsNotNone(slide._landing)
        self.assertEqual(slide._incoming.toImage().pixelColor(155, 18).name(), "#141517")
        run.setCurrentTime(210)
        self.assertEqual(slide.selection_strength, 1.)
        shot = stack.grab().toImage()
        ratio = shot.devicePixelRatio()
        self.assertEqual(shot.pixelColor(round(155*ratio), round(18*ratio)).name(), "#70b3fe")
        run.setCurrentTime(242)
        self.assertIsNone(slide._incoming)
        self.assertIsNone(slide._landing)

    def test_early_layout_change_keeps_slide_but_real_window_resize_releases_it(self):
        from a1risk.workspace_ui import WorkspaceStack
        parent = QWidget()
        parent.resize(680, 550)
        stack = WorkspaceStack(parent)
        stack.resize(600, 400)
        for _ in range(2):
            stack.addWidget(QWidget())
        self.show(parent)
        stack.setCurrentIndex(1)
        stack.resize(600, 412)
        self.assertTrue(stack._slide.isVisible())
        self.assertEqual(stack._slide.height(), 412)
        parent.resize(680, 580)
        stack.resize(600, 442)
        self.assertFalse(stack._slide.isVisible())
        self.assertIsNone(stack._slide._frame)
