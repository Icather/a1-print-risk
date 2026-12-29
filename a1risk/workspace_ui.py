"""Native navigation for core pages and enabled, user-installed workspaces."""

from __future__ import annotations

from PySide6.QtCore import Qt, QSize, QRectF, QRect, QPointF
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

ACCENT = "#087968"
INK = "#152f38"
COLORS = {
    "send": "#087968",
    "layers": "#5064c7",
    "chart": "#03758a",
    "clock": "#ac6717",
    "check": "#087968",
    "grid": "#6753bd",
    "box": "#3377a6",
    "tune": "#536476",
}


def font(px, weight=500):
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(px)
    f.setWeight(QFont.Weight(weight))
    return f


def draw_symbol(p, name, color, size=20):
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 24, size / 24)
    p.setPen(QPen(QColor(color), 1.85, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)

    def line(*xy):
        pts = iter(xy)
        path = QPainterPath()
        path.moveTo(next(pts), next(pts))
        for x, y in zip(pts, pts):
            path.lineTo(x, y)
        p.drawPath(path)

    def rect(x, y, w, h, r=2):
        p.drawRoundedRect(QRectF(x, y, w, h), r, r)

    if name == "layers":
        line(12, 2, 22, 7, 12, 12, 2, 7, 12, 2)
        line(2, 12, 12, 17, 22, 12)
        line(2, 17, 12, 22, 22, 17)
    elif name == "send":
        line(2.6, 10.4, 21, 3, 14, 21.2, 10.6, 13.6, 2.6, 10.4)
        line(10.6, 13.6, 20.2, 3.8)
    elif name in ("chart", "graph"):
        line(3, 3, 3, 20, 21, 20)
        line(6.5, 14, 11, 9, 14.5, 12, 20.5, 5)
        line(16, 5, 20.5, 5, 20.5, 9)
    elif name == "check":
        rect(3.5, 3.5, 17, 17, 4)
        line(7.5, 12.2, 10.8, 15.2, 16.8, 8.8)
    elif name == "grid":
        for x in (3, 14):
            for y in (3, 14):
                rect(x, y, 7, 7, 1.65)
    elif name == "clock":
        p.drawEllipse(QRectF(2.8, 2.8, 18.4, 18.4))
        line(12, 6.8, 12, 12, 15.8, 14.4)
    elif name == "book":
        rect(5, 2.8, 14.5, 18.4, 2)
        line(5, 17, 19, 17)
        line(9, 7, 15.5, 7)
    elif name == "box":
        line(3, 7, 12, 2, 21, 7, 21, 17, 12, 22, 3, 17, 3, 7, 12, 12, 21, 7)
        line(12, 12, 12, 22)
        line(7.5, 4.5, 16.5, 9.5)
    elif name == "tune":
        for y, x in [(5, 8), (12, 16), (19, 9)]:
            line(3, y, x - 2.2, y)
            line(x + 2.2, y, 21, y)
            p.drawEllipse(QPointF(x, y), 2.1, 2.1)
    elif name == "panel":
        rect(2.8, 4, 18.4, 16, 2.5)
        line(9.2, 4, 9.2, 20)
    elif name == "search":
        p.drawEllipse(QRectF(3.4, 3.4, 13.7, 13.7))
        line(15.6, 15.6, 21, 21)
    elif name == "plus":
        line(12, 4.5, 12, 19.5)
        line(4.5, 12, 19.5, 12)
    elif name == "arrow":
        line(4, 12, 19, 12, 13, 6)
        line(19, 12, 13, 18)
    elif name == "more":
        p.setBrush(QColor(color))
        p.setPen(Qt.NoPen)
        for x in (5, 12, 19):
            p.drawEllipse(QPointF(x, 12), 1.6, 1.6)
    elif name == "alert":
        p.drawEllipse(QRectF(2.6, 2.6, 18.8, 18.8))
        line(12, 6.2, 12, 13)
        line(12, 17, 12, 17.2)
    else:
        path = QPainterPath(QPointF(4, 5))
        path.lineTo(9, 5)
        path.cubicTo(8, 0.5, 15.5, 0.5, 14.8, 5)
        path.lineTo(19.2, 5)
        path.lineTo(19.2, 9.4)
        path.cubicTo(23.6, 8.5, 23.6, 15.5, 19.2, 14.8)
        path.lineTo(19.2, 20)
        path.lineTo(14, 20)
        path.cubicTo(15, 15.6, 8, 15.6, 8.9, 20)
        path.lineTo(4, 20)
        path.closeSubpath()
        p.drawPath(path)
    p.restore()


def glyph(name, color=ACCENT, size=20, tile=False):
    canvas = QPixmap(size * 3, size * 3)
    canvas.fill(Qt.transparent)
    with QPainter(canvas) as p:
        p.setRenderHint(QPainter.Antialiasing)
        p.scale(3, 3)
        if tile:
            base = QColor(color)
            base.setAlpha(26)
            p.setPen(Qt.NoPen)
            p.setBrush(base)
            p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.27, size * 0.27)
            p.translate(size * 0.235, size * 0.235)
        draw_symbol(p, name, color, size * (0.53 if tile else 1))
    canvas.setDevicePixelRatio(3)
    return canvas


