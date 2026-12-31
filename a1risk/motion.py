"""Small, interruptible transitions shared by the desktop and native workspace plugins.

The underlying widgets stay live. Timers never initiate actions, delay a click,
switch a page or own data. Only transition images are briefly held in local memory.
"""
from __future__ import annotations

import os
import sys
from time import perf_counter

from shiboken6 import isValid

from PySide6.QtCore import (
    QEasingCurve, QEvent, QObject, QPoint, QPointF, QRect, QRectF,
    Qt, QTimer,
)
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QRegion
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractScrollArea, QApplication, QPushButton,
    QStyle, QStyleOptionButton, QStylePainter, QWidget,
)


def reduced():
    value = os.getenv("A1_REDUCE_MOTION")
    if value is not None:
        return value.strip().lower() in ("1", "true", "on", "yes")
    if QApplication.platformName() in ("offscreen", "minimal"):
        return True
    if sys.platform == "win32":
        import ctypes
        enabled = ctypes.c_int(1)
        if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
            return not enabled.value
    return False


def enabled(widget):
    return widget.isVisible() and not QApplication.instance().property("a1ReduceMotion")


def mix(first, second, part):
    a, b = QColor(first), QColor(second)
    return QColor(*(round(i + (j-i)*part) for i, j in zip(a.getRgb(), b.getRgb())))


def screen_rate(widget):
    """Use the window's actual screen, including during a move between monitors."""
    screen = widget.screen()
    rate = screen.refreshRate() if screen is not None else 0.
    return rate if 10. <= rate <= 1000. else 60.


def target_rate(widget):
    cap = QApplication.instance().property("a1FrameLimit")
    rate = screen_rate(widget)
    return min(rate, float(cap)) if cap else rate


def configure(app, *, mode="system", cap=0, smooth=True):
    reduced_motion = reduced() if mode == "system" else mode == "off"
    if os.getenv("A1_REDUCE_MOTION", "").strip().lower() in ("1", "true", "on", "yes"):
        reduced_motion = True
    app.setProperty("a1FrameLimit", cap)
    app.setProperty("a1ReduceMotion", reduced_motion)
    app.setProperty("a1SmoothWheel", smooth)
    clock = getattr(app, "_a1_clock", None)
    if clock:
        for track in list(clock.playing):
            if reduced_motion:
                track.setCurrentTime(track.ms)
            elif not smooth and track.name == "_ease_wheel":
                track.stop()
        clock.retime()


class _WindowsPulse:
    """Single-use high-resolution wakes. No worker thread or global timer changes."""
    def __init__(self, clock):
        import ctypes
        from PySide6.QtCore import QWinEventNotifier
        from shiboken6 import VoidPtr

        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        self._api.CreateWaitableTimerExW.restype = ctypes.c_void_p
        self._due = ctypes.c_longlong()
        self._ptr = ctypes.byref(self._due)
        self.notifier = QWinEventNotifier()
        self.notifier.setParent(clock)
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, SYNCHRONIZE | TIMER_MODIFY_STATE
        self.handle = ctypes.c_void_p(self._api.CreateWaitableTimerExW(None, None, 2, 0x100002))
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.notifier.setHandle(VoidPtr(self.handle.value, 0))
            self.notifier.activated.connect(clock.tick)
            self.notifier.setEnabled(True)
            if not self.notifier.isEnabled():
                raise OSError("Qt timer notifier unavailable")
        except Exception:
            self.close()
            raise
        QApplication.instance().aboutToQuit.connect(self.close)

    def arm(self, seconds):
        self._due.value = -max(500, round(seconds * 10_000_000))
        return self.handle and self._api.SetWaitableTimer(self.handle, self._ptr, 0, None, None, False)

    def stop(self):
        if self.handle:
            self._api.CancelWaitableTimer(self.handle)

    def close(self):
        if self.handle:
            self.notifier.setEnabled(False)
            self.stop()
            self._api.CloseHandle(self.handle)
            self.handle = None


