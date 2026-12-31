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

from . import motion

ACCENT = "#b4c3dc"
INK = "#e6e8ed"
COLORS = {
    "send": ACCENT, "layers": "#a9bada", "chart": "#99b6ce", "clock": "#d8b58c",
    "check": ACCENT, "grid": "#b7a6cd", "box": "#9aafd1", "tune": "#b5bdca",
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

    if name == "settings":
        line(9.5, 4.7, 10.2, 2, 13.8, 2, 14.5, 4.7, 17, 6.2, 19.7, 5.5,
             21.5, 8.6, 19.5, 10.6, 19.5, 13.4, 21.5, 15.4, 19.7, 18.5,
             17, 17.8, 14.5, 19.3, 13.8, 22, 10.2, 22, 9.5, 19.3, 7, 17.8,
             4.3, 18.5, 2.5, 15.4, 4.5, 13.4, 4.5, 10.6, 2.5, 8.6,
             4.3, 5.5, 7, 6.2, 9.5, 4.7)
        p.drawEllipse(QRectF(8.7, 8.7, 6.6, 6.6))
    elif name == "layers":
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
    elif name == "back":
        line(20, 12, 5, 12, 11, 6)
        line(5, 12, 11, 18)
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
            p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.18, size * 0.18)
            p.translate(size * 0.235, size * 0.235)
        draw_symbol(p, name, color, size * (0.53 if tile else 1))
    canvas.setDevicePixelRatio(3)
    return canvas


def icon(name, color=ACCENT):
    return QIcon(glyph(name, color, 22))


class Entry(QPushButton):
    def __init__(self, name, symbol, parent=None, *, page=True, caption=None):
        super().__init__(name, parent)
        self.heat = self.pressure = self.chosen = 0.
        self.toggled.connect(lambda on: motion.phase(self, "chosen", on, 182))
        self.pressed.connect(self._down)
        self.released.connect(lambda: motion.phase(self, "pressure", 0, 155))
        self.caption = caption
        self.symbol = symbol
        self.badge = ""
        self.expansion = 1.
        self.setCheckable(page)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(43)

    def _down(self):
        self.pressure = .64
        motion.phase(self, "pressure", 1, 75)

    def enterEvent(self, event):
        super().enterEvent(event)
        motion.phase(self, "heat", 1, 105)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        motion.phase(self, "heat", 0, 153)

    def sizeHint(self):
        return QSize(round(60 + 62*self.expansion), round(58 - 15*self.expansion))

    def set_expansion(self, value):
        self.expansion = value
        self.setFixedHeight(self.sizeHint().height())
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            active = self.isChecked()
            if self.pressure:
                p.translate(0, self.pressure)
            if self.heat or self.chosen or self.hasFocus() or self.pressure:
                tint = motion.mix("#23252c", "#303748", self.chosen)
                tint.setAlpha(round(210*max(self.heat*.72, self.chosen, self.pressure)))
                p.setBrush(tint)
                focus = self.hasFocus() and not active
                p.setPen(QPen(QColor("#7485a4"), 1) if focus else Qt.NoPen)
                p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
            color = motion.mix("#9199a8", "#c1d1ec", max(self.chosen, .72*self.heat)).name()
            # Move the symbol continuously. Fade the two label positions
            # separately so intermediate widths never display chopped glyphs.
            t = self.expansion
            p.save()
            slim = min(67, self.width())
            x = (slim-20)/2
            if self.badge:
                x = min(x, self.width()-45)
            p.translate(13*t + x*(1-t), 8 + 3.5*t)
            draw_symbol(p, self.symbol, color)
            p.restore()
            compact = t < .5
            show_badge = bool(self.badge) and (compact or self.badge != "!")
            p.setFont(font(12 if compact else 14, 600 if active else 500))
            p.setPen(motion.mix("#b5bbc7", "#edf0f6", max(self.chosen, .6*self.heat)))
            if not compact and self.badge == "!":
                p.setFont(font(12, 600))
                p.setPen(QColor("#ffc775"))
            text = self.caption if compact and self.caption else self.text()
            if compact:
                area = QRect(1, self.height()-28, slim-2, 21)
                opacity = max(0., 1-t/.47)
            else:
                area = self.rect().adjusted(43, 0, -(34 if show_badge else 8), 0)
                opacity = max(0., (t-.72)/.28)
            metric = p.fontMetrics()
            if opacity and (compact or t == 1 or metric.horizontalAdvance(text) <= area.width()):
                p.save()
                p.setOpacity(min(1., opacity))
                p.drawText(
                    area, Qt.AlignCenter if compact else Qt.AlignLeft | Qt.AlignVCenter,
                    metric.elidedText(text, Qt.ElideRight, max(1, area.width())),
                )
                p.restore()
            if show_badge:
                box = QRect(self.width()-23-round(10*t), 3+round(8*t),
                            21+round(5*t), 16+round(4*t))
                p.setPen(Qt.NoPen)
                p.setBrush(motion.mix("#2a2d35", "#404c62", self.chosen))
                p.drawRoundedRect(box, 4, 4)
                badge_font = font(11 if compact else 12, 600)
                badge_font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI"])
                p.setFont(badge_font)
                p.setPen(motion.mix("#c2cedd", "#e2eaf7", self.chosen))
                p.drawText(box, Qt.AlignCenter, self.badge)