def icon(name, color=ACCENT):
    return QIcon(glyph(name, color, 22))


class Entry(QPushButton):
    def __init__(self, name, symbol, parent=None, *, page=True, caption=None):
        super().__init__(name, parent)
        self.caption = caption
        self.symbol = symbol
        self.badge = ""
        self.flat_label = False
        self.setCheckable(page)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(43)

    def sizeHint(self):
        return QSize(122 if not self.flat_label else 60, 43 if not self.flat_label else 58)

    def narrow(self, compact):
        self.flat_label = compact
        self.setFixedHeight(58 if compact else 43)
        self.updateGeometry()
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            active = self.isChecked()
            tint = "#dbf2ea" if active else ("#e9f1f4" if self.isDown() or self.underMouse() else "")
            if tint or self.hasFocus():
                p.setBrush(QColor(tint) if tint else Qt.NoBrush)
                p.setPen(QPen(QColor("#63aba0"), 1) if self.hasFocus() else Qt.NoPen)
                p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 9, 9)
            color = ACCENT if active else "#49616e"
            compact = self.flat_label
            p.save()
            p.translate(
                (self.width() - 20) / 2 if compact else 13, 8 if compact else (self.height() - 20) / 2
            )
            draw_symbol(p, self.symbol, ACCENT if active else COLORS.get(self.symbol, color))
            p.restore()
            p.setFont(font(12 if compact else 14, 600 if active else 500))
            p.setPen(QColor(ACCENT if active else "#304a57"))
            show_badge = bool(self.badge) and (compact or self.badge != "!")
            if not compact and self.badge == "!":
                p.setFont(font(12, 600))
                p.setPen(QColor("#a25418"))
            area = (
                QRect(1, 30, self.width() - 2, 21)
                if compact
                else self.rect().adjusted(43, 0, -(34 if show_badge else 8), 0)
            )
            text = self.caption if compact and self.caption else self.text()
            p.drawText(
                area,
                Qt.AlignCenter if compact else Qt.AlignLeft | Qt.AlignVCenter,
                p.fontMetrics().elidedText(text, Qt.ElideRight, max(1, area.width())),
            )
            if show_badge:
                box = (
                    QRect(self.width() - 23, 3, 21, 16)
                    if compact
                    else QRect(self.width() - 33, (self.height() - 20) // 2, 26, 20)
                )
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(ACCENT if active else "#e5edf2"))
                p.drawRoundedRect(box, 8, 8)
                p.setFont(font(10 if compact else 11, 600))
                p.setPen(QColor("#ffffff" if active else "#4a687b"))
                p.drawText(box, Qt.AlignCenter, self.badge)