class _Clock(QObject):
    """One precise, demand-driven pulse for every active widget animation."""
    def __init__(self, app):
        super().__init__(app)
        self.playing = {}
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.tick)
        self.deadline = 0.
        self.interval = 1/60
        self.sequence = 0
        self.ticking = False
        self.pulse = None
        if sys.platform == "win32" and app.platformName() == "windows":
            try:
                self.pulse = _WindowsPulse(self)
            except (OSError, AttributeError, TypeError, ValueError, ImportError, RuntimeError):
                pass  # Older systems and other Qt bindings retain the precise Qt timer.

    def add(self, track):
        first = not self.playing
        self.playing[track] = None
        if first:
            self.retime()

    def remove(self, track):
        self.playing.pop(track, None)
        if not self.playing:
            self.timer.stop()
            if self.pulse:
                self.pulse.stop()

    def retime(self, *_):
        if not self.playing:
            return
        owner = next(iter(self.playing)).owner
        if isValid(owner):
            self.interval = 1/target_rate(owner)
        self.deadline = perf_counter() + self.interval
        self._arm()

    def _arm(self):
        # Schedule against the previous deadline. Work in paintEvent is part
        # of the frame budget, never an extra delay added to the next pulse.
        remaining = self.deadline - perf_counter()
        if self.pulse:
            if self.pulse.arm(remaining - .00027):
                return
            self.pulse.close()
            self.pulse = None
        self.timer.start(max(1, round(remaining*1000 - .4)))

    def tick(self):
        if not self.playing or self.ticking:
            return
        now = perf_counter()
        if now < self.deadline - .00075:
            self._arm()
            return
        self.ticking = True
        self.sequence += 1
        before = self.deadline
        try:
            for track in tuple(self.playing):
                if track in self.playing:
                    track.advance(now, self.interval)
        finally:
            self.ticking = False
            if self.playing and self.deadline == before:
                # Discard missed pulses without accumulating timer drift.
                self.deadline += max(1, 1 + int((now-before)/self.interval))*self.interval
                self._arm()


class _Track:
    """Elapsed-time interpolation. Retargeting cancels, never completes, the old path."""
    def __init__(self, owner, name, start, end, update, ms, done, curve):
        self.owner, self.name = owner, name
        self.start, self.end, self.ms = start, end, ms
        self.update, self.done = update, done
        self.ease = QEasingCurve(curve)
        self.origin = self.began = self.previous = perf_counter()
        self.clock = clock()
        self.last = start
        setattr(owner, name, self)
        self.clock.add(self)
        update(start)

    def pause(self):
        self.clock.remove(self)

    def stop(self):
        self.pause()
        if isValid(self.owner) and getattr(self.owner, self.name, None) is self:
            setattr(self.owner, self.name, None)

    def advance(self, now, interval):
        # Work during navigation can outlast the first few refreshes. Preserve
        # the opening motion without stretching a gesture or a timed sample.
        if (self.name in ("_ease_page", "_ease_marker", "_ease_lane", "_ease_width")
                and self.previous - self.origin < .048 and now - self.began < .16):
            budget = max(.012, 1.4 * interval)
            excess = now - self.previous - budget
            if excess > 0:
                self.origin = min(self.began + .054, self.origin + excess)
        self.previous = now
        self.setCurrentTime((now-self.origin)*1000)

    def setCurrentTime(self, ms):
        if not isValid(self.owner) or getattr(self.owner, self.name, None) is not self:
            self.pause()
            return
        t = min(1., max(0., ms/self.ms))
        if not self.owner.isVisible():
            t = 1.
        part = self.ease.valueForProgress(t)
        value = self.end if t == 1. else self.start + (self.end-self.start)*part
        if isinstance(self.start, int) and isinstance(self.end, int):
            value = round(value)
        if value != self.last:
            self.last = value
            self.update(value)
        if t == 1. and isValid(self.owner) and getattr(self.owner, self.name, None) is self:
            self.stop()
            if self.done:
                self.done()


def clock():
    app = QApplication.instance()
    if not hasattr(app, "_a1_clock"):
        app._a1_clock = _Clock(app)
    return app._a1_clock


