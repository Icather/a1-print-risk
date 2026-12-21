"""Single-instance Windows application. The native UI calls the same API as the web UI."""

import argparse
import base64
import json
import os
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QLibraryInfo,
    QObject,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    QTranslator,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QWidget,
)

from . import calibration, dashboard, desktop, layer_stats, manual_slice, privacy, updates
from .annotation_ui import Review, overlay
from .annotations import ISSUES, stroke_key
from .bambu_ui import Account
from .calibration_ui import CalibrationDialog
from .camera_ui import Cameras
from .contributions import FINISHED, MAX_BYTES, canonical, init, validate
from .desktop_ui import STYLE, Form, artwork, button, card, label, layout
from .fleet_ui import manage
from .forecast import forecast
from .github_ui import GitHubDialog
from .layer_ui import LayerHistory
from .prediction_ui import Prediction
from .replay_ui import Replay, clip_for_row
from .store import open_store
from .video_cleanup_ui import clean_videos

NAME = "a1炸单检测套件"
LABELS = {
    "visibly_complete": "外观完成",
    "visible_failure": "炸单",
    "unknown": "无法判断",
}
STATES = {
    "printing": "打印中",
    "completed": "设备已完成",
    "failed": "设备报错",
    "aborted": "已终止",
    "cancelled": "已取消",
    "interrupted": "终态缺失",
}


def default_root():
    if getattr(sys, "frozen", False):
        return updates.suite_home() / "运行数据"
    return Path("运行数据").resolve()


