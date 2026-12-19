"""Native GitHub sign-in, previewed public contributions and encrypted originals."""

import json
import re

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
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QMessageBox,
    QPlainTextEdit,
)

from . import github, originals
from .desktop_ui import button, label, layout
from .store import open_store


class GitHubDialog(QDialog):
    finished_job = Signal(object, object, str)

    def __init__(self, parent, root, selected=None):
        super().__init__(parent)
        self.root = root
        self.identity = self.bundle = self.process = None
        self.original_mode = False
        self.original_plan = None
        self.original_link = ""
        self.busy = False
        self.finished_job.connect(self.done_job)
        self.finished.connect(self.deleteLater)
        self.setWindowTitle("GitHub 贡献  ·  a1炸单检测套件")
        self.resize(740, min(695, self.screen().availableGeometry().height() - 65))
        box = layout(self, gap=9, margin=20)
        row = layout(horizontal=True)
        box.addLayout(row)
        self.user = label(row, "登录 GitHub", "brand", stretch=1)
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
        self.title = label(row, "公开数据预览", "accent")
        self.originals_button = button(row, "加密上传原件", self.toggle_originals)
        self.originals_button.setAutoDefault(False)
        row.addStretch()
        self.scope = QComboBox()
        if selected:
            self.scope.addItem("当前选中的一盘", selected)
        self.scope.addItem("本机此库全部待提交记录", None)
        row.addWidget(self.scope)
        self.reload = button(row, "刷新", self.refresh, "link")
        self.summary = label(box, "", "muted", True)
        self.viewer = QPlainTextEdit()
        self.viewer.setReadOnly(True)
        self.viewer.setPlaceholderText("先完成结果标注。也可直接复制 AI 指令模板，无需登录。")
        box.addWidget(self.viewer, 1)
        self.public_target = label(
            box,
            "目标  ·  Icather/a1-print-risk   /   main     ·     只提交上方签名 JSON，不上传原始切片、录像或凭据。",
            "muted",
            True,
        )
        self.public_warning = label(
            box,
            "公开分支和 PR 会关联账号、签名公钥及摘要。撤回只能从后续训练集中排除，历史仍可见。复制给 AI 也会分享预览中的数据。",
            "warn",
            True,
        )
        self.consent = QCheckBox("我有权公开这批数据，同意用于项目研究和训练")
        box.addWidget(self.consent)
        self.original_contents = label(
            box,
            "原始切片内可能含其他盘的模型、工程设置、个人信息及缩略图。"
            "还会提供关联 STL、打印时间、逐层记录、手填标注原文和三维笔迹。排除录像及独立相机画面。",
            "muted",
            True,
        )
        self.original_rights = QCheckBox("我有权提供上述全部原件，同意项目维护者用于研究及训练")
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
        self.notice = label(box, "可通过 GitHub 提交，或复制指令交给 AI 代办。", "accent", True)
        row = layout(horizontal=True)
        box.addLayout(row)
        self.last = button(row, "上次提交", self.open_last, "link")
        self.files = button(row, "查看附件", self.open_files, "link")
        self.files.hide()
        row.addStretch()
        self.copy = button(row, "复制 AI 代提交指令", self.copy_prompt)
        self.send = button(row, "一键创建 PR", self.publish, "primary")
        self.original_last = button(row, "查看原件 PR", self.open_original_last, "link")
        self.original_send = button(row, "确认并加密上传", self.publish_originals, "primary")
        for b in (self.copy, self.send, self.signin, self.original_last, self.original_send):
            b.setAutoDefault(False)
        self.consent.toggled.connect(self.controls)
        self.original_rights.toggled.connect(self.controls)
        self.original_permission.toggled.connect(self.controls)
        self.scope.currentIndexChanged.connect(self.refresh)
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
        for widget in (self.signin, self.signout, self.reload, self.scope, self.originals_button):
            widget.setEnabled(ready)
        self.consent.setEnabled(bool(self.bundle) and not self.busy)
        self.send.setEnabled(
            bool(ready and not self.original_mode and self.identity and self.bundle and self.consent.isChecked())
        )
        self.copy.setEnabled(not self.busy)
        self.last.setVisible(not self.original_mode and bool(self.link))
        original_ready = bool(ready and self.original_mode and self.identity and self.original_plan)
        self.original_rights.setEnabled(original_ready)
        self.original_permission.setEnabled(original_ready)
        self.original_send.setEnabled(
            original_ready and self.original_rights.isChecked() and self.original_permission.isChecked()
        )
        self.original_last.setVisible(self.original_mode and bool(self.original_link))
        for widget in (self.public_target, self.public_warning, self.consent, self.copy, self.send):
            widget.setVisible(not self.original_mode)
        for widget in (
            self.original_contents,
            self.original_rights,
            self.original_warning,
            self.original_permission,
            self.original_send,
        ):
            widget.setVisible(self.original_mode)

    def refresh(self):
        if self.original_mode:
            self.refresh_originals()
            return
        self.consent.setChecked(False)
        self.files.hide()
        self.link = ""
        self.bundle = None
        self.viewer.clear()
        try:
            with open_store(self.root) as store:
                self.bundle = github.preview(store, self.scope.currentData())
                row = store.db.execute(
                    "SELECT value FROM preferences WHERE name='last_github_pr'"
                ).fetchone()
                if row and row[0].startswith(
                    (github.WEB + "/pull/", github.WEB + "/blob/main/dataset/contributions/")
                ):
                    self.link = row[0]
            if self.bundle:
                rows = self.bundle["records"]
                withdrawn = sum(r["data"] is None for r in rows)
                detailed = sum("annotation" in (r["data"] or {}) for r in rows)
                self.summary.setText(
                    f"本批人工复核 {len(rows) - withdrawn} 条（含详细标注 {detailed} 条） · 撤回 {withdrawn} 条 · 最多 500 条 / 2 MiB"
                )
                self.viewer.setPlainText(
                    json.dumps(self.bundle, ensure_ascii=False, indent=2, sort_keys=True)
                )
            else:
                self.summary.setText(
                    "该范围没有待提交记录。仅接收已复核、有切片且未排除的样本，或已提交记录的撤回。"
                )
        except Exception:  # noqa: BLE001 - never show raw data or driver errors in a public preview
            self.summary.setText("预览失败，请检查本机记录并刷新。")
        self.controls()

    def reset_original_consent(self):
        self.original_rights.setChecked(False)
        self.original_permission.setChecked(False)

    def toggle_originals(self):
        if self.busy or self.process is not None:
            return
        self.original_mode = not self.original_mode
        self.consent.setChecked(False)
        self.reset_original_consent()
        self.original_plan = None
        self.files.hide()
        self.title.setText("原件加密预览" if self.original_mode else "公开数据预览")
        self.originals_button.setText("返回公开数据贡献" if self.original_mode else "加密上传原件")
        self.scope.setItemText(
            self.scope.count() - 1,
            "本机此库全部已结束未排除记录" if self.original_mode else "本机此库全部待提交记录",
        )
        self.viewer.setPlaceholderText(
            "请刷新以生成本机原件预览。" if self.original_mode else "先完成结果标注。也可直接复制 AI 指令模板，无需登录。"
        )
        if self.original_mode:
            area = self.screen().availableGeometry()
            self.resize(min(max(self.width(), 850), area.width() - 50), min(790, area.height() - 65))
        else:
            self.notice.setText("可通过 GitHub 提交，或复制指令交给 AI 代办。")
        self.refresh()

    def refresh_originals(self):
        if self.busy or self.process is not None:
            return
        self.reset_original_consent()
        self.original_plan = None
        self.original_link = ""
        self.summary.setText("请核对本批每盘文件、缺失项、大小及指纹。")
        self.viewer.clear()
        selected = self.scope.currentData()

        def preview():
            with open_store(self.root) as store:
                return originals.preview(store, selected)

        self.job(preview, self.previewed_originals, "正在本机读取原件并计算指纹…")

    def previewed_originals(self, plan):
        self.original_plan = plan
        self.show_original_preview()
        self.notice.setText("请登录 GitHub 后逐项确认。" if not self.identity else "请核对本批范围并逐项确认。")

    def show_original_preview(self):
        if self.original_plan:
            account = "@" + self.identity[0] if self.identity else "尚未登录"
            self.viewer.setPlainText(
                f"GitHub 账号：{account}\n备份范围：{self.scope.currentText()}\n\n"
                + self.original_plan.summary
            )

    def publish_originals(self):
        if not self.original_send.isEnabled():
            return
        selected = self.scope.currentData()
        plan, identity = self.original_plan, self.identity
        self.reset_original_consent()

        def send():
            with open_store(self.root) as store:
                return originals.publish(store, selected, plan, identity, consent=True)

        self.job(send, self.submitted_originals, "正在复核本批原件、加密并创建独立 PR，请等待…")

    def submitted_originals(self, link):
        self.original_link = link
        self.notice.setText("已创建或找到本批加密原件 PR，点击「查看原件 PR」查看。")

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
        if error:
            self.notice.setText(error)
            self.consent.setChecked(False)
            self.reset_original_consent()
            if self.original_mode and self.original_plan is None:
                self.summary.setText("暂无可确认的原件预览，请刷新重试。")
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
        self.notice.setText("账号已核对，请确认本次公开范围。")
        self.consent.setChecked(False)
        self.reset_original_consent()
        if self.original_mode:
            self.show_original_preview()
            self.notice.setText("账号已核对，请确认本批原件。")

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
        self.consent.setChecked(False)
        self.reset_original_consent()
        if self.original_mode:
            self.show_original_preview()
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
            self.notice.setText(
                "授权未完成，请检查网络后重试。"
                if self.original_mode
                else "授权未完成，请检查网络后重试。也可直接复制 AI 指令。"
            )
            self.controls()
        else:
            self.job(github.account, self.connected, "正在确认登录账号…")

    def cancel_login(self):
        if self.process:
            self.process.kill()
            self.process.waitForFinished(1500)
            self.notice.setText("已取消本次授权。")

    def copy_prompt(self):
        if self.bundle and not self.consent.isChecked():
            self.notice.setText("请先勾选同意公开。指令将包含本批签名数据或附件摘要。")
            return
        try:
            if self.bundle:
                with open_store(self.root) as store:
                    if github.preview(store, self.scope.currentData()) != self.bundle:
                        self.refresh()
                        self.notice.setText("记录有变化，请重新确认。")
                        return
                path, data = github.encode(self.bundle)
                if len(data) > 24000:
                    folder = self.root / "公开贡献暂存"
                    folder.mkdir(exist_ok=True)
                    dest = folder / (path.split("/")[-1][:-5] + ".a1data")
                    if not dest.exists():
                        with dest.open("xb") as f:
                            f.write(data)
                    if dest.read_bytes() != data:
                        raise ValueError("附件不一致")
                    self.files.show()
            QApplication.clipboard().setText(github.instructions(self.bundle))
        except (ValueError, OSError):
            self.notice.setText("复制失败。请检查暂存目录和样本。")
            return
        self.notice.setText(
            "已复制，请将「查看附件」中的对应文件一起提供给 AI。"
            if not self.files.isHidden()
            else ("已复制指令和签名数据，尚未提交。" if self.bundle else "已复制模板，未包含任何记录。")
        )

    def open_last(self):
        if self.link:
            QDesktopServices.openUrl(QUrl(self.link))

    def open_files(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root / "公开贡献暂存")))

    def publish(self):
        if not self.send.isEnabled():
            return
        selected = self.scope.currentData()
        bundle, identity = self.bundle, self.identity

        def send():
            with open_store(self.root) as store:
                return github.publish(store, selected, bundle, identity)

        self.job(send, self.submitted, "正在核对账号、准备分支并提交，失败后可重试本批次…")

    def submitted(self, link):
        self.refresh()
        self.link = link
        self.notice.setText(
            "已在主库找到此文件。"
            if "/blob/main/" in link
            else "已找到或创建 PR #" + link.rsplit("/", 1)[1] + "，等待审核。点「上次提交」查看。"
        )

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
