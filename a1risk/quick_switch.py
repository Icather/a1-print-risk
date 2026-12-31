"""Keyboard navigation limited to opening pages. No dispatch or device commands."""
from functools import partial
from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QStyledItemDelegate, QStyle, QVBoxLayout, QWidget,
)

from . import motion
from .workspace_ui import font, glyph, icon


def destinations(window):
    ext = window.extensions
    yield "结果标注", "工作台", "check", "标注 记录 review jgbz", partial(window.switch, False)
    if hasattr(window, "show_printer_choices"):
        yield "打印机切换", "结果标注", "grid", "切换打印机 换机 dyjqh printer", window.show_printer_choices
    yield "炸单预测", "工作台", "chart", "预测 风险 risk zdyc", partial(window.switch, True)
    if hasattr(window, "open_settings"):
        yield "设置", "工作台", "settings", "偏好 全局设置 首选项 settings sz", window.open_settings
    for key, entry in window.rail.items.items():
        if not ext.available(key):
            continue
        if key == "a1_print_board":
            for name, action, icon_name, keywords in (
                ("打印看板", "open", "layers", "打印项目 计划 待打 农场 进度 board dykb"),
                ("添加打印计划", "new", "box", "任务 计划 添加 new plan"),
                ("打印交接记录", "history", "clock", "进度 实打 交接 AI history"),
            ):
                yield name, "打印看板", icon_name, keywords, partial(ext.launch, key, action)
        elif key == "a1_print_queue":
            for name, action, image, aliases in (
                ("任务队列", "jobs", "layers", "队列管理 queue rwdl dlgl"),
                ("设备看板", "devices", "grid", "打印机 devices sbkb"),
                ("切片库", "library", "box", "文件 library qpk"),
                ("统计流水", "report", "chart", "报表 统计 report tjls"),
                ("设备与网络", "network", "panel", "网络 network sbywl"),
                ("调度设置", "settings", "tune", "设置 settings ddsz"),
            ):
                yield name, "队列管理", image, aliases, partial(ext.launch, key, action)
        else:
            extra = "下单 order dyxd" if key == "a1_print_orders" else ""
            yield entry.text(), "插件", entry.symbol, extra, partial(ext.launch, key)
    yield "插件管理", "工作台", "puzzle", "插件 plugins cjgl", ext.manage


def settings_items(window):
    """Resolve to a control, never an operation. Search must not change a setting."""
    if not hasattr(window, "open_setting"):
        return
    for tab, title, items in (
        (0, "界面与动效", (
            ("mode", "界面动效", "layers", "动画 动态效果 关闭动画 丝滑 motion animation"),
            ("cap", "帧率上限", "clock", "刷新率 屏幕 上限 限帧 高刷 帧数 fps hz 60 90 120 144 165 240"),
            ("smooth", "平滑滚动", "tune", "滚轮 鼠标 滚动 触控板 scroll wheel"),
            ("meter", "显示帧率", "chart", "帧率显示 帧率计 帧数显示 meter"),
            ("rail", "侧边导航", "panel", "侧栏 侧边栏 收起 展开 导航栏 sidebar rail"),
        )),
        (1, "打印与设备", (
            ("fleet", "多机管理", "grid", "采集 设备管理 记录 设备名称 fleet"),
            ("account", "拓竹账号", "box", "登录 账户 bambu account"),
            ("vision", "本机视觉", "search", "录像分析 视觉模型 ollama vision"),
            ("calibration", "校准助手", "check", "校准历史 复查 提醒 calibration"),
        )),
        (2, "应用与数据", (
            ("version", "独立升级", "layers", "更新 版本 upgrade update version"),
            ("ai", "AI 接口", "panel", "本地接口 mcp 权限"),
            ("root", "数据目录", "box", "文件夹 采集目录 数据库 路径 folder"),
            ("storage", "录像与空间", "clock", "录像 空间 清理 磁盘 释放空间 storage"),
        )),
    ):
        for key, name, symbol, tags in items:
            yield name, title, symbol, "设置 " + tags, partial(window.open_setting, tab, key)


