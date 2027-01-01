"""Exercise real Qt input and animation targets using only an isolated application."""
import importlib.util
import os
import unittest

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt, QPoint, QPointF
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from a1risk import motion
from a1risk.workspace_ui import WorkspaceStack, Switch, SideRail


class MotionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        motion.install(cls.app)

    def setUp(self):
        previous = self.app.property("a1ReduceMotion")
        self.addCleanup(self.app.setProperty, "a1ReduceMotion", previous)
        self.app.setProperty("a1ReduceMotion", False)

    def show(self, obj):
        obj.show()
        self.addCleanup(obj.deleteLater)
        self.addCleanup(obj.close)
        QTest.qWait(25)
        return obj

    def test_retarget_live_page_and_farm_move_name(self):
        class Page(QWidget):
            def move(self, job, index):
                raise AssertionError("Page placement must never reorder a job")
        stack = WorkspaceStack()
        for _ in range(3):
            stack.addWidget(Page())
        self.show(stack)
        for i in (1, 2, 0, 1):
            stack.setCurrentIndex(i)
            self.assertIs(stack.currentWidget(), stack.widget(i))
            self.assertNotEqual(stack.currentWidget().pos(), QPoint())
            self.assertTrue(stack._slide.testAttribute(Qt.WA_TransparentForMouseEvents))
            QTest.qWait(20)
        QTest.qWait(295)
        self.assertEqual(stack.currentWidget().pos(), QPoint())
        self.assertTrue(stack._slide.isHidden())
        self.app.setProperty("a1ReduceMotion", True)
        stack.setCurrentIndex(0)
        self.assertTrue(stack._slide.isHidden())
        self.assertEqual(stack.currentWidget().pos(), QPoint())

    def test_transition_retarget_captures_only_the_current_composition(self):
        from PySide6.QtGui import QColor
        stack = WorkspaceStack()
        stack.resize(560, 300)
        for color in ("#713043", "#254879", "#563874"):
            page = QWidget()
            page.setStyleSheet("background:" + color)
            stack.addWidget(page)
        self.show(stack)
        stack.setCurrentIndex(1)
        slide = stack._slide
        self.assertIsNotNone(slide._frame)
        run = slide._ease_page
        run.pause()
        run.setCurrentTime(34)
        shot = stack.grab().toImage()
        ratio = shot.devicePixelRatio()
        # The outgoing surface covers the full page until it loses focus.
        self.assertEqual(shot.pixelColor(int(35*ratio), int(90*ratio)), QColor("#713043"))
        self.assertEqual(shot.pixelColor(int(520*ratio), int(90*ratio)), QColor("#713043"))
        stack.setCurrentIndex(2)
        self.assertEqual(slide._frame.toImage(), shot)
        stack.resize(640, 330)
        self.app.processEvents()
        self.assertTrue(slide.isHidden())
        self.assertIsNone(slide._frame)
        self.assertIsNone(slide._soft)
        self.assertEqual(stack.currentWidget().pos(), QPoint())
        stack.setCurrentIndex(0)
        stack.hide()
        self.assertIsNone(slide._frame)
        self.assertFalse(getattr(slide, "_ease_page", None))

    def test_covered_control_cannot_receive_a_click_for_departing_page(self):
        stack = WorkspaceStack()
        stack.addWidget(QWidget())
        page = QWidget()
        stack.addWidget(page)
        button = motion.ActionButton("确认", page)
        button.setGeometry(320, 90, 100, 30)
        calls = []
        button.clicked.connect(lambda: calls.append(1))
        self.show(stack)
        stack.setCurrentIndex(1)
        stack._slide._ease_page.pause()
        QTest.mouseClick(button, Qt.LeftButton)
        self.assertEqual(calls, [])
        self.assertTrue(stack._slide.isHidden())
        QTest.mouseClick(button, Qt.LeftButton)
        self.assertEqual(calls, [1])

    def test_glide_retarget_preserves_momentum_and_finishes(self):
        owner = self.show(QWidget())
        values = []
        motion.glide(owner, "test", 0, 150, values.append, 230)
        first = owner._ease_test
        first.pause()
        first.setCurrentTime(43)
        here = values[-1]
        speed = first._velocity[0]
        self.assertGreater(speed, 0)
        motion.glide(owner, "test", here, 300, values.append, 230)
        run = owner._ease_test
        run.pause()
        self.assertEqual(here, values[-1])
        self.assertAlmostEqual(speed, run._velocity[0])
        run.setCurrentTime(5)
        self.assertGreater(values[-1], here)
        motion.glide(owner, "test", values[-1], 0, values.append, 140)
        QTest.qWait(235)
        self.assertIsNone(owner._ease_test)
        self.assertEqual(values[-1], 0)
        self.app.setProperty("a1ReduceMotion", True)
        motion.glide(owner, "test", 0, 123, values.append, 170)
        self.assertEqual(values[-1], 123)
        self.assertIsNone(owner._ease_test)

    def test_quick_switch_interrupt_retargets_then_opens_once(self):
        from unittest.mock import patch
        from a1risk import quick_switch
        host = self.show(QWidget())
        host.resize(1060, 720)
        visits = []
        routes = [(str(i), "工作台", "layers", "qpk" if i == 2 else "abc",
                   lambda i=i: visits.append(i)) for i in range(9)]
        with patch.object(quick_switch, "destinations", return_value=routes):
            picker = quick_switch.Jump(host)
            picker.open()
            QTest.qWait(70)
            QTest.keyClick(picker.term, Qt.Key_Down)
            self.assertEqual(picker.listing.currentRow(), 1)
            self.assertIsNotNone(picker.listing._ease_row)
            QTest.keyClicks(picker.term, "qpk")
            self.assertEqual(len(picker.results), 1)
            QTest.qWait(52)
            self.assertTrue(45 < picker.listing.height() < 360)
            picker.term.clear()
            QTest.qWait(24)
            picker.term.setText("qpk")
            QTest.keyClick(picker.term, Qt.Key_Return)
            self.assertEqual(visits, [2])
            self.assertIsNotNone(host._jump_exit)
            QTest.qWait(230)
            self.assertIsNone(host._jump_exit)
            picker = quick_switch.Jump(host)
            picker.open()
            QTest.qWait(35)
            QTest.keyClick(picker.term, Qt.Key_Escape)
            QTest.qWait(230)
            self.assertEqual(visits, [2])
            self.assertIsNone(host._jump_exit)

    def test_nested_workspace_goes_straight_to_the_requested_tab(self):
        workspace = WorkspaceStack()
        workspace.addWidget(QWidget())
        tabs = WorkspaceStack()
        tabs.addWidget(QWidget())
        tabs.addWidget(QWidget())
        workspace.addWidget(tabs)
        self.show(workspace)
        workspace.setCurrentIndex(1)
        tabs.setCurrentIndex(1)
        self.assertEqual(tabs.currentIndex(), 1)
        self.assertTrue(tabs._slide.isHidden())
        self.assertIsNone(tabs._slide._frame)
        self.assertFalse(workspace._slide.isHidden())
        QTest.qWait(300)
        tabs.setCurrentIndex(0)
        self.assertFalse(tabs._slide.isHidden())
        self.assertIsNotNone(tabs._slide._frame)

    def test_selection_handoff_has_one_highlight_at_arrival(self):
        from PySide6.QtCore import QRect
        stack = WorkspaceStack()
        stack.addWidget(QWidget())
        stack.addWidget(QWidget())
        self.show(stack)
        stack.setCurrentIndex(1)
        route = stack._slide
        route.track_selection(QRect(15, 16, 210, 48), QRect(115, 120, 100, 64))
        run = route._ease_page
        run.pause()
        run.setCurrentTime(95)
        self.assertEqual(route.selection_strength, 0)
        run.setCurrentTime(147)
        self.assertTrue(0 < route.selection_strength < 1)
        run.setCurrentTime(175)
        self.assertEqual(route.selection_strength, 1)
        route.stop()
        self.assertIsNone(route._track)
        self.assertEqual(route.selection_strength, 1)

    def test_controls_never_delay_or_repeat_clicks(self):
        button = self.show(motion.ActionButton("按钮"))
        calls = []
        button.clicked.connect(lambda: calls.append(1))
        QTest.mousePress(button, Qt.LeftButton)
        self.assertGreater(button.pressure, .5)
        QTest.mouseRelease(button, Qt.LeftButton)
        self.assertEqual(len(calls), 1)
        button.click()
        self.assertEqual(len(calls), 2)
        toggle = self.show(Switch("开关"))
        toggle.click()
        self.assertTrue(toggle.isChecked())
        QTest.qWait(45)
        self.assertGreater(toggle.travel, 0)
        self.assertLess(toggle.travel, 1)
        toggle.click()
        QTest.qWait(235)
        self.assertEqual(toggle.travel, 0)
        self.assertFalse(toggle.isChecked())
        self.assertEqual(button.pressure, 0)
        self.assertEqual(len(calls), 2)

    def test_strip_and_collapsed_navigation(self):
        rail = SideRail()
        first = rail.add("起始页面", "check", lambda: None)
        second = rail.add("另一页", "chart", lambda: None)
        rail.finish()
        rail.resize(164, 520)
        first.setChecked(True)
        self.show(rail)
        old = rail.marker.y()
        first.setChecked(False)
        second.setChecked(True)
        self.assertIs(rail.marker.target, second)
        QTest.qWait(50)
        self.assertGreater(rail.marker.y(), old)
        self.assertLess(rail.marker.y(), second.mapTo(rail, QPoint(0, 10)).y())
        rail.toggle()
        QTest.qWait(45)
        rail.toggle()
        QTest.qWait(280)
        self.assertEqual(rail.width(), 164)
        self.assertFalse(rail.compact)
        self.assertTrue(rail.marker.isVisible())

    def test_rail_reflows_labels_as_width_changes_and_honors_reduced_motion(self):
        rail = SideRail()
        row = rail.add("结果标注", "check", lambda: None)
        rail.finish()
        rail.resize(164, 530)
        self.show(rail)
        rail.toggle()
        rail._ease_width.setCurrentTime(52)
        self.app.processEvents()
        self.assertTrue(86 < rail.width() < 164)
        self.assertTrue(43 < row.height() < 58)
        self.assertTrue(rail.label.isHidden())
        self.assertEqual(row.expansion, rail.expansion)
        rail.toggle()
        self.app.setProperty("a1ReduceMotion", True)
        rail.toggle()
        self.assertEqual(rail.width(), 86)
        self.assertEqual(row.height(), 58)
        self.assertIsNone(rail._ease_width)
        rail.toggle()
        self.assertEqual(rail.width(), 164)
        self.assertEqual(row.height(), 43)
        self.assertTrue(rail.label.isVisible())

    def test_queue_count_stays_within_the_viewport_for_the_entire_slide(self):
        rail = SideRail()
        for label in ("结果标注", "炸单预测", "校准助手", "AI 接口"):
            rail.add(label, "chart", lambda: None)
        rail.finish()
        rail.rebuild([("q", {"name": "队列管理", "description": "队列"}),
                      ("o", {"name": "打印下单", "description": "下单"})], lambda key: None)
        row = rail.items["q"]
        row.badge = "10"
        rail.choose("q")
        self.show(rail)
        for height in (740, 440):
            rail.resize(164, height)
            for _ in range(2):
                rail.toggle()
                animation = rail._ease_width
                animation.pause()
                for ms in (*range(0, 225, 8), 225):
                    animation.setCurrentTime(ms)
                    self.app.processEvents()
                    viewport = rail.scroll.viewport()
                    right = row.mapTo(viewport, QPoint(row.width(), 0)).x()
                    self.assertLessEqual(right, viewport.width(), (height, ms))
                self.app.processEvents()

    def test_click_or_touch_scroll_stops_wheel_at_current_row(self):
        area = QScrollArea()
        page = QWidget()
        page.resize(260, 1750)
        button = motion.ActionButton("选中任务", page)
        button.setGeometry(0, 345, 100, 32)
        area.setWidget(page)
        area.resize(320, 230)
        self.show(area)
        bar = area.verticalScrollBar()
        bar.setValue(300)
        clicks = []
        button.clicked.connect(lambda: clicks.append(bar.value()))
        def wheel(pixel=False):
            event = QWheelEvent(QPointF(70, 60), QPointF(70, 60),
                                QPoint(0, -2) if pixel else QPoint(), QPoint(0, -120),
                                Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
            self.app.sendEvent(area.viewport(), event)
        wheel()
        bar._ease_wheel.setCurrentTime(20)
        mid = bar.value()
        self.assertGreater(mid, 300)
        QTest.mouseClick(button, Qt.LeftButton)
        self.assertEqual(clicks, [mid])
        self.assertIsNone(bar._ease_wheel)
        QTest.qWait(185)
        self.assertEqual(bar.value(), mid)
        wheel()
        self.assertIsNotNone(bar._ease_wheel)
        wheel(True)
        self.assertIsNone(bar._ease_wheel)

    def test_wheel_eases_and_reverses_without_an_idle_timer(self):
        area = QScrollArea()
        page = QWidget()
        page.resize(100, 1800)
        area.setWidget(page)
        area.resize(320, 220)
        self.show(area)
        bar = area.verticalScrollBar()
        bar.setValue(300)
        def wheel(angle):
            event = QWheelEvent(QPointF(50, 50), QPointF(50, 50), QPoint(),
                                QPoint(0, angle), Qt.NoButton, Qt.NoModifier,
                                Qt.NoScrollPhase, False)
            self.app.sendEvent(area.viewport(), event)
        wheel(-120)
        wheel(-120)
        self.assertEqual(bar.value(), 300)
        QTest.qWait(65)
        mid = bar.value()
        self.assertGreater(mid, 300)
        wheel(120)
        QTest.qWait(215)
        self.assertLess(bar.value(), mid)
        self.assertIsNone(bar._ease_wheel)


if __name__ == "__main__":
    unittest.main()