def cancel(owner, key):
    previous = getattr(owner, "_ease_" + key, None)
    if previous is not None:
        previous.stop()


def animate(owner, key, start, end, update, ms=165, done=None, curve=QEasingCurve.OutCubic):
    """Always retarget from the displayed value. A cancelled run has no callback."""
    cancel(owner, key)
    if start == end or ms <= 0 or not enabled(owner):
        update(end)
        if done:
            done()
        return
    _Track(owner, "_ease_"+key, start, end, update, ms, done, curve)


def glide(owner, key, start, end, update, ms):
    """Retarget a scalar or rectangle with a continuous velocity and a quiet finish."""
    rect = isinstance(start, QRect)
    a = start.getRect() if rect else (start,)
    b = end.getRect() if rect else (end,)
    previous = getattr(owner, "_ease_" + key, None)
    inherited = getattr(previous, "_velocity", (0.,)*len(a))
    delta = tuple(y-x for x, y in zip(a, b))
    # Preserve momentum in the same direction. Braking or reversing only
    # travels another fraction of a pixel before following the new request.
    initial = []
    for speed, distance in zip(inherited, delta):
        limit = 4*abs(distance) if distance*speed > 0 else min(8., abs(distance))
        initial.append(max(-limit, min(limit, speed*ms)))
    speed = list(inherited)

    def step(t):
        values = []
        tail = (1-t)**4
        progress = 1-(1+4*t)*tail
        for i, (origin, length, lead) in enumerate(zip(a, delta, initial)):
            values.append(round(origin + length*progress + lead*t*tail))
            speed[i] = ((20*length*t + lead*(1-5*t))*(1-t)**3) / ms
        update(QRect(*values) if rect else values[0])

    if start == end:
        cancel(owner, key)
        update(end)
        return
    animate(owner, key, 0., 1., step, ms, curve=QEasingCurve.Linear)
    run = getattr(owner, "_ease_" + key, None)
    if run is not None:
        run._velocity = speed
        run._goal = end


def phase(widget, key, target, ms=150):
    def tick(value):
        setattr(widget, key, value)
        widget.update()
    animate(widget, key, getattr(widget, key, 0.), float(target), tick, ms)


class ActionButton(QPushButton):
    """Keep the native style, hit area, shortcuts and focus ring during feedback."""
    warmth = pressure = 0.

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pressed.connect(self._down)
        self.released.connect(self._up)

    def _down(self):
        self.pressure = max(.61, self.pressure)
        phase(self, "pressure", 1, 65)

    def _up(self):
        phase(self, "pressure", 0, 160)

    def enterEvent(self, event):
        super().enterEvent(event)
        phase(self, "warmth", 1, 110)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        phase(self, "warmth", 0, 150)

    def hideEvent(self, event):
        cancel(self, "warmth")
        cancel(self, "pressure")
        self.warmth = self.pressure = 0.
        super().hideEvent(event)

    def paintEvent(self, event):
        if not self.isEnabled() or not (self.warmth or self.pressure) or not enabled(self):
            return super().paintEvent(event)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.state &= ~(QStyle.State_MouseOver | QStyle.State_Sunken)
        with QStylePainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            if self.pressure:
                # Snap to a full pixel at rest, never resize the surrounding layout.
                cx, cy = self.width()/2, self.height()/2
                p.translate(cx, cy + .65*self.pressure)
                p.scale(1-min(.034, 3/max(1, self.width()))*self.pressure, 1-.04*self.pressure)
                p.translate(-cx, -cy)
            p.drawControl(QStyle.CE_PushButton, opt)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(225, 232, 248, round(19*self.warmth)))
            rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
            p.drawRoundedRect(rect, 5, 5)
            if self.pressure:
                p.setBrush(QColor(5, 9, 16, round(43*self.pressure)))
                p.drawRoundedRect(rect, 5, 5)


