"""Local per-printer pairing controls. No secrets are returned to Qt from Studio."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog

from . import desktop
from .desktop_ui import Form, button


class PairingForm(Form):
    def __init__(self, parent, path, name, host):
        super().__init__(parent, "修改 IP 和配对码", cancel="关闭")
        self.path, self.old = path, host
        self.setMinimumWidth(535)
        self.note(f"{name}    ·    {host or '待配对'}")
        self.ip = self.field("局域网 IPv4 地址", host)
        self.ip.setPlaceholderText("填写打印机当前 IP")
        self.code = self.field("8 位配对码", password=True)
        self.code.setPlaceholderText("留空沿用套件原配对码")
        self.note("从 Studio 同步会自动获取这台打印机的地址和配对码。核对身份并收到实时状态后才更新，保留原记录。")
        self.message = self.note("保存不会启动采集器或改变打印状态。")
        self.sync_btn = button(self.actions, "从本机 Studio 同步", self.sync, "good")
        self.save_btn = button(self.actions, "验证并保存", self.manual, "primary")
        self.save_btn.setDefault(True)
        self.cancelled = Event()
        self.task = None
        self.check = QTimer(self)
        self.check.timeout.connect(self.completed)
        self.finished.connect(lambda _: self.code.clear())

    def manual(self):
        try:
            host = desktop.address(self.ip.text().strip())
        except ValueError as exc:
            self.message.setText(str(exc))
            self.ip.setFocus()
            return
        code = self.code.text()
        if code and (len(code) != 8 or not code.isascii() or not code.isalnum()):
            self.message.setText("配对码应为 8 位字母或数字。")
            self.code.setFocus()
            return
        self.begin(host, code, False)

    def sync(self):
        if self.code.text() or self.ip.text().strip() != self.old:
            self.message.setText("已手动修改内容。请点「验证并保存」，或清空配对码并还原 IP 后再同步。")
            return
        self.begin(self.old, "", True)

    def begin(self, host, code, studio):
        if self.task is not None:
            return
        self.code.clear()
        self.message.setText("正在读取本机 Studio 配对并验证设备…" if studio else "正在核对设备身份和实时状态…")
        for field in (self.ip, self.code, self.sync_btn, self.save_btn):
            field.setEnabled(False)
        self.cancelled.clear()
        cancelled = self.cancelled

        def check_cancelled():
            if cancelled.is_set():
                raise ValueError("已取消，原配对未变。")

        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pair-selected")
        self.task = self.pool.submit(desktop.update_pairing, self.path, host, code,
                                     previous_host=self.old, studio=studio, guard=check_cancelled)
        self.check.start(120)

    def completed(self):
        if not self.task or not self.task.done():
            return
        self.check.stop()
        task, self.task = self.task, None
        self.pool.shutdown(wait=False)
        try:
            self.result_host = task.result()["host"]
        except ValueError as exc:
            self.message.setText(str(exc)[:220])
        except Exception:
            self.message.setText("更新未完成，请检查打印机连接、证书和本机写入权限。")
        else:
            self.accept()
            return
        for field in (self.ip, self.code, self.sync_btn, self.save_btn):
            field.setEnabled(True)
        self.code.setFocus()

    def reject(self):
        if self.task is None:
            super().reject()
        else:
            self.cancelled.set()
            self.message.setText("正在取消，请等待设备检查结束…")

    def closeEvent(self, event):
        if self.task is not None:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)


def edit_pairing(parent, recorders, path, name, host, *, sync=False):
    if path in recorders.pending or path in recorders.editing:
        return None
    recorders.editing.add(path)
    try:
        dlg = PairingForm(parent, path, name, host)
        if sync:
            dlg.sync()
        if dlg.exec() == QDialog.Accepted:
            recorders.reset(path)
            return dlg.result_host
    finally:
        recorders.editing.discard(path)
    return None
