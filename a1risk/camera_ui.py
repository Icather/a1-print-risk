"""Transient, per-device camera windows for idle LAN printers."""

from PySide6.QtCore import QLockFile, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QMessageBox, QSizePolicy

from . import desktop
from .desktop_ui import button, label, layout
from .idle_camera import IdleStream, unavailable


class Viewer(QDialog):
    stopped = Signal()

    def __init__(self, parent, path, running, lock):
        super().__init__(parent)
        self.path, self.lock = path, lock
        self.stream = IdleStream(path, running)
        self.pix = self.frame_received = None
        self.resize(680, 515)
        self.setMinimumSize(420, 325)
        box = layout(self, margin=16, gap=10)
        self.picture = label(box, "正在连接…", "image", True, 1)
        self.picture.setMinimumHeight(130)
        self.picture.setAlignment(Qt.AlignCenter)
        self.picture.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.note = label(box, "仅本机预览，不保存画面。检测到打印任务会自动关闭串流。", "muted", True)
        controls = layout(horizontal=True)
        box.addLayout(controls)
        self.status = label(controls, "正在连接…", "accent", True, 1)
        self.off = button(controls, "关闭串流", self.close)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_frame)
        self.timer.start(100)
        self.finished.connect(self.release)
        self.finished.connect(self.deleteLater)

    def set_name(self):
        name = desktop.profile_alias(self.path) or desktop.state(self.path).get("host") or "A1"
        self.setWindowTitle("摄像头串流  ·  " + name)

    def release(self):
        self.stream.stop()
        self.timer.stop()
        self.pix = self.frame_received = None
        self.picture.clear()
        if self.lock.isLocked():
            self.lock.unlock()

    def update_frame(self):
        message, frame, ended = self.stream.take()
        if ended:
            self.release()
            self.picture.setText(message)
            self.status.setText("串流已关闭")
            self.off.setText("关闭窗口")
            self.stopped.emit()
            return
        if frame:
            data, stamp, received = frame
            pix = QPixmap()
            if pix.loadFromData(data, "JPG"):
                self.pix = pix
                self.frame_received = received
                self.scale()
                self.status.setText(f"正在串流  ·  {pix.width()} × {pix.height()}  ·  {stamp}")
        elif not self.pix:
            self.picture.setText(message)

    def scale(self):
        if self.pix:
            self.picture.setPixmap(self.pix.scaled(self.picture.contentsRect().size(),
                                                    Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.scale()


class Cameras(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.windows = {}

    def update_button(self, btn, path, running, *, hide=False):
        viewer = self.windows.get(path)
        opened = viewer is not None and not viewer.stream.done.is_set()
        reason = unavailable(path, desktop.state(path), running)
        btn.setVisible(opened or not (hide and reason))
        btn.setEnabled(opened or not reason)
        btn.setCheckable(True)
        btn.setChecked(opened)
        btn.setText(("关闭" if opened else "开启") + ("串流" if hide else "摄像头串流"))
        btn.setToolTip("关闭此设备的临时预览" if opened else
                       reason or "仅在设备空闲时查看相机。不保存、不上传，不改变记录开关。")

    def toggle(self, parent, path, running, *, interactive=True):
        previous = self.windows.get(path)
        if previous:
            opened = not previous.stream.done.is_set()
            previous.close()
            if opened:
                return
        reason = unavailable(path, desktop.state(path), running)
        if reason:
            self.changed.emit()
            if not interactive:
                raise ValueError(reason)
            QMessageBox.information(parent, "摄像头串流", reason)
            return
        lock = QLockFile(str(path / "空闲相机.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            self.changed.emit()
            reason = "这台设备的串流已在其他窗口打开，或无法锁定设备目录。"
            if not interactive:
                raise ValueError(reason)
            QMessageBox.information(parent, "摄像头串流", reason)
            return
        viewer = Viewer(parent, path, running, lock)
        self.windows[path] = viewer
        viewer.set_name()
        viewer.stopped.connect(self.changed)
        viewer.finished.connect(lambda: self.forget(path, viewer))
        viewer.stream.start()
        viewer.show()
        self.changed.emit()

    def forget(self, path, viewer):
        if self.windows.get(path) is viewer:
            self.windows.pop(path)
            self.changed.emit()

    def close_all(self, parent=None):
        for view in tuple(self.windows.values()):
            if parent is None or view.parentWidget() is parent:
                view.close()
