"""Login is separate from per-printer recording consent."""

from PySide6.QtCore import QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import QComboBox

from . import bambu_cloud as cloud
from . import desktop, privacy
from .desktop_ui import Form, button, layout


def remove_local_session(path):
    session = path / cloud.SESSION
    if not session.is_file():
        return False
    if desktop.discover(path)["running"]:
        raise ValueError("请先关闭本机记录，等待后台进程退出。")
    privacy.pause(path)
    session.unlink(missing_ok=True)
    return True


class Account(Form):
    response = Signal(object, object, str)

    def __init__(self, window):
        super().__init__(window, "拓竹账号")
        self.window = window
        self.root = self.device_settings_path = window.root
        self.devices = []
        self.busy = False
        self.response.connect(self.returned)
        self.resize(535, 540)
        self.note(
            "仅订阅所选 A1 的打印状态和进度。不会下发打印指令，也不拉取账号历史、切片或录像。云端记录可在打印结束后补关联切片。"
        )
        if (self.root / cloud.SESSION).is_file():
            self.note("移除后需重新登录。账号绑定和历史记录保留。")
            button(self.body, "移除此设备的本机拓竹登录", self.remove, "danger")
        row = layout(horizontal=True)
        self.body.addLayout(row)
        self.regions = QComboBox()
        self.regions.addItem("中国大陆", "cn")
        self.regions.addItem("国际地区", "global")
        row.addWidget(self.regions)
        self.send = button(row, "发送验证码", self.send_code)
        self.account = self.field("拓竹账号 · 大陆手机号或邮箱")
        self.code = self.field("短信或邮件验证码", password=True)
        self.verify = button(self.body, "登录并读取我的 A1 列表", self.login)
        self.choose = QComboBox()
        self.body.addWidget(self.choose)
        self.choose.setPlaceholderText("登录后选择一台 A1")
        self.notice = self.note(
            "登录不启动记录。仅在添加设备后，才会用当前 Windows 用户加密保存该设备的登录凭据。"
        )
        self.add = button(self.actions, "添加到多机管理", self.attach, "primary")
        self.add.setEnabled(False)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.controls)
        self.account.textChanged.connect(self.reset)
        self.regions.currentIndexChanged.connect(self.reset)

    def reset(self):
        self.devices.clear()
        self.choose.clear()
        self.add.setEnabled(False)
        self.code.clear()

    def controls(self):
        for widget in (self.regions, self.account, self.code, self.verify, self.choose):
            widget.setEnabled(not self.busy)
        self.send.setEnabled(not self.busy and not self.timer.isActive())
        self.add.setEnabled(bool(self.devices) and not self.busy)

    def worker(self, fn, callback):
        self.busy = True
        self.controls()
        self.notice.setText("正在连接拓竹服务…")

        def run():
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001 - keep account data out of error dialogs
                self.response.emit(
                    callback,
                    None,
                    str(exc) if type(exc) is ValueError else "操作失败，请检查网络或本机凭据。",
                )
            else:
                self.response.emit(callback, result, "")

        QThreadPool.globalInstance().start(run)

    @Slot(object, object, str)
    def returned(self, callback, value, error):
        self.busy = False
        if error:
            self.notice.setText(error)
        else:
            callback(value)
        self.controls()

    def send_code(self):
        region, account = self.regions.currentData(), self.account.text().strip()
        self.reset()
        try:
            cloud.validate_account(region, account)
        except ValueError as exc:
            self.notice.setText(str(exc))
            return
        self.timer.start(60000)
        self.worker(
            lambda: cloud.send_code(region, account),
            lambda _: self.notice.setText("已请求验证码，请在这里输入。请勿发给他人。"),
        )

    def login(self):
        region, account, code = (
            self.regions.currentData(),
            self.account.text().strip(),
            self.code.text().strip(),
        )
        self.reset()
        self.worker(lambda: cloud.login(region, account, code), self.populate)

    def populate(self, devices):
        self.devices = devices
        for name, online, session in devices:
            self.choose.addItem(
                f"{name}  ·  尾号 {session['serial'][-4:]}  ·  {'在线' if online else '离线'}"
            )
        self.choose.setCurrentIndex(0)
        self.notice.setText(
            "选中要添加的设备。添加后请在对应窗口手动开启记录。已有局域网绑定的设备沿用原库并切换到云端。"
        )

    def attach(self):
        if self.choose.currentIndex() < 0:
            return
        session = self.devices[self.choose.currentIndex()][2]
        self.worker(lambda: cloud.attach(self.root, session), self.attached)

    def attached(self, path):
        self.accept()
        self.window.switch_printer(path)

    def remove(self):
        if self.busy:
            return
        try:
            remove_local_session(self.root)
        except ValueError as exc:
            self.notice.setText(str(exc))
            return
        except OSError:
            self.notice.setText("未能移除本机登录，请检查数据目录的写入权限。")
            return
        self.accept()
        QTimer.singleShot(0, self.window.refresh)

    def reject(self):
        if not self.busy:
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)