def matching(items, words):
    if not words:
        return items
    matches = []
    for item in items:
        name, group, _, keywords, _ = item
        label = name.lower()
        terms = " ".join((label, group, keywords)).lower()
        if all(word in terms for word in words):
            rank = sum(4 if label == word else 3 if label.startswith(word) else
                       2 if word in label else 1 for word in words)
            matches.append((rank, item))
    return [item for _, item in sorted(matches, key=lambda pair: -pair[0])]


class _Row(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(180, 45)

    def paint(self, painter, option, index):
        active = bool(option.state & QStyle.State_Selected)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(2, 2, -2, -2)
        painter.setPen(Qt.NoPen)
        if not active and option.state & QStyle.State_MouseOver:
            painter.setBrush(QColor("#23262c"))
            painter.drawRoundedRect(rect, 7, 7)
        tracking = self.parent().highlight
        if tracking is not None:
            cursor = QRect(rect)
            cursor.moveTop(tracking + 2)
            if cursor.intersects(option.rect):
                painter.save()
                painter.setClipRect(option.rect, Qt.IntersectClip)
                painter.setBrush(QColor("#2f3746"))
                painter.drawRoundedRect(cursor, 7, 7)
                painter.restore()
        index.data(Qt.DecorationRole).paint(painter, rect.x()+13, rect.center().y()-9, 18, 18)
        painter.setPen(QColor("#f2f4fa" if active else "#cbd0da"))
        painter.setFont(font(14, 600 if active else 500))
        title = painter.fontMetrics().elidedText(index.data(), Qt.ElideRight, max(80, rect.width()-190))
        painter.drawText(rect.adjusted(44, 0, -144, 0), Qt.AlignVCenter, title)
        painter.setPen(QColor("#acb7cc" if active else "#9198a7"))
        painter.setFont(font(12))
        painter.drawText(rect.adjusted(0, 0, -15, 0), Qt.AlignRight | Qt.AlignVCenter,
                         "Enter" if active else index.data(Qt.UserRole))
        painter.restore()


class _Results(QListWidget):
    """Navigation follows the keyboard immediately; only the highlight moves."""
    def __init__(self):
        super().__init__()
        self.highlight = None
        self.currentRowChanged.connect(self._aim)
        self.verticalScrollBar().valueChanged.connect(lambda _: self._aim(self.currentRow(), False))

    def _aim(self, row, slide=True):
        if row < 0:
            motion.cancel(self, "row")
            self.highlight = None
            return
        y = 45*row - self.verticalScrollBar().value()
        if slide and self.highlight is not None and abs(y-self.highlight) < 135:
            motion.glide(self, "row", self.highlight, y, self._position, 153)
        else:
            motion.cancel(self, "row")
            self._position(y)

    def _position(self, y):
        self.highlight = y
        self.viewport().update()


class _Dismiss(QWidget):
    """Collapse the palette toward its launcher after the dialog releases focus."""
    def __init__(self, dialog):
        host = dialog.parentWidget()
        super().__init__(host)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.setGeometry(host.rect())
        self.start_rect = QRectF(dialog.panel.geometry())
        self.origin = dialog.origin
        self.surface = dialog.panel.grab()
        self.dimming = dialog.stage
        self.travel = 0.
        self.show()
        self.raise_()
        motion.animate(self, "exit", 0., 1., self._step, 152, self.retire, QEasingCurve.OutQuad)

    def _step(self, t):
        self.travel = t
        self.update()

    def retire(self):
        motion.cancel(self, "exit")
        if getattr(self.parentWidget(), "_jump_exit", None) is self:
            self.parentWidget()._jump_exit = None
        self.surface = None
        self.hide()
        self.deleteLater()

    def paintEvent(self, event):
        if self.surface is None:
            return
        t = self.travel
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor(4, 6, 10, round((1-t)*self.dimming*144)))
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setOpacity((1-t)**1.35)
            r = QRectF(self.start_rect)
            r.setWidth(r.width()*(1-t*.13))
            r.setHeight(r.height()*(1-t*.13))
            r.moveLeft(self.start_rect.center().x()-r.width()/2)
            r.moveTop(self.start_rect.y()*(1-t*.6)+self.origin*t*.6)
            p.drawPixmap(r, self.surface, QRectF(self.surface.rect()))