class _RailCaption(QLabel):
    """Reserve space during a transition, paint only when all the text fits."""
    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width() and self.height() >= self.sizeHint().height():
            super().paintEvent(event)


class WorkspaceBody(QWidget):
    """Keep expensive tables and dashboards at rest while the rail changes width."""
    def __init__(self, rail):
        super().__init__()
        self.rail = rail
        rail.body_surface = self
        self.client = QWidget(self)
        self.image = None
        self.cover = _RailCover(self)
        self.cover.hide()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def begin(self):
        if (self.image is not None or not motion.enabled(self) or self.width() <= 0 or
                self.width()*self.height()*self.devicePixelRatioF()**2 > 9600000):
            return
        frame = motion.snapshot(self.client)
        if frame.isNull():
            return
        self.image = frame
        self.cover.setGeometry(self.rect())
        self.cover.show()
        self.cover.raise_()

    def finish(self):
        if self.image is not None:
            self.image = None
            self.client.setGeometry(self.rect())
            self.cover.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.image is not None:
            self.cover.setGeometry(self.rect())
        else:
            self.client.setGeometry(self.rect())

    def hideEvent(self, event):
        self.finish()
        super().hideEvent(event)


class _RailCover(QWidget):
    def __init__(self, pane):
        super().__init__(pane)
        self.pane = pane
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.NoFocus)

    def paintEvent(self, event):
        frame = self.pane.image
        if frame is not None:
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.SmoothPixmapTransform)
                painter.drawPixmap(self.rect(), frame)

    def mousePressEvent(self, event):
        rail = self.pane.rail
        motion.cancel(rail, "width")
        rail._stretch(0. if rail.compact else 1.)
        self.pane.finish()
        event.accept()