class SideRail(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("mainRail")
        self.setStyleSheet("""
          QFrame#mainRail {background:#fff;border-right:1px solid #dce7ea;}
          QFrame#mainRail QLabel {font-size:12px;font-weight:600;color:#718595;background:transparent;}
          QPushButton#collapse {border:0;padding:4px;background:transparent;border-radius:6px;}
          QPushButton#collapse:hover {background:#eef4f7;}
          QScrollArea {background:transparent;border:none;}
        """)
        self.manual, self.compact, self.last_width = None, None, 1100
        box = QVBoxLayout(self)
        box.setContentsMargins(9, 12, 10, 12)
        box.setSpacing(6)
        heading = QHBoxLayout()
        box.addLayout(heading)
        heading.setContentsMargins(10, 0, 6, 0)
        self.label = QLabel("工作台")
        heading.addWidget(self.label)
        heading.addStretch()
        self.collapse = QPushButton()
        self.collapse.setObjectName("collapse")
        self.collapse.setCursor(Qt.PointingHandCursor)
        self.collapse.setIcon(icon("panel", "#567081"))
        self.collapse.setFixedSize(28, 28)
        self.collapse.clicked.connect(self.toggle)
        heading.addWidget(self.collapse)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        body.setStyleSheet("background:transparent;")
        self.scroll.setWidget(body)
        self.body = QVBoxLayout(body)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(3)
        box.addWidget(self.scroll, 1)
        self.core = []
        self.items = {}
        self.rule = QFrame()
        self.rule.setFixedHeight(1)
        self.rule.setStyleSheet("background:#e7eef1;")
        self.section = QLabel("已启用插件")
        self.section.setContentsMargins(13, 5, 0, 6)
        self.plugins = QVBoxLayout()
        self.plugins.setSpacing(3)
        self.manage = Entry("插件", "puzzle")
        self.manage.setToolTip("插件管理")
        self.manage.setAccessibleName("插件管理")
        box.addWidget(self.manage)
        self.adapt(1100)

    def add(self, name, symbol, handler, *, page=True):
        button = Entry(name, symbol, page=page)
        self.core.append(button)
        self.body.addWidget(button)
        button.clicked.connect(lambda: handler())
        return button

    def finish(self):
        self.body.addSpacing(10)
        self.body.addWidget(self.rule)
        self.body.addSpacing(5)
        self.body.addWidget(self.section)
        self.body.addLayout(self.plugins)
        self.body.addStretch()
        self.adapt(self.last_width, force=True)

    def toggle(self):
        self.manual = not self.compact
        self.adapt(self.last_width, force=True)

    def adapt(self, width, *, force=False):
        self.last_width = width
        compact = width < 1020 if self.manual is None else self.manual
        if width < 960:
            compact = True
        self.collapse.setVisible(width >= 960)
        if not force and compact == self.compact:
            return
        self.compact = compact
        self.setFixedWidth(86 if compact else 164)
        self.label.setVisible(not compact)
        self.section.setVisible(not compact and bool(self.items))
        self.rule.setVisible(bool(self.items))
        self.collapse.setToolTip("展开导航" if compact else "收起导航")
        self.collapse.setAccessibleName(self.collapse.toolTip())
        for b in [*self.core, *self.items.values(), self.manage]:
            b.narrow(compact)

    def rebuild(self, entries, handler):
        for btn in self.items.values():
            self.plugins.removeWidget(btn)
            btn.hide()
            btn.deleteLater()
        self.items.clear()
        for key, meta in entries:
            entry = Entry(meta["name"], meta.get("ui", {}).get("icon", "puzzle"))
            entry.setObjectName("extension_" + key)
            entry.setToolTip(meta["name"] + "\n" + meta["description"])
            entry.clicked.connect(lambda checked=False, k=key: handler(k))
            self.items[key] = entry
            self.plugins.addWidget(entry)
        self.adapt(self.last_width, force=True)

    def choose(self, key):
        self.manage.setChecked(key == "@manage")
        for k, w in self.items.items():
            w.setChecked(k == key)
            if k == key:
                self.scroll.ensureWidgetVisible(w)


class Switch(QCheckBox):
    def __init__(self, label, parent=None):
        super().__init__(parent)
        self.setFixedSize(42, 25)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(label)
        self.setToolTip(label)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#abbac4" if not self.isChecked() else ACCENT))
            p.drawRoundedRect(QRectF(1, 1, 40, 23), 11.5, 11.5)
            p.setBrush(QColor("#ffffff"))
            p.drawEllipse(QRectF(21 if self.isChecked() else 4, 4, 17, 17))


class WorkspaceStack(QStackedWidget):
    """Hidden pages never enlarge the rest of the application's minimum size."""

    def sizeHint(self):
        return QSize(900, 590)

    def minimumSizeHint(self):
        return QSize(300, 250)
