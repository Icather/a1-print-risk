"""Desktop preferences and a short, local Qt paint-rate check."""
from collections import deque
from dataclasses import replace
from math import ceil, cos, pi
from time import perf_counter

from PySide6.QtCore import QEvent, QEasingCurve, QPointF, QRectF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QFrame, QLabel, QScrollArea, QWidget,
)

from . import motion, preferences
from .desktop_ui import button, card, label, layout
from .workspace_ui import Switch, WorkspaceStack, glyph, icon


def fps(samples):
    if len(samples) < 2 or samples[-1] == samples[0]:
        return "— FPS"
    return f"{(len(samples)-1)/(samples[-1]-samples[0]):.0f} FPS"


class FrameMeter(QLabel):
    """Sample completed top-level paints, skipping repeated notifications for one pulse."""

    def __init__(self):
        super().__init__("— FPS")
        self.setAccessibleName("动效重绘帧率")
        self.setToolTip("最近一段动效的窗口重绘频率。静止时暂停，不含屏幕合成耗时。")
        self.setObjectName("build")
        self.setAlignment(Qt.AlignCenter)
        self.setFixedSize(76, 24)
        self.samples = deque(maxlen=180)
        self.last_seq = -1
        self.reported = 0.
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.timeout.connect(self.clear_rate)

    def record(self):
        seq = motion.clock().sequence
        if seq == self.last_seq or not seq:
            return
        self.last_seq = seq
        now = perf_counter()
        if self.samples and now - self.samples[-1] > .15:
            self.samples.clear()
        self.samples.append(now)
        while len(self.samples) > 2 and self.samples[0] < now - .32:
            self.samples.popleft()
        if len(self.samples) >= 4 and now-self.reported >= .08:
            self.setText(fps(self.samples))
            self.reported = now
        self.idle.start(1200)

    def clear_rate(self):
        self.samples.clear()
        self.setText("— FPS")

    def hideEvent(self, event):
        self.idle.stop()
        self.clear_rate()
        super().hideEvent(event)