@contextmanager
def single_instance(root):
    """Share the library lock with older dashboard releases."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / "贡献中心.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                (root / "显示贡献中心").touch()
                yield False
                return
        yield True


def read_bundle(path):
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("文件超过 2 MiB")
    obj = json.loads(raw)
    validate(obj)
    return obj


def save_bundle(path, bundle):
    if path.suffix.lower() != ".a1data":
        raise ValueError("请选择 .a1data 文件名")
    # Never overwrite another export, the library database or a program file.
    with path.open("xb") as f:
        f.write(canonical(bundle))


def local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m/%d  %H:%M")
    except (TypeError, ValueError):
        return "时间待确认"


def description(row):
    mat = row["material"] or "材料未知"
    if isinstance(mat, list):
        mat = "/".join(map(str, mat))
    return f"{str(mat)[:22]}  ·  {row['layers'] or '—'} 层  ·  {row['grams'] or '—'} g"


def confirm(parent, text):
    return (
        QMessageBox.question(
            parent, NAME, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        == QMessageBox.Yes
    )


class Result(QObject):
    ready = Signal(object, object, str)


class Operation(QRunnable):
    """Use a separate SQLite connection per job and return to the main thread via Qt."""

    def __init__(self, root, action, params, callback, result):
        super().__init__()
        self.root, self.action, self.params = root, action, params
        self.callback, self.result = callback, result

    def run(self):
        try:
            if self.action == "upgrade_ui":
                target = updates.stage(
                    self.params["path"], updates.suite_home(), updates.version_of()
                )
                updates.launch_update(target, self.root)
                self.result.ready.emit(self.callback, True, "")
                return
            with open_store(self.root) as store:
                if self.action == "summary":
                    value = dashboard.api(store, "summary", {}, desktop_preview=True)
                elif self.action == "forecast":
                    value = forecast(store, self.params["path"])
                elif self.action == "frames":
                    value = clip_for_row(store, self.params)
                elif self.action == "layer_history":
                    value = layer_stats.history(store, self.params["id"])
                elif self.action == "calibration_limits":
                    dashboard.configure(store,
                        calibration_days=str(calibration.threshold(self.params["days"])),
                        calibration_jobs=str(calibration.threshold(self.params["jobs"])))
                    value = True
                elif self.action == "connect":
                    value = desktop.start(store.root, **self.params)
                elif self.action == "cloud":
                    value = desktop.start_cloud(store.root)
                elif self.action == "inspect_slice":
                    value = manual_slice.inspect(self.params["path"])
                elif self.action == "attach_slice":
                    value = manual_slice.attach(store, **self.params)
                else:
                    value = dashboard.api(store, self.action, self.params)
            self.result.ready.emit(self.callback, value, "")
        except Exception as exc:  # noqa: BLE001 - surface driver failures on the UI thread
            msg = (
                str(exc)[:260]
                if isinstance(exc, ValueError)
                else f"操作未完成，请检查设备或数据目录。{type(exc).__name__}"
            )
            self.result.ready.emit(self.callback, None, msg)


class Window(QMainWindow):
    def __init__(self, root):
        super().__init__()
        self.root, self.info, self.row = root, None, None
        self.frame_key, self.picture, self.filter = None, None, 0
        self.frames, self.active_pct = {}, None
        self.refreshing, self.busy, self.exiting = False, False, False
        self.result = Result(self)
        self.result.ready.connect(self.completed)
        self.cameras = Cameras(self)
        self.update_identity()
        self.setWindowIcon(QIcon(artwork(True)))
        self.setMinimumSize(840, 570)
        bounds = self.screen().availableGeometry()
        self.resize(min(1100, bounds.width() - 50), min(775, bounds.height() - 65))
        base = QWidget()
        base.setObjectName("base")
        self.setCentralWidget(base)
        root_box = layout(base, gap=0)
        top = card(root_box, "bar", horizontal=True, margin=13)
        top.setContentsMargins(24, 13, 24, 13)
        label(top, "").setPixmap(
            artwork(True).scaled(76, 76, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        label(top, NAME, "brand")
        self.review_tab = button(top, "结果标注", lambda: self.switch(False), "tab")
        self.predict_tab = button(top, "炸单预测", lambda: self.switch(True), "tab")
        for tab in (self.review_tab, self.predict_tab):
            tab.setCheckable(True)
        self.review_tab.setChecked(True)
        self.calibration_dialog = None
        self.calibration_btn = button(top, "校准助手", self.show_calibration, "tab")
        top.addStretch()
        self.record_btn = button(top, "记录已关", self.toggle_recording, "tab")
        self.record_btn.setCheckable(True)
        self.record_btn.setToolTip(
            "仅控制当前设备。关闭时停止记录、切片监听和后续自动同步，不影响打印。"
        )
        button(top, "拓竹账号", lambda: Account(self).exec(), "link")
        button(top, "多机管理", self.show_fleet)
        button(top, "释放空间", self.clean_recordings, "good").setToolTip(
            "管理所有设备的本地录像，选择并确认后才会删除"
        )
        button(top, "GitHub 贡献", self.github, "primary")
        body = layout(gap=12)
        body.setContentsMargins(24, 15, 24, 10)
        root_box.addLayout(body, 1)
        self.warning = label(body, "", "warn", True)
        self.warning.hide()
        self.pages = QStackedWidget()
        body.addWidget(self.pages, 1)
        self.welcome()
        self.workspace()
        self.prediction = Prediction(self)
        self.pages.addWidget(self.prediction)
        bottom = layout(horizontal=True)
        body.addLayout(bottom)
        self.status = label(bottom, "正在打开样本库…", "muted", stretch=1)
        self.sync = label(bottom, "", "muted")
        self.stream_btn = button(bottom, "开启串流", self.toggle_stream, "link")
        self.stream_btn.hide()
        self.cameras.changed.connect(self.update_stream_button)
        self.upgrade = button(bottom, "独立升级", self.upgrade_dialog, "link")
        self.upgrade.setToolTip("只升级界面，进行中的采集与录像归档不受影响")
        self.connect_btn = button(bottom, "连接打印机", self.pair, "link")
        button(bottom, "接收库", self.pool, "link")
        button(bottom, "同步设置", self.settings, "link")
        button(bottom, "打开数据目录", self.open_root, "link").setToolTip(
            str(self.root)
        )
        self.make_tray()
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.poll_reopen)
        self.poll.start(700)
        self.ticker = QTimer(self)
        self.ticker.timeout.connect(self.refresh)
        self.ticker.start(15000)
        base.setEnabled(False)
        self.refresh()

    def update_identity(self):
        self.alias = desktop.profile_alias(self.root)
        self.setWindowTitle(
            f"{NAME}  ·  便携版  {updates.version_of()}  ·  " + (self.alias or desktop.profile_host(self.root) or "主库")
        )
        if self.info:
            rec = self.info["recorder"]
            running = rec["running"]
            name = self.alias or rec["host"] or "当前设备"
            self.tray_record.setText(
                ("停止记录" if running else "开启记录") + " · " + name.replace("&", "&&")
            )
            self.tray.setToolTip(self.windowTitle() + " · " + self.record_btn.text())
            short = name if len(name) <= 15 else name[:14] + "…"
            self.connect_btn.setText(
                short.replace("&", "&&") if running or rec.get("cloud") else "连接打印机"
            )
            self.connect_btn.setToolTip(" · ".join(filter(None, (self.alias, rec.get("host")))))

    def update_stream_button(self):
        if self.info:
            self.cameras.update_button(
                self.stream_btn, self.root, self.info["recorder"]["running"], hide=True
            )

    def toggle_stream(self):
        if self.info:
            self.cameras.toggle(self, self.root, self.info["recorder"]["running"])

    def switch(self, predicting):
        self.review_tab.setChecked(not predicting)
        self.predict_tab.setChecked(predicting)
        self.pages.setCurrentIndex(2 if predicting else int(bool(self.info["records"])))
        if predicting:
            QTimer.singleShot(0, self.prediction.scale_preview)

    def welcome(self):
        page = QWidget()
        self.pages.addWidget(page)
        main = layout(page, gap=13)
        intro = card(main, horizontal=True, margin=28, stretch=3)
        left = layout(gap=12)
        intro.addLayout(left, 6)
        left.addStretch()
        self.step = label(left, "准备采集", "accent")
        self.head = label(left, "记录第一盘打印", "hero")
        self.tip = label(
            left,
            "可用局域网或拓竹账号接入 A1。录像可选，无录像时请本人核对实物并确认反馈准确。",
            "muted",
            True,
        )
        buttons = layout(horizontal=True)
        left.addLayout(buttons)
        self.start = button(buttons, "连接 A1", self.pair, "primary")
        button(buttons, "导入贡献包", self.import_file)
        buttons.addStretch()
        left.addStretch()
        art = label(intro, "", stretch=4)
        art.setAlignment(Qt.AlignCenter)
        art.setPixmap(
            artwork().scaled(540, 452, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        row = layout(horizontal=True, gap=13)
        main.addLayout(row)
        for title, desc in [
            ("01    本地采集", "归档切片与录像，保存在你的数据目录。"),
            ("02    看图复核", "查看五帧延时画面，确认成品外观或炸单原因。"),
            ("03    自选贡献", "单独授权加密训练表或原件，公开层只发汇总。"),
        ]:
            tile = card(row, margin=17, stretch=1)
            label(tile, title, "accent")
            label(tile, desc, "muted", True)

    def workspace(self):
        page = QWidget()
        self.pages.addWidget(page)
        main = layout(page, gap=12)
        intro = layout(horizontal=True)
        main.addLayout(intro)
        label(intro, "结果标注", "title")
        self.count = label(intro, "", "muted", stretch=1)
        button(intro, "私下交换", self.share, "primary")
        row = layout(horizontal=True, gap=14)
        main.addLayout(row, 1)
        left = card(row, margin=11)
        left.parentWidget().setFixedWidth(265)
        tabs = layout(horizontal=True, gap=3)
        left.addLayout(tabs)
        self.tabs = []
        for i, text in enumerate(["全部", "待复核", "可贡献"]):
            tab = button(tabs, text, lambda i=i: self.show_rows(i), "tab", 1)
            tab.setCheckable(True)
            self.tabs.append(tab)
        self.jobs = QListWidget()
        self.jobs.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.jobs.currentRowChanged.connect(self.select)
        left.addWidget(self.jobs, 1)
        button(left, "导入贡献包", self.import_file, "link")
        details = card(row, margin=15, stretch=1)
        top = layout(horizontal=True)
        details.addLayout(top)
        self.title = label(top, "", "brand", stretch=1)
        self.title.setMinimumWidth(0)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.attach_btn = button(top, "关联切片", self.choose_slice, "link")
        self.exclude = button(top, "排除此单", self.toggle_exclude)
        self.subtitle = label(details, "", "muted")
        self.photo = label(details, "", "image", stretch=1)
        self.photo.setAlignment(Qt.AlignCenter)
        self.photo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.photo.setMinimumHeight(95)
        self.capture_note = label(details, "", "accent", True)
        self.capture_note.setAlignment(Qt.AlignCenter)
        self.capture_note.hide()
        self.replay = Replay()
        self.replay.shown.connect(self.show_video_frame)
        details.addWidget(self.replay)
        thumbs = layout(horizontal=True, gap=6)
        details.addLayout(thumbs)
        self.thumbs = []
        for i in range(5):
            btn = button(thumbs, "", lambda i=i: self.show_frame(i), "preview", 1)
            btn.setCheckable(True)
            btn.setIconSize(QSize(88, 50))
            btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            btn.setToolTip(f"查看第 {i + 1} 帧")
            self.thumbs.append(btn)
        notes = layout(horizontal=True)
        details.addLayout(notes)
        self.verdict = label(notes, "", "accent", True, 1)
        self.history = button(notes, "逐层记录", self.show_history, "link")
        self.history.setToolTip("查看每层倍率、调速、温度、暂停记录，或导出本盘 CSV")
        self.annotate = button(notes, "标注区域与层数", self.edit_annotation, "link")
        actions = layout(horizontal=True)
        details.addLayout(actions)
        self.choices = {}
        for (key, text), style in zip(LABELS.items(), ["good", "danger", ""]):
            b = button(actions, text, lambda k=key: self.review(k), style, 1)
            b.setCheckable(True)
            self.choices[key] = b

    def make_tray(self):
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip(NAME)
        menu = QMenu(self)
        menu.addAction("显示套件", self.restore)
        self.tray_record = menu.addAction("开启本机记录", self.toggle_recording)
        self.tray_record.setEnabled(False)
        menu.addAction("打开数据目录", self.open_root)
        menu.addSeparator()
        menu.addAction("退出套件", self.exit_app)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.activate_tray)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def activate_tray(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.restore()

    def restore(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        top = QApplication.activeModalWidget() or self
        top.raise_()
        top.activateWindow()
        self.refresh()

    def poll_reopen(self):
        signal = self.root / "显示贡献中心"
        if signal.exists():
            signal.unlink(missing_ok=True)
            self.restore()

    def closeEvent(self, event):
        self.cameras.close_all()
        if self.exiting:
            self.tray.hide()
            event.accept()
            return
        event.ignore()
        active = self.info and (
            self.info["recorder"]["running"] or self.info["auto"] or self.info["model"]
        )
        if active and self.tray.isVisible():
            self.hide()
            self.tray.showMessage(
                NAME, "已收至托盘，后台任务继续运行。右键图标可退出。"
            )
        else:
            self.exit_app()

    def exit_app(self):
        if self.busy or QApplication.activeModalWidget():
            self.restore()
            return
        if (
            self.info
            and self.info["recorder"]["running"]
            and not confirm(
                self,
                "退出套件会暂停自动同步。设备采集将独立继续。\n\n若要移动便携目录，请先在主窗口停止设备采集。仍要退出吗？",
            )
        ):
            return
        self.exiting = True
        self.replay.reset()
        self.close()
        QApplication.quit()

    def open_root(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def upgrade_dialog(self):
        rec = (self.info or {}).get("recorder", {})
        home = updates.suite_home()
        current = updates.version_of()
        active = rec.get("recorder_version") or (
            "运行中" if rec.get("running") else "未运行"
        )
        frozen = getattr(sys, "frozen", False)
        dlg = Form(self, "独立升级  ·  只切换界面，不停录")
        dlg.setFixedWidth(560)
        label(dlg.body, f"桌面界面  {current}       独立采集器  {active}", "accent")
        dlg.note(
            "打印和录像归档期间也可以升级界面。当前采集器继续运行，新界面自动接回原样本库。请保留原程序目录，勿覆盖安装。"
        )
        label(dlg.body, "一　仅升级桌面界面", "brand")
        dlg.note(
            "从项目发布页下载可信的 Windows ZIP，无需解压。建议将同名 .sha256 校验文件一同下载。请继续使用原快捷方式。"
        )

        def install():
            path, _ = QFileDialog.getOpenFileName(
                dlg, "选择新版便携包", "", "便携版 ZIP (*.zip)"
            )
            if not path:
                return
            if not confirm(
                dlg,
                f"仅安装并切换桌面界面？\n\n{Path(path).name}\n\n请确认来自可信发布者。文件清单只校验完整性，不能验证发布者身份。后台记录将继续。",
            ):
                return
            dlg.accept()
            self.dispatch(
                "upgrade_ui",
                {"path": path},
                self.close_for_upgrade,
                "正在核对并安装新界面，后台采集不变…",
            )

        button(dlg.body, "选择新版 ZIP，仅升级界面", install, "primary").setEnabled(
            frozen
        )
        label(dlg.body, "二　采集器单独选择版本", "brand")
        try:
            planned = updates.version_of(updates.recorder_executable())
        except ValueError:
            planned = "待检查"
        dlg.note(
            f"下次启动采集器时使用 {planned}。此选择适用于这份便携版下的各台设备。已运行的进程不会热切换。请等空闲后再手动重启记录。"
        )

        def schedule():
            try:
                updates.select(home, updates.WORKER, Path(sys.executable))
            except (OSError, ValueError) as exc:
                QMessageBox.warning(dlg, NAME, str(exc))
                return
            QMessageBox.information(
                dlg, NAME, "已设置下次启动版本。当前运行的采集器未变更。"
            )
            dlg.accept()

        button(dlg.body, f"下次启动采集器时使用 {current}", schedule).setEnabled(
            frozen and current != planned
        )
        button(dlg.actions, "关闭", dlg.reject)
        dlg.exec()

    def close_for_upgrade(self, ready):
        if ready:
            self.exiting = True
            self.replay.reset()
            self.close()
            QApplication.quit()

    def dispatch(self, action, params, callback, wait=""):
        if wait:
            self.busy = True
            self.centralWidget().setEnabled(False)
            self.status.setText(wait)
        QThreadPool.globalInstance().start(
            Operation(self.root, action, params, (action, callback, wait), self.result)
        )

    @Slot(object, object, str)
    def completed(self, task, result, error):
        action, callback, wait = task
        if action == "summary":
            self.refreshing = False
        if wait:
            self.busy = False
            self.centralWidget().setEnabled(True)
            self.status.setText("本地处理  ·  原件需另行授权 · 录像留在本机")
        if error and action != "frames":
            self.warning.setText(error)
            self.warning.show()
            if wait:
                QMessageBox.warning(self, NAME, error)
            return
        if action == "frames":
            callback(result, error)
        else:
            callback(result)

    def refresh(self):
        if self.refreshing or self.busy or QApplication.activeModalWidget():
            return
        self.refreshing = True
        self.dispatch("summary", {}, self.render)

    def show_calibration(self):
        if self.calibration_dialog is None:
            dialog = CalibrationDialog(self, self.info["calibration"])
            self.calibration_dialog = dialog
            dialog.finished.connect(lambda *_: setattr(self, "calibration_dialog", None))
        self.calibration_dialog.show()
        self.calibration_dialog.raise_()
        self.calibration_dialog.activateWindow()

    def saved_limits(self, _):
        self.status.setText("复查提醒已保存在本机")
        self.refresh()

    def render(self, info):
        self.info = info
        cal = info["calibration"]
        self.calibration_btn.setText("校准助手 · 待复查" if cal["due"] else "校准助手")
        self.calibration_btn.setToolTip(
            "已达到自定复查条件" if cal["due"] else "查看校准历史、校准后首盘与复查提醒"
        )
        if self.calibration_dialog is not None:
            self.calibration_dialog.render(cal)
        if not self.busy:
            self.centralWidget().setEnabled(True)
            self.status.setText("本地处理  ·  原件需另行授权 · 录像留在本机")
        rec, records = info["recorder"], info["records"]
        running = rec["running"]
        interval = 4000 if running and rec.get("stage") in ("printing", "collecting") else 15000
        if self.ticker.interval() != interval:
            self.ticker.setInterval(interval)
        self.upgrade.setText("升级界面 · 不停录" if running else "独立升级")
        if running and rec.get("stage") == "printing" and not self.busy:
            parts = []
            if rec.get("layer") and rec.get("speed_pct"):
                parts.append(f"最近上报 第 {rec['layer']} 层 · 速度倍率 {rec['speed_pct']}%")
            if rec.get("camera_status"):
                parts.append(f"{rec['camera_status']}  ·  已保留 {rec['camera_frames']} 帧")
            if parts:
                self.status.setText("  ·  ".join(parts))
        stopping = running and rec.get("paused")
        self.record_btn.setChecked(running)
        self.record_btn.setText(
            "正在停止…" if stopping else "● 记录已开" if running else "○ 记录已关"
        )
        self.record_btn.setEnabled(not stopping)
        self.tray_record.setEnabled(not stopping)
        self.update_identity()
        self.update_stream_button()
        self.sync.setText(
            "自动同步已暂停"
            if rec.get("paused") and info["auto"]
            else "自动同步已开启"
            if info["auto"]
            else ""
        )
        if stopping:
            QTimer.singleShot(1000, self.refresh)
        self.warning.setText(info["error"] or rec["error"] or "")
        self.warning.setVisible(bool(self.warning.text()))
        if not self.predict_tab.isChecked():
            self.pages.setCurrentIndex(int(bool(records)))
        if not records:
            self.step.setText("设备采集中" if running else "准备采集")
            self.head.setText("等待第一盘记录" if running else "记录第一盘打印")
            self.tip.setText(
                "记录会自动出现在这里。无录像时请核对实物，缺少切片时可手动关联。"
                if running
                else "可用局域网或拓竹账号接入 A1。录像可选，无录像时请本人核对实物并确认反馈准确。"
            )
            self.start.setText(
                "查看采集状态"
                if running
                else "开启云端记录"
                if rec.get("cloud")
                else "连接 A1"
            )
            return
        n = sum(self.eligible(r) for r in records)
        self.count.setText(
            f"共 {len(records)} 盘   ·   已归档录像 {sum(r['video'] for r in records)} 段   ·   {n} 条人工复核可贡献"
        )
        self.show_rows(self.filter)

    @staticmethod
    def eligible(row):
        return row["review_group"] == "ready"

    def show_rows(self, index):
        self.filter = index
        for i, tab in enumerate(self.tabs):
            tab.setChecked(i == index)
        self.rows = [
            r
            for r in self.info["records"]
            if not index or r["review_group"] == ("pending" if index == 1 else "ready")
        ]
        selected = self.row and self.row["id"]
        pos = next((i for i, r in enumerate(self.rows) if r["id"] == selected), 0)
        self.jobs.blockSignals(True)
        self.jobs.clear()
        for row in self.rows:
            status = "已排除" if row["excluded"] else row["status"]
            if row["annotation"] and not row["excluded"]:
                status = "炸单" if row["label"] == "visible_failure" else "成品有瑕疵"
            if row.get("video_released"):
                status += " · 录像已清理"
            self.jobs.addItem(
                f"{local_time(row['day'])}    {status}\n{description(row)}"
            )
            self.jobs.item(self.jobs.count() - 1).setToolTip(description(row))
        self.jobs.setCurrentRow(pos)
        self.jobs.blockSignals(False)
        self.select(pos if self.rows else -1)

    def show_fleet(self):
        manage(self)
        self.refresh()

    def clean_recordings(self, parent=None):
        self.replay.reset()
        self.frame_key = None
        self.frames.clear()
        self.picture = None
        self.photo.clear()
        for thumb in self.thumbs:
            thumb.hide()
            thumb.setIcon(QIcon())
        clean_videos(self.root, parent or self)
        if parent is None:
            self.refresh()

    def show_history(self):
        if not self.row:
            return

        def show(rows):
            if not rows:
                QMessageBox.information(
                    self, NAME, "本盘还没有逐层记录。需要 0.8.6 或更新的采集器收到打印层号。"
                    "旧记录不能补算倍率，升级界面不会切换正在运行的采集器。"
                )
                return
            LayerHistory(self, rows).exec()

        self.dispatch("layer_history", {"id": self.row["id"]}, show, "正在读取逐层记录…")

    def select(self, index):
        self.row = r = self.rows[index] if index >= 0 else None
        capture = (r or {}).get("capture") or {}
        reviewable = bool(r and r["state"] in FINISHED and not capture.get("finalizing"))
        for key, btn in self.choices.items():
            btn.setChecked(bool(r and r["label"] == key))
            btn.setEnabled(reviewable)
        self.exclude.setEnabled(bool(r))
        self.attach_btn.setVisible(
            bool(r and r["state"] in FINISHED and not r["has_slice"])
        )
        self.annotate.setEnabled(reviewable)
        self.history.setEnabled(bool(r))
        self.exclude.setText("恢复贡献" if r and r["excluded"] else "排除此单")
        self.title.setText(description(r) if r else "此筛选下暂无记录")
        self.subtitle.setText(
            f"{local_time(r['day'])}  ·  盘号 {r['plate'] or '待确认'}  ·  {STATES.get(r['state'], r['state'])}"
            + ("  " + r["print_progress"] if r.get("print_progress") else "")
            if r
            else ""
        )
        verdict = ""
        if r:
            verdict = "已排除" if r["excluded"] else r["status"]
            if r["label"] in LABELS:
                verdict += "  ·  " + LABELS[r["label"]]
            note = r["annotation"]
            if note:
                issues = note["issues"]
                verdict = "炸单" if r["label"] == "visible_failure" else "成品有瑕疵"
                if issues:
                    verdict += (
                        "  ·  "
                        + (r.get("custom_issue") if issues[0] == "other" and r.get("custom_issue")
                           else ISSUES[issues[0]])
                        + (f" 等 {len(issues)} 项" if len(issues) > 1 else "")
                    )
                if note["layer"]:
                    verdict += f"  ·  第 {note['layer']} 层"
                if note["regions"]:
                    verdict += f"  ·  旧视频标记 {len({stroke_key(s) for s in note['regions']})} 帧"
                if r.get("model_strokes"):
                    verdict += f"  ·  三维标注 {r['model_strokes']} 笔"
                if r["excluded"]:
                    verdict = "已排除  ·  " + verdict
            elif r["reason"]:
                verdict += "  ·  " + ISSUES[r["reason"]]
        self.verdict.setText(verdict)
        key = (r["id"], r["version"]) if r else ()
        if capture:
            key += (capture["text"], capture.get("time"), bool(capture.get("jpeg")))
        if self.frame_key == key:
            return
        self.frame_key, self.picture, self.frames, self.active_pct = key, None, {}, None
        self.replay.reset()
        for b in self.thumbs:
            b.hide()
        self.photo.clear()
        self.capture_note.hide()
        self.capture_note.clear()
        if capture:
            pix = QPixmap()
            if capture.get("jpeg") and pix.loadFromData(capture["jpeg"], "JPG"):
                self.picture = pix
                self.scale_photo()
                self.capture_note.setText(capture["text"])
                self.capture_note.show()
            else:
                self.photo.setText(capture["text"])
            return
        if r and r.get("video_released"):
            self.photo.setText("本地录像已清理\n打印记录、切片和标注仍保留")
            return
        if r and r["state"] == "printing" and not r["video"]:
            self.photo.setText("本盘尚未归档 · 暂无跟拍状态")
            return
        if not r or not r["video"]:
            self.photo.setText(
                (
                    "无录像 · 已由本人确认反馈准确"
                    if r.get("confirmed_without_video")
                    else "无录像 · 请核对本盘实物再确认结果\n无法核实时请选择「无法判断」"
                )
                if r
                else "选择其他筛选条件查看打印记录"
            )
            return
        self.photo.setText("正在打开本地录像…")
        self.choices["visible_failure"].setEnabled(False)
        self.annotate.setEnabled(False)
        self.dispatch(
            "frames",
            {"id": r["id"], "version": r["version"]},
            lambda result, err: self.frames_ready(key, result, err),
        )

    def frames_ready(self, key, result, error):
        if key != self.frame_key:
            return
        self.frames = {}
        result = result or {}
        self.choices["visible_failure"].setEnabled(self.row["state"] in FINISHED)
        self.annotate.setEnabled(self.row["state"] in FINISHED)
        for pct, frame in zip(result.get("positions", []), result.get("frames", [])):
            pix = QPixmap()
            if pix.loadFromData(base64.b64decode(frame)):
                b = self.thumbs[len(self.frames)]
                regions = (self.row["annotation"] or {}).get("regions", [])
                b.setIcon(QIcon(overlay(pix, regions, pct)))
                b.setToolTip(f"录像 {pct}%")
                b.show()
                self.frames[pct] = pix
        if result.get("clip"):
            onset = self.row.get("onset_frame")
            regions = (self.row.get("annotation") or {}).get("regions", [])
            if onset is None:
                onset = next(
                    (s["frame_index"] for s in reversed(regions) if "frame_index" in s),
                    0,
                )
            try:
                self.replay.load(result["clip"], onset)
                return
            except (ValueError, OSError, RuntimeError, IndexError):
                self.replay.reset()
                error = "录像无法解码或帧索引不匹配。请核对本地文件。"
        if self.frames:
            last = next(
                (
                    stroke_key(s)
                    for s in reversed(regions)
                    if stroke_key(s) in self.frames
                ),
                max(self.frames),
            )
            self.show_frame(list(self.frames).index(last))
        else:
            self.frame_key = None
            self.photo.setText(error or "没有可用画面")

    def show_video_frame(self, pix, index):
        for b in self.thumbs:
            b.setChecked(False)
        self.active_pct = ("frame", index)
        regions = (self.row["annotation"] or {}).get("regions", [])
        self.picture = overlay(pix, regions, self.active_pct) if regions else pix
        self.scale_photo()

    def show_frame(self, index):
        self.replay.select_thumbnail(list(self.frames)[index])
        for i, b in enumerate(self.thumbs):
            b.setChecked(index == i)
        self.active_pct = list(self.frames)[index]
        regions = (self.row["annotation"] or {}).get("regions", [])
        self.picture = overlay(self.frames[self.active_pct], regions, self.active_pct)
        self.scale_photo()

    def scale_photo(self):
        if getattr(self, "picture", None):
            self.photo.setPixmap(
                self.picture.scaled(
                    self.photo.contentsRect().size(),
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )
            )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.scale_photo()

    def github(self):
        GitHubDialog(self, self.root, self.row["id"] if self.row else None).exec()

    def choose_slice(self):
        row = self.row
        path, _ = QFileDialog.getOpenFileName(
            self, "选择本盘实际使用的切片", "", "切片文件 (*.3mf *.gcode)"
        )
        if not path:
            return

        def picked(plates):
            options = {
                f"第 {n} 盘  ·  {item['features'].get('layer_count') or '—'} 层": n
                for n, item in plates.items()
            }
            title, ok = QInputDialog.getItem(
                self, "核对实际打印盘号", Path(path).name, list(options), 0, False
            )
            if not ok or not confirm(
                self,
                f"确认此文件的「{title}」就是所选记录实际打印的切片？将保存在本机并用于预测。",
            ):
                return
            plate = options[title]
            self.dispatch(
                "attach_slice",
                {
                    "path": path,
                    "plate": plate,
                    "toolpath": plates[plate]["gcode_sha256"],
                    "selected": row["id"],
                    "version": row["version"],
                },
                lambda _: self.refresh(),
                "正在关联切片…",
            )

        self.dispatch("inspect_slice", {"path": path}, picked, "正在检查切片…")

    def toggle_recording(self):
        if not self.info:
            return
        if self.root in self.cameras.windows:
            self.cameras.windows[self.root].close()
        running = self.info["recorder"]["running"]
        self.record_btn.setChecked(running)
        if running:
            try:
                privacy.pause(self.root)
            except OSError:
                QMessageBox.warning(
                    self,
                    NAME,
                    "无法写入停止标记，请检查数据目录权限，当前记录可能仍在运行。",
                )
                return
            self.record_btn.setText("正在停止…")
            self.record_btn.setEnabled(False)
            self.tray_record.setEnabled(False)
            self.stopping(None)
        elif not self.busy and not QApplication.activeModalWidget():
            self.restore()
            self.pair()

    def pair(self):
        rec = self.info["recorder"]
        if not rec["running"] and rec.get("cloud"):
            if confirm(
                self,
                f"开启 {rec['host']} 的状态记录？仅从现在开始订阅状态，不获取历史、切片或录像。已设置的自动同步将恢复。",
            ):
                self.dispatch(
                    "cloud", {}, lambda _: self.refresh(), "正在连接拓竹云端…"
                )
            return
        if not rec["running"] and desktop.profile_host(self.root).startswith("云端A1-"):
            Account(self).exec()
            return
        dlg = Form(self, "设备采集" if rec["running"] else "连接局域网 A1")
        if rec["running"]:
            status = dlg.note("")

            def refresh_status():
                live = desktop.state(self.root)
                stage = {
                    "printing": f"打印进度 {desktop.print_progress(live)}",
                    "ready": "等待下一单",
                    "collecting": "正在归档录像",
                    "pairing": "正在连接",
                }.get(live.get("stage"), "正在采集")
                status.setText(f"{rec['host']}    ·    {stage}")

            refresh_status()
            timer = QTimer(dlg)
            timer.timeout.connect(refresh_status)
            timer.start(4000)
            dlg.finished.connect(timer.stop)
            dlg.note(
                "关闭本机记录不会中止打印，不会删除历史。正在归档的附件可能不完整。"
            )
            if dlg.confirm("停止设备采集"):
                self.dispatch("stop", {}, self.stopping, "正在通知采集器停止…")
            return
        dlg.note(
            "直连需可信的打印机 CA 证书。可用厂商的 printer.cer，或让套件从 Studio 查找。访问码保存在此电脑的 Windows 凭据管理器。"
        )
        host = dlg.field("打印机局域网 IPv4 地址", rec["host"])
        host.setReadOnly(
            bool(
                desktop.profile_host(self.root) or desktop.state(self.root).get("host")
            )
        )
        if len(rec["choices"]) > 1:
            dlg.note("Studio 已连接的地址：" + "、".join(rec["choices"]))
        code = dlg.field("8 位局域网访问码（本机已配对可留空）", password=True)
        cert = dlg.field("打印机 CA 证书（验证后保存在本机）", rec["ca"])
        cert.setReadOnly(True)

        def choose():
            path, _ = QFileDialog.getOpenFileName(
                dlg, "选择打印机证书", "", "CA 证书 (*.cer *.crt *.pem)"
            )
            if path:
                cert.setText(path)

        button(dlg.body, "选择证书文件…", choose, "link")
        watch = dlg.toggle(
            "同时监听本机 Studio 切片，辅助匹配打印任务", rec.get("watch", True)
        )
        video = dlg.toggle(
            "直连相机被动抽帧，无法取帧时尝试归档 SD 卡录像",
            rec.get("video_enabled", True),
        )
        dlg.note(
            "换层和同层满 10 秒时保留新画面。仅在本机保存，不改变打印动作。关闭此项后不读取相机或 SD 卡录像。"
        )
        if rec.get("paused"):
            dlg.note("开启记录也会恢复已配置的自动同步和本机视觉任务。")
        if dlg.confirm("验证并开始采集"):
            self.dispatch(
                "connect",
                {
                    "host": host.text().strip(),
                    "code": code.text(),
                    "certificate": cert.text(),
                    "watch": watch.isChecked(),
                    "video": video.isChecked(),
                },
                lambda _: self.refresh(),
                "正在验证设备身份和实时状态，请稍候…",
            )
        code.clear()

    def stopping(self, _):
        self.status.setText("正在停止本机记录，不影响实际打印。请等待「记录已关」。")
        QTimer.singleShot(850, self.refresh)

    def change_row(self, action, **values):
        if (
            action == "review"
            and values.get("label") != "unknown"
            and not self.row["video"]
        ):
            row = self.row
            answer = LABELS[values["label"]]
            if not confirm(
                self,
                f"这盘没有录像。\n\n{local_time(row['day'])}  ·  {answer}\n我已亲自核对本盘实际打印结果，确认反馈及标注准确。\n\n确认保存吗？不确定时请选「无法判断」。",
            ):
                return
            if not self.row or (row["id"], row["version"]) != (
                self.row["id"],
                self.row["version"],
            ):
                QMessageBox.warning(self, NAME, "记录已更新，请重新核对。")
                return
            values["confirmed_without_video"] = True
        self.dispatch(
            action,
            {"id": self.row["id"], "version": self.row["version"], **values},
            lambda _: self.refresh(),
            "正在保存复核结果…",
        )

    def toggle_exclude(self):
        self.change_row("exclude", value=not self.row["excluded"])

    def edit_annotation(self, failed=None):
        current = self.row
        if not current:
            return
        if failed is None:
            failed = current["label"] != "visibly_complete"
        self.replay.pause()
        dlg = Review(
            self,
            current,
            self.frames,
            self.active_pct,
            failed,
            clip=self.replay.clip,
            index=self.replay.wanted or 0,
        )
        try:
            if dlg.exec() == QDialog.Accepted and dlg.values:
                if not self.row or (current["id"], current["version"]) != (
                    self.row["id"],
                    self.row["version"],
                ):
                    QMessageBox.warning(self, NAME, "记录已刷新，请重新选择后标注。")
                    return
                self.change_row("review", **dlg.values)
        finally:
            dlg.replay.reset()
            dlg.deleteLater()

    def review(self, label_key):
        self.choices[label_key].setChecked(self.row["label"] == label_key)
        if label_key == "visible_failure":
            self.edit_annotation(True)
            return
        if self.row["annotation"] and not confirm(
            self, "改判将清除当前问题、层数与三维标注。确认继续吗？"
        ):
            return
        self.change_row("review", label=label_key)

    def settings(self):
        info = self.info
        dlg = Form(self, "贡献与同步设置")
        dlg.note("接收方按公钥登记权限。同一公钥可关联本库的历次贡献。")
        key = dlg.field("本库公钥", info["key"])
        key.setReadOnly(True)
        button(
            dlg.body,
            "复制公钥",
            lambda: QApplication.clipboard().setText(info["key"]),
            "link",
        )
        url = dlg.field("接收端地址（仅远程 HTTPS 或本机回环）", info["auto"])
        model = dlg.field("本机 Ollama 视觉模型（留空关闭）", info["model"])
        auto = dlg.toggle("仅向指定接收端每分钟自动发送已复核样本、更正和撤回", bool(info["auto"]))
        vision = dlg.toggle("同时发送视觉模型候选标签", info["vision"])
        dlg.note(
            "首次同步包括已符合条件的历史样本。关闭同步不会撤回已送达的数据。排除记录并再次提交可以撤回。"
        )
        if info["last_sync"]:
            dlg.note("上次收到回执  " + local_time(info["last_sync"]))
        if dlg.confirm("保存设置"):
            dest = url.text().strip()
            params = {
                "url": dest,
                "enabled": auto.isChecked(),
                "model": model.text().strip(),
                "vision": vision.isChecked(),
            }
            if params["enabled"] and not confirm(
                self, f"确认将符合条件的历史和后续样本自动发送至 {dest}？"
            ):
                return
            self.dispatch("auto", params, lambda _: self.refresh(), "正在保存设置…")

    def share(self):
        dlg = Form(self, "私下交换逐盘明文数据")
        dlg.note(
            "仅交给可信接收方，请勿公开。分享筛选后的参数、结果、失败原因、签名公钥和分组摘要。文件名、打印机地址、切片原件和录像留在本机。"
        )
        single = dlg.toggle("只处理当前选中记录", False)
        single.setEnabled(bool(self.row))
        vision = dlg.toggle("包含视觉模型候选，供单独评估")
        url = dlg.field("接收端地址（留空则保存离线包）")
        if self.info["auto"]:
            button(
                dlg.body,
                "填入同步设置中的地址",
                lambda: url.setText(self.info["auto"]),
                "link",
            )
        dlg.note("默认处理全库，含撤回请求。生成离线包后需自行交给维护者。")
        if dlg.confirm("预览字段"):
            params = {
                "url": url.text().strip(),
                "vision": vision.isChecked(),
                "ids": [self.row["id"]] if single.isChecked() and self.row else None,
            }
            self.dispatch(
                "preview",
                params,
                lambda result: self.preview(params, result["bundle"]),
                "正在准备贡献包…",
            )

    def preview(self, params, bundle):
        if not bundle:
            QMessageBox.information(
                self, NAME, "暂无可提交的变更。请先复核实打结果，并确认已匹配切片。"
            )
            return
        dest = params["url"]
        dlg = Form(self, "确认贡献内容")
        count = sum(r["data"] is None for r in bundle["records"])
        dlg.note(
            f"样本 {len(bundle['records']) - count} 条   ·   撤回 {count} 条   ·   {dest or '仅保存到本机'}"
        )
        dlg.preview(json.dumps(bundle, ensure_ascii=False, indent=2))
        if not dlg.confirm("确认发送" if dest else "保存贡献包"):
            return
        params["signature"] = bundle["signature"]
        if dest:
            self.dispatch("send", params, self.sent, "正在发送并校验回执…")
        else:
            name = self.root / datetime.now().strftime("A1贡献_%Y%m%d_%H%M%S.a1data")
            path, _ = QFileDialog.getSaveFileName(
                self, "保存贡献包", str(name), "贡献包 (*.a1data)"
            )
            if path:
                self.dispatch(
                    "download",
                    params,
                    lambda r: self.saved(Path(path), r["bundle"]),
                    "正在核对样本版本…",
                )

    def sent(self, result):
        QMessageBox.information(
            self, NAME, "发送成功，回执已校验。\n" + result["receipt"][:16]
        )
        self.refresh()

    def saved(self, path, bundle):
        try:
            save_bundle(path, bundle)
        except FileExistsError:
            QMessageBox.warning(self, NAME, "同名文件已存在，请另选文件名。")
        except (ValueError, OSError):
            QMessageBox.warning(
                self, NAME, "无法保存，请检查目录权限和 .a1data 扩展名。"
            )
        else:
            QMessageBox.information(self, NAME, f"贡献包已保存，未上传。\n{path}")

    def import_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入贡献包", str(self.root), "贡献包 (*.a1data)"
        )
        if not path:
            return
        try:
            bundle = read_bundle(Path(path))
        except (ValueError, TypeError, OSError, OverflowError, RecursionError):
            QMessageBox.warning(
                self, NAME, "文件不可读、超过 2 MiB，或未通过字段和签名校验。"
            )
            return
        dlg = Form(self, "导入本机接收库")
        dlg.note(
            f"签名已验证，共 {len(bundle['records'])} 条。请确认信任此来源，导入时会应用更正与撤回。"
        )
        dlg.note("公钥    " + bundle["author"])
        if dlg.confirm("确认导入"):
            self.dispatch("import", {"bundle": bundle}, self.imported, "正在导入…")

    def imported(self, r):
        QMessageBox.information(
            self,
            NAME,
            f"新增 {r['added']}   ·   更新 {r['updated']}   ·   撤回 {r['withdrawn']}   ·   跳过 {r['skipped']}",
        )
        self.refresh()

    def pool(self):
        self.dispatch("pool", {}, self.pool_dialog, "正在统计接收库…")

    def pool_dialog(self, result):
        dlg = Form(self, "接收库")
        label(
            dlg.body,
            f"已复核 {result['reviewed']} 条   ·   炸单 {result['failures']} 条",
            "accent",
        )
        dlg.note(
            f"有效贡献 {result['active']} 条，视觉候选 {result['vision']} 条，重复或冲突的人工记录 {result['held']} 条。"
        )
        metrics = result["metrics"]
        score = (
            f"留组 Brier 分数 {metrics['group_balanced_brier']:.3f}，常数基线 {metrics['constant_group_balanced_brier']:.3f}"
            if metrics["status"] == "evaluated"
            else "独立样本不足，暂缓评分"
        )
        dlg.note(f"独立刀路 {metrics['toolpath_groups']} 组。{score}")
        vision = dlg.toggle("导出时包含视觉候选")
        dlg.note("导出会更新数据目录内的同名 JSONL 文件。")
        button(dlg.body, "导入贡献包", lambda: dlg.done(2))
        button(dlg.actions, "导出训练集", dlg.accept, "primary")
        action = dlg.exec()
        if action == 2:
            self.import_file()
        elif action == QDialog.Accepted:
            self.dispatch(
                "export-pool",
                {"vision": vision.isChecked()},
                lambda r: QMessageBox.information(
                    self, NAME, f"已导出 {r['samples']} 条\n{r['file']}"
                ),
                "正在导出…",
            )


def main():
    parser = argparse.ArgumentParser(description=NAME)
    parser.add_argument("--data", type=Path, default=default_root())
    parser.add_argument("--clean-videos", action="store_true", help="仅打开本地录像清理窗口")
    parser.add_argument("--wait-ui", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.data.resolve()
    frozen = getattr(sys, "frozen", False)
    home = updates.suite_home()
    exe = Path(sys.executable).resolve()
    if frozen and not args.clean_videos and not args.wait_ui and exe.parent == home:
        try:
            target = updates.selected(home, updates.UI)
            if target != exe:
                updates.start_interface(target, root)
                return
        except (OSError, ValueError):
            pass  # The original portable program remains usable if the update was moved.
    if os.name == "nt":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "Icather.A1PrintRisk.Portable"
        )
    app = QApplication([sys.argv[0]])
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setApplicationName(NAME)
    translator = QTranslator(app)
    if translator.load(
        "qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.TranslationsPath)
    ):
        app.installTranslator(translator)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    app.setQuitOnLastWindowClosed(False)
    if args.clean_videos:
        clean_videos(root)
        return
    try:
        if frozen and args.wait_ui:
            updates.handoff(args.wait_ui, home, exe)
        with single_instance(root) as primary:
            if not primary:
                return
            with open_store(root) as store:
                init(store)
            window = Window(root)
            window.show()
            if frozen and args.wait_ui:
                updates.select(home, updates.UI, exe)
            for worker in (dashboard.automatic, dashboard.automatic_vision):
                threading.Thread(target=worker, args=(root,), daemon=True).start()
            app.exec()
            QThreadPool.globalInstance().waitForDone()
    except Exception as exc:  # noqa: BLE001 - a windowed process has no console for startup errors
        QMessageBox.critical(
            None,
            NAME,
            f"无法打开套件。请完整解压到有写入权限的本地目录，并检查数据目录。\n{root}\n{type(exc).__name__}: {str(exc)[:180]}",
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