def snapshot(widget, rect=None):
    """Render a single opaque Qt surface at the device's native resolution."""
    rect = rect if rect is not None else widget.rect()
    scale = widget.devicePixelRatioF()
    frame = QPixmap(round(rect.width()*scale), round(rect.height()*scale))
    if not frame.isNull():
        frame.setDevicePixelRatio(scale)
        frame.fill(QColor("#111214"))
        with QPainter(frame) as painter:
            # Plugins can expose their own render() for business data.
            # Route directly to Qt, just as for QWidget.move on task lists.
            QWidget.render(widget, painter, QPoint(), QRegion(rect))
    return frame


class PageTransition(QWidget):
    """Render the outgoing workspace locally while the real destination takes over.

    Keep both endpoints in memory briefly. The opaque surface avoids redrawing
    a full tree of labels, delegates and charts for every intermediate frame.
    It never leaves Qt and is discarded on completion, input, resize or hide.
    """
    def __init__(self, stack, order=None):
        super().__init__(stack)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.hide()
        self.stack, self.order = stack, order
        self.index = stack.currentIndex()
        self.offset, self.alpha = QPoint(), 0
        self._frame = self._incoming = self._landing = None
        self._covered = QRect()
        self._soft = self._track = None
        self.progress = 0.
        self.selection_strength = 1.
        stack._page_surface = self
        self._prepared = False
        stack.installEventFilter(self)
        stack.currentChanged.connect(self.enter)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.Hide) and not self.isHidden():
            rect = self.stack.contentsRect()
            # A notice bar can appear or disappear during navigation, before
            # the first paint. Preserve the transition for that layout change.
            if (event.type() == QEvent.Resize and not self._shown_first and self._frame
                    and rect.width() == self.width() and not rect.isEmpty()
                    and self.stack.window().size() == self._window_size):
                dpr = self._frame.devicePixelRatioF()
                frame = QPixmap(self._frame.width(), round(rect.height()*dpr))
                frame.setDevicePixelRatio(dpr)
                frame.fill(QColor("#111214"))
                with QPainter(frame) as painter:
                    painter.drawPixmap(0, 0, self._frame)
                self._frame = frame
                self.setGeometry(rect)
                self._covered = self.rect()
            else:
                self.stop()
        return False

    def stop(self):
        cancel(self, "page")
        self.alpha = 0
        self._prepared = False
        self._frame = self._soft = self._track = self._incoming = self._landing = None
        self.selection_strength = 1.
        self._covered = QRect()
        self.hide()
        self._move(QPoint())

    def _move(self, shift):
        page = self.stack.currentWidget()
        if page is not None and (self.offset != shift or not shift.isNull()):
            QWidget.move(page, self.stack.contentsRect().topLeft() + shift)
        self.offset = shift

    def _nested(self):
        # Launching a workspace may also choose its initial sub-page. Only the
        # outer route should be seen. Never flash the last hidden tab on the way.
        parent = self.stack.parentWidget()
        while parent is not None:
            route = getattr(parent, "_page_surface", None)
            if route is not None and route._soft is not None:
                return True
            parent = parent.parentWidget()
        return False

    def prepare(self, index=None):
        """Take the current composition, including any unfinished prior transition."""
        stack = self.stack
        if (index == stack.currentIndex() or stack.currentIndex() < 0 or not enabled(stack)
                or stack.window().isMinimized() or not stack.updatesEnabled() or self._nested()):
            return False
        rect = stack.contentsRect()
        if rect.isEmpty() or rect.width()*rect.height()*stack.devicePixelRatioF()**2 > 9600000:
            return False
        frame = snapshot(stack, rect)
        self.stop()
        if frame.isNull():
            return False
        self._frame = frame
        # A single box-filtered copy is enough to pull focus off the outgoing
        # text. Scale that small image when painting, never blur the live page.
        small = frame.toImage().scaled(max(1, rect.width()//13), max(1, rect.height()//13),
                                       Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self._soft = QPixmap.fromImage(small)
        self._prepared = True
        return True

    def enter(self, index):
        old, self.index = self.index, index
        if old < 0 or index < 0 or index == old or not enabled(self.stack) or self._nested():
            self.stop()
            return
        if self.order and index in self.order and old in self.order:
            direction = 1 if self.order.index(index) > self.order.index(old) else -1
            delta = QPoint(min(34, max(18, self.stack.width()//36))*direction, 0)
        else:
            delta = QPoint(0, (1 if index > old else -1)*18)
        self._play(delta, 242)

    def reflow(self):
        if self._prepared:
            self._play(QPoint(), 150)

    def _play(self, delta, duration):
        if not self._prepared:
            self.stop()
        self._prepared = False
        if not enabled(self.stack):
            self.stop()
            return
        self._shown_first = False
        self._window_size = self.stack.window().size()
        self.setAttribute(Qt.WA_OpaquePaintEvent, self._frame is not None)
        self.setGeometry(self.stack.contentsRect())
        self.show()
        self.raise_()

        def step(t):
            self.progress = t
            if self._frame is not None and not self._shown_first and getattr(self, "_ease_page", None) in clock().playing:
                self.progress = t = 0.
            # Separate the first visual feedback from the cost of rendering
            # the destination. The old surface remains opaque at this point.
            if self._soft is not None and self._frame is not None and 0 < t < 1.:
                if self._soft.size() != self._frame.size():
                    soft = self._soft.toImage().scaled(self._frame.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                    self._soft = QPixmap.fromImage(soft)
                    self._soft.setDevicePixelRatio(self._frame.devicePixelRatioF())
            if .13 <= t < 1. and self._incoming is None and self._soft is not None:
                page = self.stack.currentWidget()
                if page is not None:
                    self._incoming = snapshot(page)
                    if self._track:
                        # Some delegates mute their native border while the
                        # shared outline moves. Blend only the destination
                        # patch back in when it lands, never two outlines.
                        landing = self._track[1].adjusted(-3, -3, 3, 3).intersected(page.rect())
                        if not landing.isEmpty():
                            strength = self.selection_strength
                            self.selection_strength = 1.
                            try:
                                self._landing = (landing.topLeft(), snapshot(page, landing))
                            finally:
                                self.selection_strength = strength
                if not self._incoming or self._incoming.isNull():
                    self.stop()
                    return
            if self._track:
                self.selection_strength = min(1., max(0., (t-.49)/.22))
            amount = (1-t)**2.6
            dpr = self.devicePixelRatioF()
            self.shift = QPointF(round(delta.x()*amount*dpr)/dpr, round(delta.y()*amount*dpr)/dpr)
            if self._incoming is None:
                if not t or self._frame is None:
                    self._move(self.shift.toPoint())
            elif not self.offset.isNull():
                self._move(QPoint())
            # Let the departing text lose detail before the new text comes
            # into focus. This leaves no seams or doubled text at mid-flight.
            fade = min(1., max(0., (t-.145)/.46))
            self.alpha = round(255*(1-fade*fade*(3-2*fade))) if self._soft else 0
            self._covered = self.rect() if self.alpha > 164 else QRect()
            if t >= .215:
                self._frame = None
            if not self.alpha:
                self._soft = None
            self.update()

        animate(self, "page", 0., 1., step, duration, self.stop, QEasingCurve.Linear)

    def track_selection(self, start, end):
        if not self.isHidden() and not start.isEmpty() and not end.isEmpty():
            self._track = (start, end)
            self.selection_strength = 0.

    def paintEvent(self, event):
        if self._incoming is None and not self.alpha and not self._track:
            return
        with QPainter(self) as p:
            if self._frame is not None and self.progress == 0.:
                self._shown_first = True
                p.drawPixmap(0, 0, self._frame)
                return
            if self._incoming is not None and self.alpha < 255:
                dx, dy = self.shift.x(), self.shift.y()
                if dx:
                    p.fillRect(QRectF(0 if dx>0 else self.width()+dx, 0, abs(dx), self.height()), QColor("#111214"))
                if dy:
                    p.fillRect(QRectF(0, 0 if dy>0 else self.height()+dy, self.width(), abs(dy)), QColor("#111214"))
                p.setCompositionMode(QPainter.CompositionMode_Source)
                p.drawPixmap(self.shift, self._incoming)
                p.setCompositionMode(QPainter.CompositionMode_SourceOver)
                if self._landing and self.selection_strength > 0:
                    point, landing = self._landing
                    p.setOpacity(self.selection_strength)
                    p.drawPixmap(self.shift + QPointF(point), landing)
                    p.setOpacity(1.)
            if self.alpha:
                p.setOpacity(self.alpha/255)
                p.drawPixmap(0, 0, self._soft)
                if self._frame is not None:
                    f = min(1., self.progress/.215)
                    p.setOpacity(1-f*f*(3-2*f))
                    p.drawPixmap(0, 0, self._frame)
            if self._track:
                start, end = self._track
                t = self.progress
                # Complete the journey before the native highlight takes over.
                # The initial edge stays put while the source card is sharp.
                u = min(1., max(0., (t-.19)/.41))
                s = 1-(1+4*u)*(1-u)**4
                goal = end.translated(self.shift.toPoint())
                x, y, w, h = [a+(b-a)*s for a, b in zip(start.getRect(), goal.getRect())]
                p.setOpacity(min(1., max(0., (t-.12)*10), 1-self.selection_strength))
                p.setRenderHint(QPainter.Antialiasing)
                p.setPen(QPen(QColor(171, 196, 238, 185), 1.2))
                p.setBrush(QColor(122, 156, 215, 42))
                p.drawRoundedRect(QRectF(x, y, w, h).adjusted(1, 1, -1, -1), 6., 6.)


class Marker(QWidget):
    """One moving highlight, never a second set of clickable tabs."""
    def __init__(self, parent, *, vertical=False):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self.vertical = vertical
        self.target = None
        self.hide()
        parent.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.Move, QEvent.Show, QEvent.LayoutRequest):
            if self.target is not None and (obj is self.target or obj is self.parentWidget()):
                self.sync(False)
        if event.type() == QEvent.Hide and obj is self.target:
            self.hide()
        return False

    def track(self, button):
        button.installEventFilter(self)
        button.toggled.connect(lambda on: self.follow(button) if on else None)
        if button.isChecked():
            self.follow(button, False)

    def follow(self, button, slide=True):
        self.target = button
        self.sync(slide)

    def sync(self, slide=False):
        if self.target is None:
            return self.hide()
        parent = self.parentWidget()
        if not self.target.isVisibleTo(parent):
            return self.hide()
        point = self.target.mapTo(parent, QPoint())
        width, height = self.target.width(), self.target.height()
        if getattr(self, "boxed", False):
            rect = QRect(point.x()+2, point.y()+1, max(1, width-4), max(1, height-2))
        elif self.vertical:
            rect = QRect(point.x() + 1, point.y() + (height - 22)//2, 3, 22)
        else:
            rect = QRect(point.x() + 10, point.y() + height - 2, max(10, width - 20), 2)
        running = getattr(self, "_ease_marker", None)
        if running is not None and getattr(running, "_goal", None) == rect:
            return
        if (slide or running is not None) and self.isVisible() and self.geometry() != rect:
            glide(self, "marker", self.geometry(), rect, self.setGeometry, 258)
        else:
            cancel(self, "marker")
            self.setGeometry(rect)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#acbddb"))
            p.drawRoundedRect(QRectF(self.rect()), 1., 1.)


class ScopeMarker(Marker):
    """A single moving indicator for the metric filter in the task queue."""
    boxed = True

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setBrush(QColor(140, 163, 206, 21))
            p.setPen(QColor(160, 185, 228, 68))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 5.5, 5.5)


def disclose(widget, show):
    """Reveal an optional section in place, keeping its actual fields usable."""
    if not enabled(widget.parentWidget()) or (widget.isHidden() and not show):
        cancel(widget, "reveal")
        widget.setMaximumHeight(16777215)
        widget.setVisible(show)
        return
    begin = 0 if widget.isHidden() else widget.height()
    extent = widget.layout().sizeHint().height() if widget.layout() else widget.sizeHint().height()
    widget.setMaximumHeight(begin)
    widget.show()

    def done():
        if not show:
            widget.hide()
        widget.setMaximumHeight(16777215)

    animate(widget, "reveal", begin, max(1, extent) if show else 0, widget.setMaximumHeight,
            205 if show else 150, done)


class _Wheel(QObject):
    """Ease discrete wheel notches, leaving touchpads and native gestures alone."""
    def eventFilter(self, obj, event):
        kind = event.type()
        if kind != QEvent.Wheel:
            if kind == QEvent.Hide and getattr(obj, "_ease_wheel", None) is not None:
                cancel(obj, "wheel")
            elif kind in (QEvent.MouseButtonPress, QEvent.KeyPress) and isinstance(obj, QWidget):
                # A click in a moving row belongs to that row. Stop momentum
                # in all enclosing viewports before their press handlers run.
                current = obj
                while current is not None:
                    if isinstance(current, QAbstractScrollArea):
                        self.stop(current)
                    surface = getattr(current, "_page_surface", None)
                    if surface is not None and surface._incoming is not None and surface._covered.isEmpty():
                        surface.stop()
                    if surface is not None and not surface._covered.isEmpty():
                        # A control hidden by the departing page cannot be
                        # activated by a click intended for the old page.
                        if kind == QEvent.MouseButtonPress:
                            point = obj.mapTo(current, event.position().toPoint()) - surface.pos()
                            if surface._covered.contains(point):
                                surface.stop()
                                event.accept()
                                return True
                        else:
                            surface.stop()
                    if current.isWindow():
                        break
                    current = current.parentWidget()
            return False
        if not isinstance(obj, QWidget):
            return False
        current = obj
        while current is not None:
            surface = getattr(current, "_page_surface", None)
            if surface is not None and not surface.isHidden():
                surface.stop()
            if current.isWindow():
                break
            current = current.parentWidget()
        area = obj.parentWidget()
        if not isinstance(area, QAbstractScrollArea) or area.viewport() is not obj:
            return False
        if (not enabled(area) or QApplication.instance().property("a1SmoothWheel") is False
                or not event.pixelDelta().isNull()
                or event.phase() != Qt.NoScrollPhase
                or event.modifiers() not in (Qt.NoModifier, Qt.ShiftModifier)):
            self.stop(area)
            return False
        angles = event.angleDelta()
        horizontal = bool(angles.x()) or event.modifiers() == Qt.ShiftModifier
        delta = angles.x() or angles.y()
        if delta == 0 or delta % 120:
            self.stop(area)
            return False
        if isinstance(area, QAbstractItemView):
            mode = area.horizontalScrollMode() if horizontal else area.verticalScrollMode()
            if mode != QAbstractItemView.ScrollPerPixel:
                return False
        bar = area.horizontalScrollBar() if horizontal else area.verticalScrollBar()
        if not bar.isVisible() or bar.minimum() >= bar.maximum() or bar.isSliderDown():
            return False
        pos = bar.value()
        lines = QApplication.wheelScrollLines()
        if lines < 1:
            return False
        pixels = max(24, min(40, bar.singleStep())) * lines
        movement = -int(delta/120)*min(bar.pageStep(), pixels)
        running = getattr(bar, "_ease_wheel", None)
        goal = getattr(running, "_goal", pos)
        if (goal-pos)*movement <= 0:
            goal = pos
        target = min(bar.maximum(), max(bar.minimum(), goal+movement))
        if target == pos:
            cancel(bar, "wheel")
            return False
        glide(bar, "wheel", pos, target, bar.setValue, 185)
        event.accept()
        return True

    @staticmethod
    def stop(area):
        for bar in (area.horizontalScrollBar(), area.verticalScrollBar()):
            if getattr(bar, "_ease_wheel", None) is not None:
                cancel(bar, "wheel")


def install(app):
    if app.property("a1ReduceMotion") is None:
        app.setProperty("a1ReduceMotion", reduced())
    if not hasattr(app, "_desktop_wheel"):
        app._desktop_wheel = _Wheel(app)
        app.installEventFilter(app._desktop_wheel)