class Preview(QWidget):
    """Count only new positions that reached the painter, never timer callbacks."""
    completed = Signal()

    def __init__(self):
        super().__init__()
        self.setFixedHeight(34)
        self.progress = self.painted = 0.
        self.running = False
        self.samples = []
        self.setAccessibleName("动效测试轨道")

    def start(self):
        if not motion.enabled(self) or self.running:
            return
        self.samples.clear()
        self.running = True
        self.setToolTip("")
        self.painted = -1.
        motion.animate(self, "preview", 0., 1., self._step, 2200, curve=QEasingCurve.Linear)

    def _step(self, value):
        self.progress = value
        self.update()

    def cancel(self):
        motion.cancel(self, "preview")
        self.running = False
        self.progress = 0.
        self.samples.clear()
        self.setToolTip("")
        self.update()

    def hideEvent(self, event):
        if self.running:
            self.cancel()
            self.completed.emit()
        super().hideEvent(event)

    def intervals(self, p):
        # Each column shows the slowest interval in that part of the test.
        # Use a stable vertical scale relative to the current frame budget.
        width = max(1, self.width() - 24)
        columns = max(1, min(len(self.samples) - 1, width // 5))
        step = width / columns
        start = self.samples[0]
        length = max(.001, self.samples[-1] - start)
        budget = 1 / motion.target_rate(self)
        peaks = [0.] * columns
        for left, right in zip(self.samples, self.samples[1:]):
            col = min(columns - 1, int((right-start)*columns/length))
            peaks[col] = max(peaks[col], (right-left)/budget)
        baseline = self.height() - 3
        p.setPen(Qt.NoPen)
        for i, peak in enumerate(peaks):
            height = min(baseline-1, max(1., peak*10))
            ink = "#d6ad7b" if peak > 2 else "#91acd8" if peak else "#333741"
            p.setBrush(QColor(ink))
            p.drawRoundedRect(QRectF(12+i*step, baseline-height, max(1, step-2), height), 1, 1)
        p.setPen(QPen(QColor(218, 232, 255, 115), 1., Qt.DashLine))
        p.drawLine(QPointF(9, baseline-10), QPointF(width+15, baseline-10))

    def paintEvent(self, event):
        if not self.running and len(self.samples) > 2:
            with QPainter(self) as painter:
                self.intervals(painter)
            return
        width = self.width() - 24
        mid = self.height()/2
        phase = (1-cos(2*pi*self.progress))*.5
        x = 12 + width*phase
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#404653"), 1))
            p.drawLine(QPointF(12, mid), QPointF(width+12, mid))
            for i in range(61):
                h = 9 if i % 10 == 0 else 5 if i % 5 == 0 else 2
                at = 12 + i*width/60
                p.drawLine(QPointF(at, mid-h), QPointF(at, mid+h))
            p.setPen(Qt.NoPen)
            if self.running:
                tail = x + min(132, width*.2) * (1 if self.progress > .5 else -1)
                tail = max(12, min(width+12, tail))
                if abs(tail-x) >= 1:
                    glow = QLinearGradient(tail, mid, x, mid)
                    glow.setColorAt(0., QColor(120, 155, 211, 0))
                    glow.setColorAt(1., QColor("#adc9f5"))
                    p.setBrush(glow)
                    p.drawRoundedRect(QRectF(min(x, tail), mid-1.5, abs(x-tail), 3), 1.5, 1.5)
            p.setBrush(QColor(152, 185, 237, 46))
            p.drawEllipse(QPointF(x, mid), 11, 11)
            p.setBrush(QColor("#c5d7f6"))
            p.drawEllipse(QPointF(x, mid), 5, 5)
        if self.running and self.painted != self.progress:
            self.samples.append(perf_counter())
            self.painted = self.progress
            if self.progress == 1.:
                self.running = False
                self.completed.emit()


class ChoiceBar(QWidget):
    """A short, visible set of choices with one moving selection."""
    currentIndexChanged = Signal(int)

    def __init__(self, options):
        super().__init__()
        self.setFixedSize(255, 36)
        self.values = [value for _, value in options]
        self.position = 0.
        self.index = 0
        self.buttons = QButtonGroup(self)
        box = layout(self, horizontal=True, gap=0, margin=3)
        for i, (name, _) in enumerate(options):
            tab = button(box, name, lambda i=i: self.setCurrentIndex(i), stretch=1)
            tab.setCheckable(True)
            tab.setStyleSheet("""
                QPushButton {padding:0; color:#a0acbe; background:transparent; border:1px solid transparent;
                             border-radius:5px; font-size:13px;}
                QPushButton:hover {color:#e2e7f1;}
                QPushButton:checked {color:#e1e9f8; font-weight:600}
                QPushButton:focus {border:1px solid #8fa4c6}
            """)
            tab.setFocusPolicy(Qt.TabFocus if i == 0 else Qt.NoFocus)
            self.buttons.addButton(tab, i)
            tab.installEventFilter(self)
        self.buttons.button(0).setChecked(True)
        self.setFocusProxy(self.buttons.button(0))

    def currentData(self):
        return self.values[self.index]

    def findData(self, value):
        return self.values.index(value) if value in self.values else -1

    def setCurrentIndex(self, index):
        if index == self.index or not 0 <= index < len(self.values):
            return
        old = self.buttons.button(self.index)
        focused = old.hasFocus()
        old.setFocusPolicy(Qt.NoFocus)
        self.index = index
        target = self.buttons.button(index)
        target.setChecked(True)
        target.setFocusPolicy(Qt.TabFocus)
        self.setFocusProxy(target)
        if focused:
            target.setFocus(Qt.OtherFocusReason)
        motion.animate(self, "choice", self.position, float(index), self._step, 182, curve=QEasingCurve.OutQuint)
        self.currentIndexChanged.emit(index)

    def _step(self, value):
        self.position = value
        self.update()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Left, Qt.Key_Right):
            delta = -1 if event.key() == Qt.Key_Left else 1
            self.setCurrentIndex((self.index + delta) % len(self.values))
            return True
        return False

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QColor("#343841"))
            p.setBrush(QColor("#131519"))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 7., 7.)
            size = (self.width()-6)/len(self.values)
            p.setPen(QColor("#434d5c"))
            p.setBrush(QColor("#2c3441"))
            p.drawRoundedRect(QRectF(3.5+size*self.position, 3.5, size-1, self.height()-7), 5., 5.)


class SettingsPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host = window
        self.controls = {}
        self.actions = {}
        self.locator = None
        self._sections = deque()
        outer = layout(self, gap=12)
        title = layout(horizontal=True)
        outer.addLayout(title)
        self.back = button(title, "", window.back_from_settings, "link")
        self.back.setIcon(icon("back"))
        self.back.setFixedSize(32, 32)
        self.back.setAccessibleName("返回上一页")
        self.back.setToolTip("返回上一页    Esc")
        label(title, "设置", "title")
        self.feedback = label(title, "", "muted", stretch=1)
        self.feedback.setAlignment(Qt.AlignVCenter | Qt.AlignRight)
        self.defaults = button(title, "恢复界面默认值", self.restore, "link")
        self.defaults.setToolTip("仅重置五项界面偏好，保留设备、调度和账号设置")
        strip = QWidget()
        outer.addWidget(strip)
        row = layout(strip, horizontal=True, gap=6)
        self.tabs = QButtonGroup(self)
        self.marker = motion.Marker(strip)
        self.stack = WorkspaceStack()
        outer.addWidget(self.stack, 1)
        for i, (title, populate) in enumerate((("界面与动效", self._interface),
                                              ("打印与设备", self._printers),
                                              ("应用与数据", self._application))):
            tab = button(row, title, lambda i=i: self.select(i))
            tab.setStyleSheet("""
                QPushButton {padding:7px 11px 10px; border:0; color:#a0aabb; background:transparent}
                QPushButton:hover, QPushButton:focus {background:#20232b; color:#d9e2f1}
                QPushButton:checked {color:#e3ebfa; font-weight:600}
            """)
            tab.setCheckable(True)
            self.tabs.addButton(tab, i)
            self.marker.track(tab)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.NoFrame)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            sheet = QWidget()
            sheet.setObjectName("base")
            content = layout(sheet, gap=14)
            content.setContentsMargins(0, 0, 3, 8)
            self._sections.append((populate, content))
            area.setWidget(sheet)
            self.stack.addWidget(area)
        row.addStretch()
        self.lookup = button(row, " 查找设置    Ctrl+F", self.search, "link")
        self.lookup.setIcon(icon("search", "#9daec7"))
        self.tabs.button(0).setChecked(True)
        self.select(0)

    def prepare_section(self):
        if self._sections:
            populate, content = self._sections.popleft()
            populate(content)
            content.addStretch()
        return bool(self._sections)

    def search(self):
        from .quick_switch import Jump
        if not self.host.busy and not QApplication.activeModalWidget():
            Jump(self.host, settings_only=True).open()

    def reveal(self, tab, key):
        self.select(tab)
        control = self.controls.get(key) or self.actions[key]
        area = self.stack.widget(tab)
        area.ensureWidgetVisible(control, 24, 44)
        if control.isEnabled():
            control.setFocus(Qt.TabFocusReason)
        else:
            # The frame limit and wheel options need motion switched on first.
            if tab == 0:
                self.controls["mode"].setFocus(Qt.TabFocusReason)
            else:
                self.tabs.button(tab).setFocus(Qt.TabFocusReason)
        self.feedback.setText(control.accessibleName())
        self.highlight(control)

    def highlight(self, control):
        if self.locator:
            self.locator.hide()
            self.locator.deleteLater()
        pane = control.parentWidget()
        mark = QWidget(pane)
        self.locator = mark
        mark.setAttribute(Qt.WA_TransparentForMouseEvents)
        mark.setStyleSheet("background:#b1c8ed; border-radius:2px")
        mark.setGeometry(5, control.geometry().center().y()-13, 4, 26)
        mark.show()
        mark.raise_()
        QTimer.singleShot(1600, mark.hide)

    def select(self, index):
        if self.locator:
            self.locator.hide()
        self.tabs.button(index).setChecked(True)
        self.stack.setCurrentIndex(index)
        self.defaults.setVisible(index == 0)
        self.feedback.setVisible(index == 0)

    @staticmethod
    def _group(content):
        group = card(content, margin=0)
        group.setContentsMargins(18, 2, 18, 2)
        group.setSpacing(0)
        return group

    @staticmethod
    def _row(group, icon, title, detail):
        if group.count():
            rule = QFrame()
            rule.setFixedHeight(1)
            rule.setStyleSheet("background:#2a2c33;")
            group.addWidget(rule)
        line = layout(horizontal=True, gap=14)
        line.setContentsMargins(0, 12, 0, 12)
        group.addLayout(line)
        label(line, "").setPixmap(glyph(icon, "#aebed7", 20))
        desc = layout(gap=3)
        line.addLayout(desc, 1)
        label(desc, title).setStyleSheet("font-size:14px; font-weight:600; color:#e5e7ec")
        label(desc, detail, "muted", wrap=True)
        return line

    def _option(self, group, key, icon, name, detail, options=None):
        line = self._row(group, icon, name, detail)
        if options and len(options) == 3:
            control = ChoiceBar(options)
            control.currentIndexChanged.connect(lambda: self.change(key, control.currentData()))
        elif options:
            control = QComboBox()
            control.setFixedSize(162, 34)
            for text, value in options:
                control.addItem(text, value)
            control.currentIndexChanged.connect(lambda: self.change(key, control.currentData()))
        else:
            control = Switch(name)
            control.toggled.connect(lambda on: self.change(key, on))
        control.setAccessibleName(name)
        control.setToolTip(detail)
        self.controls[key] = control
        line.addWidget(control)

    def _interface(self, content):
        panel = card(content, margin=16)
        panel.setSpacing(6)
        summary = layout(horizontal=True, gap=12)
        panel.addLayout(summary)
        for attr, title in (("display", "当前屏幕"), ("target", "动效上限"), ("result", "预览实测")):
            col = layout(gap=2)
            summary.addLayout(col, 1)
            label(col, title, "muted")
            value = label(col, "—")
            value.setStyleSheet('font:600 22px "Cascadia Mono","Consolas"; color:#dce6f8')
            setattr(self, attr, value)
        self.test = button(summary, "测试动效", self.run_preview, "primary")
        self.preview = Preview()
        panel.addWidget(self.preview)
        self.preview.completed.connect(self.show_result)
        self.note = label(panel, "", "muted", wrap=True)
        prefs = self._group(content)
        self._option(prefs, "mode", "layers", "界面动效", "控制翻页、展开和选中反馈",
                     [("跟随系统", "system"), ("开启", "full"), ("关闭", "off")])
        self._option(prefs, "cap", "clock", "帧率上限", "自动跟随窗口所在屏幕，降低上限可减少占用",
                     [("跟随屏幕", 0)] + [(f"{rate} FPS", rate) for rate in (60, 90, 120, 144, 165, 240)])
        self._option(prefs, "smooth", "tune", "平滑滚动", "缓和鼠标滚轮的跳动，保留触控板原生滚动")
        self._option(prefs, "meter", "chart", "显示帧率", "在窗口底部显示动效重绘频率，静止时暂停")
        self._option(prefs, "rail", "panel", "侧边导航", "窄窗口会自动收起导航，为内容留出空间",
                     [("自动适应", "auto"), ("展开", "wide"), ("收起", "compact")])

    def _action(self, group, key, icon, name, detail, fn, caption="打开"):
        row = self._row(group, icon, name, detail)
        action = button(row, caption, fn)
        action.setAccessibleName(name)
        action.setFixedWidth(106)
        self.actions[key] = action

    def _printers(self, content):
        ext = self.host.extensions
        board = self._group(content)
        self.board_group = board.parentWidget()
        self._action(board, "board", "layers", "打印看板", "查看各项目计划、待打数量和交接记录",
                     lambda: ext.launch("a1_print_board"), "打开看板")
        farm = self._group(content)
        self.legacy_farm_group = farm.parentWidget()
        self._action(farm, "settings", "tune", "调度设置", "打印农场的派单规则与清盘提醒",
                     lambda: ext.launch("a1_print_queue", "settings"), "前往调度")
        self._action(farm, "network", "panel", "设备与网络", "查看农场设备、分组与连接状态",
                     lambda: ext.launch("a1_print_queue", "network"), "前往设备")
        self.missing = button(content, "从插件管理启用打印看板", ext.manage, "link")
        data = self._group(content)
        self._action(data, "fleet", "grid", "多机管理", "管理本机采集的设备、名称和记录", self.fleet, "管理")
        self._action(data, "account", "box", "拓竹账号", "登录与账号设备管理", self.account)
        self._action(data, "vision", "search", "本机视觉", "为当前设备配置本机录像分析模型", self.host.vision_settings, "配置")
        self._action(data, "calibration", "check", "校准助手", "查看校准历史，设置复查提醒", self.host.show_calibration)

    def _application(self, content):
        win = self.host
        app = self._group(content)
        self._action(app, "version", "layers", "独立升级", f"当前版本  {win.build_tag.text()}  ·  选择本地升级包",
                     win.upgrade_dialog, "选择版本")
        self._action(app, "plugins", "grid", "插件管理", "安装、升级或停用本机插件", win.extensions.manage, "管理")
        self._action(app, "ai", "panel", "AI 接口", "管理本地接口及访问权限", win.show_ai, "配置")
        storage = self._group(content)
        self._action(storage, "root", "box", "数据目录", "打开当前设备的采集与分析目录", win.open_root, "打开目录")
        self.actions["root"].setToolTip(str(win.root))
        self._action(storage, "storage", "clock", "录像与空间", "管理本机保存的录像，删除前会再次确认",
                     win.clean_recordings, "管理录像")

    def fleet(self):
        from .fleet_ui import manage
        manage(self.host)
        self.host.refresh()

    def account(self):
        from .bambu_ui import Account
        Account(self.host).exec()

    def restore(self):
        self.host.apply_preferences(preferences.Preferences())

    def change(self, key, value):
        if getattr(self.host.prefs, key) != value:
            self.host.apply_preferences(replace(self.host.prefs, **{key: value}))

    def sync(self, feedback="", *, previous=None, error=False):
        prefs = self.host.prefs
        self.actions["root"].setToolTip(str(self.host.root))
        for key, control in self.controls.items():
            value = getattr(prefs, key)
            with QSignalBlocker(control):
                if isinstance(control, Switch):
                    if control.isChecked() != value:
                        motion.cancel(control, "travel")
                        control.setChecked(value)
                        control.travel = float(value)
                        control.update()
                else:
                    control.setCurrentIndex(control.findData(value))
        if self.locator:
            self.locator.hide()
        self.feedback.setText(feedback)
        self.feedback.setStyleSheet("color:#f0b0a7" if error else "")
        self.defaults.setEnabled(prefs != preferences.Preferences())
        enabled = self.host.extensions.available("a1_print_queue")
        board_enabled = self.host.extensions.available("a1_print_board")
        self.board_group.setVisible(board_enabled)
        self.legacy_farm_group.setVisible(enabled and not board_enabled)
        self.missing.setVisible(not enabled and not board_enabled)
        for name in ("settings", "network"):
            self.actions[name].setEnabled(enabled)
        self.actions["ai"].setEnabled(hasattr(self.host, "ai"))
        for name in ("vision", "calibration"):
            self.actions[name].setEnabled(bool(self.host.info))
        if previous is None or (previous.mode, previous.cap) != (prefs.mode, prefs.cap):
            self.update_rate()

    def update_rate(self):
        self.preview.cancel()
        active = not QApplication.instance().property("a1ReduceMotion")
        self.display.setText(f"{motion.screen_rate(self.host):.0f} Hz")
        self.target.setText(f"{motion.target_rate(self.host):.0f} FPS" if active else "— FPS")
        self.result.setText("— FPS")
        self.controls["cap"].setEnabled(active)
        self.controls["smooth"].setEnabled(active)
        self.test.setEnabled(active)
        self.test.setText("测试动效")
        self.note.setText("测试 2.2 秒，测量上方轨道的实际重绘频率。" if active
                          else "动效已关闭，翻页与滚动将直接到位。")

    def run_preview(self):
        if self.preview.running:
            self.update_rate()
        elif motion.enabled(self.preview):
            self.result.setText("— FPS")
            self.note.setText("测试中，请保持窗口位于当前屏幕。")
            self.test.setText("停止测试")
            self.preview.start()

    def show_result(self):
        samples = self.preview.samples
        if len(samples) < 3:
            self.update_rate()
            return
        spans = sorted((b-a)*1000 for a, b in zip(samples, samples[1:]))
        p95 = spans[ceil(.95*len(spans))-1]
        self.result.setText(fps(samples))
        self.note.setText(f"共绘制 {len(samples)} 帧  ·  95% 的帧间隔 ≤ {p95:.1f} ms  ·  仅计本次预览")
        self.preview.setToolTip("每根柱表示这一小段里最长的帧间隔。虚线为目标间隔，橙色超过目标的两倍。")
        self.preview.update()
        self.test.setText("重新测试")