class Jump(QDialog):
    """Window-modal while searching. Esc or a backdrop click dismisses."""
    def __init__(self, window, *, settings_only=False):
        super().__init__(window, Qt.Dialog | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setObjectName("jump")
        self.setWindowTitle("快速切换")
        self.setStyleSheet("""
            QDialog#jump { background:transparent; }
            QFrame#picker {background:#191b20; border:1px solid #414550; border-radius:12px;}
            QLineEdit#term {background:transparent; border:0; padding:8px 2px; font-size:16px;}
            QListWidget#places {outline:0; border:none; background:transparent; padding:0;}
            QLabel#hint {color:#969eac; font-size:12px; padding:4px 10px;}
        """)
        self.choices = list(destinations(window))
        self.options = list(settings_items(window))
        if settings_only:
            self.choices = self.options + [item for item in self.choices if item[0] in
                                            ("设备与网络", "调度设置", "插件管理")]
            self.options = []
        self.icons = {sym: icon(sym, "#aebed7") for sym in {r[2] for r in self.choices + self.options}}
        launcher = getattr(window, "jump_button", None)
        self.origin = launcher.mapTo(window, QPoint()).y() if launcher and launcher.isVisible() else 20
        self.origin = max(10, min(self.origin, window.height()*.09))
        self._done = False
        self.results = []
        self.setGeometry(QRect(window.mapToGlobal(QPoint()), window.size()))
        self.panel = QFrame(self)
        self.panel.setObjectName("picker")
        content = QVBoxLayout(self.panel)
        content.setContentsMargins(9, 7, 9, 9)
        content.setSpacing(5)
        head = QHBoxLayout()
        head.setContentsMargins(13, 2, 8, 2)
        head.setSpacing(12)
        pic = QLabel()
        pic.setPixmap(glyph("search", "#afbdd4", 20))
        head.addWidget(pic)
        self.term = QLineEdit()
        self.term.setObjectName("term")
        self.term.setAccessibleName("搜索工作页")
        self.term.setPlaceholderText("搜索设置，如帧率、滚轮、录像" if settings_only else "搜索工作页、设置或拼音首字母")
        if settings_only:
            self.setWindowTitle("查找设置")
            self.term.setAccessibleName("查找设置")
        self.term.setClearButtonEnabled(True)
        head.addWidget(self.term, 1)
        esc = QLabel("Esc")
        esc.setStyleSheet("color:#a1a9b7;border:1px solid #3c414d;border-radius:4px;padding:2px 6px;")
        head.addWidget(esc)
        content.addLayout(head)
        rule = QFrame()
        rule.setFixedHeight(1)
        rule.setStyleSheet("background:#303238;")
        content.addWidget(rule)
        self.listing = _Results()
        self.listing.setObjectName("places")
        self.listing.setAccessibleName("工作页")
        self.listing.setFocusPolicy(Qt.NoFocus)
        self.listing.setMouseTracking(True)
        self.listing.setCursor(Qt.PointingHandCursor)
        self.listing.setItemDelegate(_Row(self.listing))
        self.listing.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content.addWidget(self.listing)
        self.hint = QLabel()
        self.hint.setObjectName("hint")
        content.addWidget(self.hint)
        self.term.installEventFilter(self)
        self.term.textChanged.connect(self.filter)
        self.term.returnPressed.connect(self.go)
        self.listing.itemClicked.connect(self.go)
        self.stage = 1.
        self.filter("")
        self.term.setFocus()

    def filter(self, text):
        words = text.lower().split()
        self.results = matching(self.choices + self.options if words else self.choices, words)
        self.listing.clear()
        for name, group, symbol, _, _ in self.results:
            item = QListWidgetItem(self.icons[symbol], name)
            item.setData(Qt.UserRole, group)
            self.listing.addItem(item)
        if self.results:
            self.listing.setCurrentRow(0)
        self.hint.setText("↑ ↓  选择       Enter  打开       Esc  取消" if self.results else "没有匹配的结果")
        rows = min(len(self.results), min(8, max(3, (self.height()-205)//45)))
        self.panel.setFixedWidth(min(540, self.width()-42))
        target = rows*45
        if getattr(self, "_list_goal", None) != target:
            self._list_goal = target
            motion.glide(self, "height", self.listing.height(), target, self._fit, 192)
        else:
            self.scene(self.stage)

    def _fit(self, height):
        self.listing.setFixedHeight(max(0, height))
        self.panel.layout().activate()
        self.panel.resize(self.panel.width(), self.panel.sizeHint().height())
        self.scene(self.stage)

    def done(self, result):
        if self._done:
            return
        self._done = True
        host = self.parentWidget()
        if motion.enabled(self) and host.isVisible() and self.stage > .08:
            host._jump_exit = _Dismiss(self)
        super().done(result)

    def showEvent(self, event):
        super().showEvent(event)
        motion.animate(self, "open", 0., 1., self.scene, 230)

    def scene(self, value):
        self.stage = value
        top = min(self.height()*.16, self.height()-self.panel.height()-14)
        self.panel.move((self.width()-self.panel.width())//2,
                        round(self.origin + (max(10, top)-self.origin)*value))
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.fillRect(self.rect(), QColor(4, 6, 10, round(self.stage*144)))

    def mousePressEvent(self, event):
        if not self.panel.geometry().contains(event.position().toPoint()):
            self.reject()
        else:
            super().mousePressEvent(event)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Down, Qt.Key_Up) and self.results:
                delta = 1 if event.key() == Qt.Key_Down else -1
                self.listing.setCurrentRow((self.listing.currentRow()+delta) % len(self.results))
                return True
            if event.key() == Qt.Key_K and event.modifiers() == Qt.ControlModifier:
                self.reject()
                return True
        return super().eventFilter(watched, event)

    def go(self, *_):
        row = self.listing.currentRow()
        if self.isVisible() and 0 <= row < len(self.results):
            visit = self.results[row][-1]
            self.accept()
            visit()


def attach(window, bar):
    def open_jump():
        if not window.busy and not window.exiting and not QApplication.activeModalWidget():
            outgoing = getattr(window, "_jump_exit", None)
            if outgoing is not None:
                outgoing.retire()
            Jump(window).open()
    window.jump_key = QShortcut(QKeySequence("Ctrl+K"), window)
    window.jump_key.setAutoRepeat(False)
    window.jump_key.activated.connect(open_jump)
    trigger = motion.ActionButton(" 快速切换      Ctrl+K")
    trigger.setAccessibleName("快速切换工作页")
    trigger.setToolTip("快速切换工作页  Ctrl+K")
    trigger.setCursor(Qt.PointingHandCursor)
    trigger.setIcon(icon("search", "#9ca5b4"))
    trigger.setStyleSheet("""
        QPushButton {font-size:13px; background:#1b1d22; color:#b3bbc9;
                     border:1px solid #30333b; border-radius:6px; padding:5px 12px;}
        QPushButton:focus {border-color:#94a7c9;}
    """)
    trigger.clicked.connect(open_jump)
    bar.addWidget(trigger)
    window.jump_button = trigger