class SideRail(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("mainRail")
        self.setStyleSheet("""
          QFrame#mainRail {background:#16171a;border-right:1px solid #2c2e34;}
          QFrame#mainRail QLabel {font-size:12px;font-weight:600;color:#96a1b1;background:transparent;}
          QPushButton#collapse {border:0;padding:4px;background:transparent;border-radius:6px;}
          QPushButton#collapse:hover {background:#292e35;}
          QScrollArea {background:transparent;border:none;}
        """)
        self.manual, self.compact, self.last_width = None, None, 1100
        self.body_surface = None
        box = QVBoxLayout(self)
        box.setContentsMargins(9, 12, 10, 12)
        box.setSpacing(6)
        heading = QHBoxLayout()
        box.addLayout(heading)
        heading.setContentsMargins(10, 0, 6, 0)
        self.label = _RailCaption("工作台")
        heading.addWidget(self.label)
        heading.addStretch()
        self.collapse = motion.ActionButton()
        self.collapse.setObjectName("collapse")
        self.collapse.setCursor(Qt.PointingHandCursor)
        self.collapse.setIcon(icon("panel", "#a8b4c4"))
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
        self.rule.setStyleSheet("background:#2d333c;")
        self.section = _RailCaption("已启用插件")
        self.section.setStyleSheet("padding:5px 0 6px 13px;")
        # A partially hidden heading must not keep the scroll body wider
        # than its viewport, or it will clip the live queue count.
        self.section.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.plugins = QVBoxLayout()
        self.plugins.setSpacing(3)
        self.manage = Entry("插件", "puzzle")
        self.marker = motion.Marker(self, vertical=True)
        self.marker.track(self.manage)
        self.scroll.verticalScrollBar().valueChanged.connect(lambda: self.marker.sync(False))
        self.manage.setToolTip("插件管理")
        self.manage.setAccessibleName("插件管理")
        box.addWidget(self.manage)
        self.settings = Entry("设置", "settings")
        self.settings.setToolTip("设置    Ctrl+,")
        self.marker.track(self.settings)
        box.addWidget(self.settings)
        self.adapt(1100)

    def add(self, name, symbol, handler, *, page=True):
        button = Entry(name, symbol, page=page)
        self.core.append(button)
        self.marker.track(button)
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
        self.set_mode(not self.compact)

    def set_mode(self, manual):
        self.manual = manual
        self._toggling = True
        try:
            self.adapt(self.last_width)
        finally:
            self._toggling = False

    def adapt(self, width, *, force=False):
        self.last_width = width
        compact = width < 1020 if self.manual is None else self.manual
        if width < 960:
            compact = True
        self.collapse.setVisible(width >= 960)
        if not force and compact == self.compact:
            return
        self.compact = compact
        self.rule.setVisible(bool(self.items))
        self.collapse.setToolTip("展开导航" if compact else "收起导航")
        self.collapse.setAccessibleName(self.collapse.toolTip())
        target = 0. if compact else 1.
        if self.isVisible() and getattr(self, "_toggling", False):
            if self.body_surface:
                self.body_surface.begin()
            motion.animate(self, "width", self.expansion, target, self._stretch, 225, self._settle)
        else:
            motion.cancel(self, "width")
            self._stretch(target)
            self._settle()

    def _settle(self):
        if self.body_surface:
            self.body_surface.finish()

    def _stretch(self, value):
        self.expansion = value
        self.setFixedWidth(round(86 + 78*value))
        self.label.setVisible(value > .68)
        self.section.setVisible(value > 0 and bool(self.items))
        if value == 1.:
            self.section.setMinimumHeight(0)
            self.section.setMaximumHeight(16777215)
        else:
            self.section.setFixedHeight(round(value*self.section.sizeHint().height()))
        for b in [*self.core, *self.items.values(), self.manage, self.settings]:
            b.set_expansion(value)

    def rebuild(self, entries, handler):
        if self.marker.target in self.items.values():
            self.marker.follow(None)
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
            self.marker.track(entry)
            self.plugins.addWidget(entry)
        self.adapt(self.last_width, force=True)

    def choose(self, key):
        if key is not None:
            self.settings.setChecked(False)
        self.manage.setChecked(key == "@manage")
        for k, w in self.items.items():
            w.setChecked(k == key)
            if k == key:
                self.scroll.ensureWidgetVisible(w)


class Switch(QCheckBox):
    def __init__(self, label, parent=None):
        super().__init__(parent)
        self.travel = 0.
        self.toggled.connect(lambda on: motion.phase(self, "travel", on, 180))
        self.setFixedSize(42, 25)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(label)
        self.setToolTip(label)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#e8ebf3"), 1) if self.hasFocus() else Qt.NoPen)
            p.setBrush(motion.mix("#414550", "#b6c5dd", self.travel))
            p.drawRoundedRect(QRectF(1, 1, 40, 23), 11.5, 11.5)
            p.setBrush(motion.mix("#e6e8ed", "#171b24", self.travel))
            p.drawEllipse(QRectF(4 + 17*self.travel, 4, 17, 17))


class WorkspaceStack(QStackedWidget):
    """Hidden pages never enlarge the rest of the application's minimum size."""

    def __init__(self, *args):
        super().__init__(*args)
        self._slide = motion.PageTransition(self)

    def setCurrentIndex(self, index):
        if 0 <= index < self.count():
            self._slide.prepare(index)
        super().setCurrentIndex(index)

    def setCurrentWidget(self, page):
        index = self.indexOf(page)
        if index >= 0:
            self.setCurrentIndex(index)
        else:
            super().setCurrentWidget(page)

    def sizeHint(self):
        return QSize(900, 590)

    def minimumSizeHint(self):
        return QSize(300, 250)
