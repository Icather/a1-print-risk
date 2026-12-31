"""Native three-layer GitHub contribution center."""

import re
from threading import Event

from PySide6.QtCore import (
    QProcess,
    QProcessEnvironment,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
)

from . import github, originals, training
from .contributions import receipt_index
from .transfer import Transfer
from .desktop_ui import button, label, layout
from .store import open_store


def data_size(value):
    if value >= 1024**3:
        return f"{value / 1024**3:.2f} GB"
    if value >= 1024**2:
        return f"{value / 1024**2:.2f} MB"
    return f"{value / 1024:.1f} KB"


class GitHubDialog(QDialog):
    finished_job = Signal(object, object, str)
    training_progress = Signal(int, int)

    def __init__(self, parent, root, selected=None):
        super().__init__(parent)
        self.root = root
        self.identity = self.process = None
        self.mode = "public"
        self.training_plan = self.original_plan = None
        self.link = self.training_link = self.original_link = ""
        self.busy = False
        self.training_preview_cancel = None
        self.finished_job.connect(self.done_job)
        self.training_progress.connect(self.show_training_progress)
        self.finished.connect(self.deleteLater)
        self.setWindowTitle("GitHub 贡献  ·  a1炸单检测套件")
        area = self.screen().availableGeometry()
        self.resize(min(850, area.width() - 50), min(790, area.height() - 65))
        box = layout(self, gap=9, margin=20)
        row = layout(horizontal=True)
        box.addLayout(row)
        self.user = label(row, "GitHub 数据贡献", "brand", stretch=1)
        self.signin = button(row, "登录 GitHub", self.login, "primary")
        self.signout = button(row, "退出账号", self.logout, "link")
        self.help = label(
            box,
            "优先使用这台电脑的 GitHub CLI 登录态。首次登录需在浏览器授权，凭据由 GitHub CLI 管理。",
            "muted",
            True,
        )
        self.device_row = layout(horizontal=True)
        box.addLayout(self.device_row)
        self.code = label(self.device_row, "", "accent", stretch=1)
        self.code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.browser = button(
            self.device_row,
            "打开授权页",
            lambda: QDesktopServices.openUrl(QUrl("https://github.com/login/device")),
            "link",
        )
        self.cancel = button(self.device_row, "取消授权", self.cancel_login, "link")
        self.device(False)

        row = layout(horizontal=True)
        box.addLayout(row)
        self.public_button = button(row, "公开统计说明", lambda: self.select_mode("public"))
        self.training_button = button(row, "加密训练表（推荐）", lambda: self.select_mode("training"), "primary")
        self.originals_button = button(row, "加密上传原件", lambda: self.select_mode("originals"))
        row.addStretch()
        self.docs = button(
            row,
            "仓库三层数据说明",
            lambda: QDesktopServices.openUrl(
                QUrl(github.WEB + "/blob/main/三层数据说明.md")
            ),
            "link",
        )
        row = layout(horizontal=True)
        box.addLayout(row)
        self.title = label(row, "公开统计", "accent")
        row.addStretch()
        self.scope = QComboBox()
        if selected:
            self.scope.addItem("当前选中的一盘", selected)
        self.scope.addItem("本机此库全部记录", None)
        row.addWidget(self.scope)
        self.reload = button(row, "刷新预览", self.refresh, "link")
        self.cancel_preview = button(row, "取消预览", self.cancel_training_preview, "link")
        self.cancel_preview.setAutoDefault(False)
        self.summary = label(box, "", "muted", True)
        self.viewer = QPlainTextEdit()
        self.viewer.setReadOnly(True)
        self.viewer.setTextInteractionFlags(Qt.NoTextInteraction)
        self.viewer.setContextMenuPolicy(Qt.NoContextMenu)
        box.addWidget(self.viewer, 1)

        self.training_contents = label(
            box,
            "训练表仅接收已复核有效盘，包含工艺与几何统计、结果、各项问题类型与层号、化名编号及分组标识。"
            "化名编号由库身份和实打编号在本机推导；维护者分配随机编号。"
            "排除录像、原件、坐标和手写文字。请核对上方实际待加密内容。",
            "muted",
            True,
        )
        self.training_rights = QCheckBox("我有权提供上方训练表，同意项目维护者用于统计、研究及训练")
        box.addWidget(self.training_rights)
        self.training_warning = label(
            box,
            "训练表在本机加密后上传公开 GitHub 分支并创建独立 PR。维护者可解密，"
            "账号及文件大小公开，密文可能长期可见。",
            "warn",
            True,
        )
        self.training_permission = QCheckBox("我理解上述公开信息和长期留存风险，同意上传本批密文")
        box.addWidget(self.training_permission)
        self.original_contents = label(
            box,
            "原始切片内可能含其他盘的模型、工程设置、个人信息及缩略图。"
            "还会提供关联 STL、打印时间、逐层记录、手填标注原文和三维笔迹。排除录像及独立相机画面。",
            "muted",
            True,
        )
        self.original_rights = QCheckBox("我有权提供上述全部原件，同意项目维护者用于统计、研究及训练")
        box.addWidget(self.original_rights)
        self.original_warning = label(
            box,
            "密文将上传至公开 GitHub 分支，并向 Icather/a1-print-risk 创建独立 PR。"
            "账号与文件大小公开，维护者可解密，GitHub 历史可能长期留存，撤回困难。",
            "warn",
            True,
        )
        self.original_permission = QCheckBox("我理解上述公开信息和长期留存风险，同意上传本批密文")
        box.addWidget(self.original_permission)
        self.notice = label(box, "", "accent", True)
        self.transfer = None
        self.progress = QProgressBar()
        self.progress.setAccessibleName("GitHub 贡献进度")
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(9)
        self.progress.setStyleSheet("QProgressBar{background:#313842;border:0;border-radius:4px;}"
                                    "QProgressBar::chunk{background:#aec0dd;border-radius:4px;}")
        box.addWidget(self.progress)
        self.speed = label(box, "", "muted", True)
        self.speed.setToolTip("按本次上传实际发送的请求正文统计，含 Base64 编码。网速取最近约 2 秒。")
        self.progress.hide()
        self.speed.hide()
        self.transfer_timer = QTimer(self)
        self.transfer_timer.setInterval(200)
        self.transfer_timer.timeout.connect(self.show_transfer)
        row = layout(horizontal=True)
        box.addLayout(row)
        self.last = button(row, "查看历史公开 PR", self.open_last, "link")
        self.training_last = button(row, "查看训练表 PR", self.open_training_last, "link")
        self.original_last = button(row, "查看原件 PR", self.open_original_last, "link")
        row.addStretch()
        self.training_send = button(row, "确认并加密上传训练表", self.publish_training, "primary")
        self.original_send = button(row, "确认并加密上传原件", self.publish_originals, "primary")
        for b in (self.signin, self.public_button, self.training_button,
                  self.originals_button, self.training_send, self.original_send):
            b.setAutoDefault(False)
        for check in (self.training_rights, self.training_permission,
                      self.original_rights, self.original_permission):
            check.toggled.connect(self.controls)
        self.saved_links = {}
        self.scope.currentIndexChanged.connect(self.scope_changed)
        try:
            with open_store(self.root) as store:
                self.saved_links = receipt_index(store.db)
                result = store.db.execute(
                    "SELECT value FROM preferences WHERE name='last_github_pr'"
                ).fetchone()
            if result and re.fullmatch(re.escape(github.WEB) + r"/pull/[1-9][0-9]*", result[0]):
                self.link = result[0]
        except Exception:  # Historical link is optional.
            pass
        self.refresh()

    def device(self, active):
        self.code.setVisible(active)
        self.browser.setVisible(active)
        self.cancel.setVisible(active)
        self.code.clear()

    def controls(self):
        self.user.setText("@" + self.identity[0] if self.identity else "GitHub 数据贡献")
        self.signin.setVisible(not self.identity)
        self.signout.setVisible(bool(self.identity))
        ready = not self.busy and self.process is None
        for widget in (self.signin, self.signout, self.reload, self.scope):
            widget.setEnabled(ready)
        for mode, widget in (("public", self.public_button), ("training", self.training_button),
                             ("originals", self.originals_button)):
            widget.setEnabled(ready and mode != self.mode)
        self.scope.setVisible(self.mode != "public")
        self.reload.setVisible(self.mode != "public")
        event = self.training_preview_cancel
        self.cancel_preview.setVisible(event is not None)
        self.cancel_preview.setEnabled(event is not None and not event.is_set())
        self.last.setVisible(self.mode == "public" and bool(self.link))
        for mode, plan, contents, rights, warning, permission, send, last, link in (
            ("training", self.training_plan, self.training_contents, self.training_rights,
             self.training_warning, self.training_permission, self.training_send,
             self.training_last, self.training_link),
            ("originals", self.original_plan, self.original_contents, self.original_rights,
             self.original_warning, self.original_permission, self.original_send,
             self.original_last, self.original_link),
        ):
            active = self.mode == mode
            allowed = bool(active and ready and self.identity and plan)
            for widget in (contents, rights, warning, permission, send):
                widget.setVisible(active)
            rights.setEnabled(allowed)
            permission.setEnabled(allowed)
            send.setEnabled(allowed and rights.isChecked() and permission.isChecked())
            last.setVisible(active and bool(link))

    def reset_permissions(self):
        for check in (self.training_rights, self.training_permission,
                      self.original_rights, self.original_permission):
            check.setChecked(False)

    def select_mode(self, mode):
        if self.busy or self.process is not None or self.mode == mode:
            return
        self.mode = mode
        self.refresh()

    def scope_changed(self):
        self.training_link = self.original_link = ""
        self.reset_permissions()
        self.training_plan = self.original_plan = None
        self.refresh()

    def refresh(self):
        if self.busy or self.process is not None:
            return
        self.reset_permissions()
        self.training_plan = self.original_plan = None
        self.progress.hide()
        self.speed.hide()
        self.viewer.clear()
        history = self.saved_links.get(self.scope.currentData(), {})
        if history.get("training"):
            self.training_link = github.WEB + "/pull/" + str(history["training"])
        if history.get("originals"):
            self.original_link = github.WEB + "/pull/" + str(history["originals"])
        if self.mode == "public":
            self.title.setText("公开统计")
            self.summary.setText("公开层由项目维护者汇合多位贡献者的数据后发布统计汇总。")
            self.viewer.setPlainText(
                "公开统计\n"
                "维护者汇合多位贡献者的数据后发布人数、盘数、结果分布等统计汇总。\n\n"
                "加密训练表（推荐）\n"
                "提供已复核有效盘的工艺与几何统计、结果、各项问题类型与层号、化名编号及分组标识。"
                "维护者解密后用于统计、研究及训练。\n\n"
                "加密上传原件（可选）\n"
                "经授权将切片文件、关联模型和打印记录加密交付维护者，便于进一步研究。"
                "排除录像及独立相机画面。\n\n"
                "详情参见仓库三层数据说明。"
            )
            self.notice.setText("请选择适合本批数据的加密贡献方式。")
            self.controls()
            return
        is_training = self.mode == "training"
        self.title.setText("加密训练表预览" if is_training else "原件加密预览")
        self.scope.setItemText(
            self.scope.count() - 1,
            "本机此库全部有效已复核盘" if is_training else "本机此库全部已结束未排除记录",
        )
        self.summary.setText(
            "请核对逐盘明细、指标及实际训练表 JSON。" if is_training
            else "请核对本批每盘文件、缺失项、大小及指纹。"
        )
        selected, mode = self.scope.currentData(), self.mode
        if is_training:
            self.training_preview_cancel = Event()
        cancel_event = self.training_preview_cancel

        def preview():
            with open_store(self.root) as store:
                if is_training:
                    return training.preview(
                        store, selected, progress=self.training_progress.emit, cancelled=cancel_event.is_set
                    )
                return originals.preview(store, selected)

        def previewed(plan):
            if mode != self.mode or selected != self.scope.currentData():
                self.refresh()
                return
            if is_training:
                self.training_plan = plan
            else:
                self.original_plan = plan
            self.show_preview()
            self.notice.setText("请核对本批范围并逐项确认。" if self.identity else "请登录 GitHub 后逐项确认。")

        self.job(preview, previewed, "正在本机读取刀路并生成加密训练表预览，全库可能需要较长时间…" if is_training
                 else "正在本机读取原件并计算指纹…")

    @Slot(int, int)
    def show_training_progress(self, current, total):
        event = self.training_preview_cancel
        if event is not None and not event.is_set():
            self.progress.show()
            self.progress.setRange(0, total)
            self.progress.setValue(current - 1)
            self.notice.setText(f"正在本机提取训练表，第 {current} / {total} 盘，请等待…")

    def cancel_training_preview(self):
        event = self.training_preview_cancel
        if event is not None:
            event.set()
            self.notice.setText("正在取消训练表预览…")
            self.controls()

    def show_preview(self):
        plan = self.training_plan if self.mode == "training" else self.original_plan
        if self.mode != "public" and plan:
            account = "@" + self.identity[0] if self.identity else "尚未登录"
            self.viewer.setPlainText(
                f"GitHub 账号：{account}\n本批范围：{self.scope.currentText()}\n\n"
                + plan.summary
            )

    def publish_training(self):
        if self.mode == "training" and self.training_send.isEnabled():
            self.publish_encrypted(training, self.training_plan, self.submitted_training,
                                   "正在复核本批训练表、加密并创建独立 PR，请等待…")

    def publish_originals(self):
        if self.mode == "originals" and self.original_send.isEnabled():
            self.publish_encrypted(originals, self.original_plan, self.submitted_originals,
                                   "正在复核本批原件、加密并创建独立 PR，请等待…")

    def publish_encrypted(self, module, plan, callback, message):
        selected, identity, mode = self.scope.currentData(), self.identity, self.mode
        self.reset_permissions()

        self.transfer = progress = Transfer()
        self.progress.show()
        self.speed.show()
        self.show_transfer()
        self.transfer_timer.start()

        def send():
            with open_store(self.root) as store:
                return module.publish(store, selected, plan, identity, consent=True, progress=progress)

        def submitted(link):
            if mode != self.mode or selected != self.scope.currentData() or identity != self.identity:
                self.refresh()
                return
            if selected:
                self.saved_links.setdefault(selected, {})[mode] = int(link.rsplit("/", 1)[1])
            callback(link)

        self.job(send, submitted, message)

    def show_transfer(self):
        if not self.transfer:
            return
        stage, sent, total, speed = self.transfer.snapshot()
        self.notice.setText(stage + "…")
        if not total:
            self.progress.setRange(0, 0)
            self.speed.setText("上传速度 —  ·  尚未传输")
            return
        self.progress.setRange(0, 100)
        percent = min(99, 100 * sent // total)
        self.progress.setValue(percent)
        self.speed.setText(f"{percent}%    ·    已发送 {data_size(sent)} / {data_size(total)}"
                           f"    ·    上传速度 {data_size(speed)}/s")

    def finish_transfer(self, error):
        self.transfer_timer.stop()
        _, sent, total, _ = self.transfer.snapshot()
        average = self.transfer.average()
        self.transfer = None
        if error:
            self.progress.hide()
            self.speed.hide()
            return
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        detail = (f"已发送 {data_size(sent)}    ·    平均上传 {data_size(average)}/s"
                  if total else "已有同批记录，无需重传")
        self.speed.setText(f"100%    ·    {detail}    ·    GitHub 已确认")

    def submitted_training(self, link):
        self.training_link = link
        self.notice.setText("已创建或找到本批加密训练表 PR，点击「查看训练表 PR」查看。")

    def submitted_originals(self, link):
        self.original_link = link
        self.notice.setText("已创建或找到本批加密原件 PR，点击「查看原件 PR」查看。")

    def open_last(self):
        if self.link:
            QDesktopServices.openUrl(QUrl(self.link))

    def open_training_last(self):
        if self.training_link:
            QDesktopServices.openUrl(QUrl(self.training_link))

    def open_original_last(self):
        if self.original_link:
            QDesktopServices.openUrl(QUrl(self.original_link))

    def job(self, task, callback, message):
        self.busy = True
        self.notice.setText(message)
        self.controls()

        def worker():
            try:
                value = task()
            except Exception as exc:  # noqa: BLE001 - surface only sanitized operation errors
                msg = (
                    str(exc)
                    if type(exc) in (ValueError, github.ApiError)
                    else "操作未完成，请检查网络和数据目录后重试。"
                )
                self.finished_job.emit(callback, None, msg[:180])
            else:
                self.finished_job.emit(callback, value, "")

        QThreadPool.globalInstance().start(worker)

    @Slot(object, object, str)
    def done_job(self, callback, value, error):
        self.busy = False
        if self.transfer:
            self.finish_transfer(error)
        event = self.training_preview_cancel
        self.training_preview_cancel = None
        if event is not None:
            self.progress.hide()
        if event is not None and event.is_set():
            error = "已取消训练表预览"
        if error:
            self.notice.setText(error)
            self.reset_permissions()
            if self.mode != "public":
                self.training_plan = self.original_plan = None
                self.viewer.clear()
                self.summary.setText("暂无可确认的本批预览，请刷新重试。")
        else:
            callback(value)
        self.controls()

    def login(self):
        def check():
            try:
                return github.account()
            except github.ApiError as exc:
                if exc.status in (0, 401):
                    return None
                raise

        self.job(
            check,
            lambda user: self.connected(user) if user else self.start_browser(),
            "正在核对本机账号…",
        )

    def connected(self, user):
        self.identity = user
        self.reset_permissions()
        self.training_link = self.original_link = ""
        self.show_preview()
        self.notice.setText("账号已核对，请按本批预览逐项确认。")

    def logout(self):
        if (
            QMessageBox.question(
                self,
                "退出 GitHub",
                "这也会退出本机 GitHub CLI 的此账号，影响其他使用它的程序。确认退出？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            self.job(lambda: github.logout(self.identity), self.logged_out, "正在退出账号…")

    def logged_out(self, _):
        self.identity = None
        self.reset_permissions()
        self.training_link = self.original_link = ""
        self.show_preview()
        self.notice.setText("已退出此 GitHub CLI 账号。")

    def start_browser(self):
        try:
            tool = github.cli()
        except ValueError as exc:
            self.notice.setText(str(exc))
            return
        self.device(True)
        self.buffer = b""
        self.notice.setText("请在浏览器核对 GitHub CLI 的授权范围并完成登录。请勿向他人提供验证码。")
        p = self.process = QProcess(self)
        env = QProcessEnvironment()
        for k, v in github.environment().items():
            env.insert(k, v)
        p.setProcessEnvironment(env)
        p.setProcessChannelMode(QProcess.MergedChannels)
        p.setStandardInputFile(QProcess.nullDevice())
        p.readyReadStandardOutput.connect(self.read_code)
        p.finished.connect(self.login_done)
        p.errorOccurred.connect(
            lambda err: self.login_done(1) if err == QProcess.FailedToStart else None
        )
        QTimer.singleShot(900000, p, self.cancel_login)
        p.start(tool, github.LOGIN_ARGS)
        self.controls()

    def read_code(self):
        if self.process:
            self.buffer = (self.buffer + bytes(self.process.readAllStandardOutput()))[-2048:]
            match = re.search(rb"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", self.buffer)
            if match:
                self.code.setText("一次性验证码   " + match[0].decode())

    def login_done(self, result):
        if self.process is None:
            return
        self.process.deleteLater()
        self.process = None
        self.buffer = b""
        self.device(False)
        if result:
            self.notice.setText("授权未完成，请检查网络后重试。")
            self.controls()
        else:
            self.job(github.account, self.connected, "正在确认登录账号…")

    def cancel_login(self):
        if self.process:
            self.process.kill()
            self.process.waitForFinished(1500)
            self.notice.setText("已取消本次授权。")

    def reject(self):
        if not self.busy:
            self.cancel_login()
            super().reject()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            return
        self.cancel_login()
        super().closeEvent(event)
