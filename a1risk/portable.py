"""Single-instance Windows application. The native UI calls the same API as the web UI."""

import argparse
import base64
import os
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QLibraryInfo,
    QEvent,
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
from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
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
    QSystemTrayIcon,
    QWidget,
)

from . import calibration, dashboard, desktop, layer_stats, manual_slice, privacy, recorder_recovery, updates
from .annotation_ui import Review, overlay
from .annotations import ISSUES, annotation_entries, stroke_key
from .bambu_ui import Account
from .calibration_ui import CalibrationDialog
from .camera_ui import Cameras
from .contributions import FINISHED, init
from .desktop_ui import Form, apply_theme, artwork, button, card, label, layout
from .fleet_ui import PrinterBar, manage
from .fleet_recorders import Recorders
from .forecast import forecast
from .github_ui import GitHubDialog
from .layer_ui import LayerHistory
from .prediction_ui import Prediction
from .plugin_ui import Extensions
from .workspace_ui import SideRail, WorkspaceStack, WorkspaceBody
from . import motion, preferences, quick_switch
from .preferences_ui import FrameMeter, SettingsPage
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
def single_instance(root, *, notify=True):
    """Share the library lock with older dashboard releases."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / "贡献中心.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                if notify:
                    (root / "显示贡献中心").touch()
                yield False
                return
        yield True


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
            if self.action == "switch_printer":
                # The device list may have changed since the user expanded it.
                if self.root not in desktop.profiles(self.params["app_root"]) or not self.root.is_dir():
                    raise ValueError("设备列表已变化，请重新选择打印机。")
            with open_store(self.root) as store:
                if self.action == "switch_printer":
                    init(store)
                if self.action in ("summary", "switch_printer"):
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
                elif self.action == "find_address":
                    value = desktop.find_address(store.root)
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
            if recorder_recovery.storage_full(exc):
                msg = "数据库或磁盘已满。请先释放数据盘空间，再重试。"
            self.result.ready.emit(self.callback, None, msg)


class Window(QMainWindow):
    def __init__(self, root, *, review_profile=None):
        super().__init__()
        # The process lock, IPC endpoint and update handoff stay at the launch path.
        self.app_root = root
        self.profile_epoch = 0
        self.review_positions = {}
        self.vision_roots = {root}
        self.switching_printer = None
        self.root, self.info, self.row = review_profile or root, None, None
        self.frame_key, self.picture, self.filter = None, None, 0
        self.frames, self.active_pct = {}, None
        self.refreshing, self.busy, self.exiting = False, False, False
        self.result = Result(self)
        self.result.ready.connect(self.completed)
        self.cameras = Cameras(self)
        self.all_printers = self.in_settings = False
        self.settings_page = self._settings_draft = None
        self.settings_idle = QTimer(self)
        self.settings_idle.setSingleShot(True)
        self.settings_idle.timeout.connect(self.warm_settings)
        self.prefs = preferences.load()
        self.configure_motion()
        self.update_identity()
        self.setWindowIcon(QIcon(artwork(True)))
        self.setMinimumSize(840, 570)
        bounds = self.screen().availableGeometry()
        self.resize(min(1270, bounds.width() - 50), min(830, bounds.height() - 65))
        base = QWidget()
        base.setObjectName("base")
        self.setCentralWidget(base)
        root_box = layout(base, gap=0)
        top = card(root_box, "bar", horizontal=True, margin=13)
        top.setContentsMargins(18, 9, 18, 9)
        label(top, "").setPixmap(
            artwork(True).scaled(60, 60, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        label(top, NAME, "brand")
        version = updates.version_of()
        self.build_tag = label(top, "v" + version if version[:1].isdigit() else version, "build")
        self.build_tag.setFixedHeight(22)
        self.build_tag.setToolTip("当前桌面版本")
        self.build_tag.setVisible(self.width() >= 1030)
        self.rail = SideRail()
        self.review_tab = self.rail.add("结果标注", "check", lambda: self.switch(False))
        self.predict_tab = self.rail.add("炸单预测", "chart", lambda: self.switch(True))
        self.review_tab.setChecked(True)
        self.calibration_dialog = None
        self.calibration_btn = self.rail.add("校准助手", "tune", self.show_calibration, page=False)
        self.rail.add("AI 接口", "grid", self.show_ai, page=False)
        self.rail.finish()
        self.rail.settings.clicked.connect(self.open_settings)
        self.rail.manual = self.rail_value(self.prefs.rail)
        self.rail.collapse.clicked.connect(self.save_rail)
        self.settings_shortcut = QShortcut(QKeySequence("Ctrl+,"), self)
        self.settings_shortcut.activated.connect(self.open_settings)
        self.settings_shortcut.setAutoRepeat(False)
        self.settings_back = QShortcut(QKeySequence("Esc"), self)
        self.settings_back.activated.connect(self.back_from_settings)
        self.settings_back.setEnabled(False)
        self.settings_search = QShortcut(QKeySequence("Ctrl+F"), self)
        self.settings_search.activated.connect(lambda: self.settings_page.search())
        self.settings_search.setEnabled(False)
        self.rail.adapt(self.width())
        top.addStretch()
        quick_switch.attach(self, top)
        self.jump_button.setVisible(self.width() >= 1090)
        top.addStretch()
        self.farm_banner = label(top, "全部设备  ·  共用一个队列", "scope")
        self.farm_banner.hide()
        self.record_btn = button(top, "记录已关", self.toggle_recording, "tab")
        self.record_btn.setCheckable(True)
        self.record_btn.setToolTip(
            "仅控制当前设备。关闭时停止记录、切片监听和本机视觉任务，不影响打印。"
        )
        self.account_btn = button(top, "拓竹账号", lambda: Account(self).exec(), "link")
        self.cleanup_btn = button(top, "释放空间", self.clean_recordings, "good")
        keep_space = self.cleanup_btn.sizePolicy()
        keep_space.setRetainSizeWhenHidden(True)
        self.cleanup_btn.setSizePolicy(keep_space)
        self.cleanup_btn.setToolTip(
            "管理所有设备的本地录像，选择并确认后才会删除"
        )
        self.contribute_btn = button(top, "GitHub 贡献", self.github, "good")
        work = layout(horizontal=True, gap=0)
        root_box.addLayout(work, 1)
        work.addWidget(self.rail)
        self.body = WorkspaceBody(self.rail)
        body = layout(self.body.client, gap=10)
        body.setContentsMargins(18, 14, 18, 8)
        work.addWidget(self.body, 1)
        self.device_notice = QWidget()
        body.addWidget(self.device_notice)
        notice_box = layout(self.device_notice)
        self.warning = label(notice_box, "", "warn", True)
        self.warning.hide()
        self.recovery_box = QWidget()
        notice_box.addWidget(self.recovery_box)
        notice = layout(self.recovery_box, gap=4)
        actions = layout(horizontal=True)
        notice.addLayout(actions)
        self.resume_btn = button(actions, "启动采集器", self.start_recorder, "primary")
        self.find_btn = button(actions, "查找新地址", self.find_printer)
        self.recorder_note = label(actions, "", "accent", stretch=1)
        self.reason = label(notice, "", "muted", True)
        self.recovery_box.hide()
        self.start_error = ""
        self.pages = WorkspaceStack()
        body.addWidget(self.pages, 1)
        self.welcome()
        self.workspace()
        self.prediction = Prediction(self)
        self.pages.addWidget(self.prediction)
        bottom = layout(horizontal=True)
        body.addLayout(bottom)
        self.status = label(bottom, "正在打开样本库…", "muted", stretch=1)
        self.stream_btn = button(bottom, "开启串流", self.toggle_stream, "link")
        self.stream_btn.hide()
        self.cameras.changed.connect(self.update_stream_button)
        self.plugin_btn = self.rail.manage
        self.extensions = Extensions(self, self.plugin_btn, rail=self.rail)
        self.scope_note = label(bottom, "按总份数分配，点击派单即发送", "muted", stretch=1)
        self.scope_note.hide()
        self.meter = FrameMeter()
        bottom.addWidget(self.meter)
        self.meter.setVisible(self.prefs.meter)
        self.upgrade = button(bottom, "独立升级", self.upgrade_dialog, "link")
        self.upgrade.setToolTip("只升级界面，进行中的采集与录像归档不受影响")
        self.connect_btn = button(bottom, "连接打印机", self.pair, "link")
        self.vision_btn = button(bottom, "本机视觉", self.vision_settings, "link")
        self.directory_btn = button(bottom, "打开数据目录", self.open_root, "link")
        self.directory_btn.setToolTip(str(self.root))
        # Keep the viewport stable when the settings footer hides the links.
        self.scope_note.setMinimumHeight(self.directory_btn.sizeHint().height())
        self.make_tray()
        self.pages.currentChanged.connect(self.update_scope)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.poll_reopen)
        self.poll.start(700)
        self.ticker = QTimer(self)
        self.ticker.timeout.connect(self.refresh)
        self.ticker.start(15000)
        self.recorders = Recorders(self)
        base.setEnabled(False)
        self.refresh()

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.WindowActivate and getattr(self, "prefs", None):
            app = QApplication.instance()
            if self.prefs.mode == "system" and app.property("a1ReduceMotion") != motion.reduced():
                self.configure_motion()
                self.rate_changed()
        if event.type() == QEvent.UpdateRequest:
            meter = getattr(self, "meter", None)
            if meter is not None and meter.isVisible():
                meter.record()
        return result

    def showEvent(self, event):
        super().showEvent(event)
        if self.settings_page is None:
            self.settings_idle.start(650)
        handle = self.windowHandle()
        if handle and getattr(self, "_screen_handle", None) is not handle:
            self._screen_handle = handle
            handle.screenChanged.connect(self.screen_changed)
            self.screen_changed(handle.screen())

    def screen_changed(self, screen):
        previous = getattr(self, "_observed_screen", None)
        if previous is not screen:
            if previous is not None:
                try:
                    previous.refreshRateChanged.disconnect(self.rate_changed)
                except RuntimeError:
                    pass  # An unplugged display may already be gone.
            self._observed_screen = screen
            if screen is not None:
                screen.refreshRateChanged.connect(self.rate_changed)
        self.rate_changed()

    def rate_changed(self, *_):
        motion.clock().retime()
        if self.settings_page is not None:
            self.settings_page.update_rate()

    @staticmethod
    def rail_value(mode):
        return {"auto": None, "wide": False, "compact": True}[mode]

    def configure_motion(self):
        motion.configure(QApplication.instance(), mode=self.prefs.mode,
                         smooth=self.prefs.smooth, cap=self.prefs.cap)

    def save_rail(self):
        from dataclasses import replace
        self.apply_preferences(replace(self.prefs, rail="compact" if self.rail.manual else "wide"))

    def apply_preferences(self, value):
        old = self.prefs
        try:
            preferences.save(value)
        except (OSError, ValueError):
            self.rail.set_mode(self.rail_value(old.rail))
            if self.in_settings:
                self.settings_page.sync("保存失败，请检查本机目录权限", error=True)
            else:
                QMessageBox.warning(self, "设置", "无法保存界面偏好，请检查本机目录权限。")
            return False
        self.prefs = value
        if (old.mode, old.cap, old.smooth) != (value.mode, value.cap, value.smooth):
            self.configure_motion()
        self.meter.setVisible(value.meter)
        if self.in_settings:
            self.settings_page.sync("已保存到本机", previous=old)
        mode = self.rail_value(value.rail)
        if self.rail.manual != mode:
            self.rail.set_mode(mode)
        return True

    def warm_settings(self):
        if self.settings_page or self.exiting or not self.isVisible() or self.isMinimized():
            return
        if self.busy or self.refreshing or QApplication.activeModalWidget() or motion.clock().playing:
            self.settings_idle.start(500)
            return
        self.prepare_settings(incremental=True)

    def prepare_settings(self, incremental=False):
        # Prepare one hidden section per idle turn. Opening early completes the
        # remaining sections immediately, with no placeholder or timer race.
        self.settings_idle.stop()
        if self.settings_page is not None:
            return
        if self._settings_draft is None:
            self._settings_draft = SettingsPage(self)
            self._settings_draft.setParent(self.pages)
            self._settings_draft.hide()
            if incremental:
                self.settings_idle.start(90)
                return
        while self._settings_draft.prepare_section():
            if incremental:
                self.settings_idle.start(90)
                return
        self.settings_page, self._settings_draft = self._settings_draft, None
        self.pages.addWidget(self.settings_page)
        self.settings_page.ensurePolished()
        if incremental:
            self.settings_page.resize(self.pages.size())
            self.settings_page.sync()
            self.settings_page.layout().activate()
            self.settings_page.stack.widget(0).widget().layout().activate()

    def open_settings(self):
        if self.busy or self.exiting or QApplication.activeModalWidget():
            return
        if not self.in_settings:
            self._from_settings = self.extensions.active, self.predict_tab.isChecked()
        self.extensions.leave()
        self.review_tab.setChecked(False)
        self.predict_tab.setChecked(False)
        self.rail.settings.setChecked(True)
        self.prepare_settings()
        self.settings_page.sync(previous=self.prefs if self.in_settings else None)
        if not self.in_settings:
            self.pages.setCurrentWidget(self.settings_page)

    def open_setting(self, tab, key):
        self.open_settings()
        if self.in_settings:
            self.settings_page.reveal(tab, key)

    def back_from_settings(self):
        if (not self.in_settings or self.busy or QApplication.activePopupWidget()
                or QApplication.activeModalWidget()):
            return
        active, prediction = self._from_settings
        if active == "@manage":
            self.extensions.manage()
        elif active and self.extensions.available(active) and self.extensions.launch(active):
            return
        else:
            self.switch(prediction)

    def update_scope(self, _index):
        for bar in (self.welcome_bar, self.review_bar):
            if not self.pages.currentWidget().isAncestorOf(bar):
                bar.collapse()
        active = getattr(getattr(self, "extensions", None), "active", None)
        self.all_printers = active in ("a1_print_queue", "a1_print_orders")
        self.farm_banner.setVisible(self.all_printers)
        self.in_settings = self.settings_page is not None and self.pages.currentWidget() is self.settings_page
        self.settings_back.setEnabled(self.in_settings)
        self.settings_search.setEnabled(self.in_settings)
        self.scope_note.setText("界面偏好仅保存在本机当前账户" if self.in_settings else "按总份数分配，点击派单即发送")
        self.scope_note.setVisible(self.all_printers or self.in_settings)
        for item in (self.cleanup_btn, self.upgrade, self.directory_btn):
            item.setVisible(not self.in_settings)
        for item in (self.record_btn, self.account_btn, self.device_notice, self.status,
                     self.connect_btn, self.contribute_btn, self.vision_btn):
            item.setVisible(not self.all_printers and not self.in_settings)
        self.update_stream_button()
        self.update_identity()

    def update_identity(self):
        self.alias = desktop.profile_alias(self.root)
        local = self.alias or desktop.profile_host(self.root) or "主库"
        scope = "设置" if self.in_settings else "全部设备" if self.all_printers else local
        self.setWindowTitle(f"{NAME}  ·  便携版  {updates.version_of()}  ·  {scope}")
        if self.info:
            rec = self.info["recorder"]
            running = rec["running"]
            name = self.alias or rec["host"] or "当前设备"
            for bar in (self.welcome_bar, self.review_bar):
                bar.identify(self.alias or rec["host"] or local, rec["host"])
            self.tray_record.setText(
                ("停止记录" if running else "开启记录") + " · " + name.replace("&", "&&")
            )
            self.tray.setToolTip(f"{NAME} · {local} · {self.record_btn.text()}")
            short = name if len(name) <= 15 else name[:14] + "…"
            self.connect_btn.setText(
                short.replace("&", "&&") if running else "开启云端记录" if rec.get("cloud") else "连接打印机"
            )
            self.start.setText("开启云端记录" if rec.get("cloud") and not running else "连接 A1")
            hint = ("只订阅这台设备的云端状态，不获取历史、切片或录像。" if rec.get("cloud") else
                    "使用这台设备保存的配对、切片监听和录像设置。")
            self.resume_btn.setToolTip(hint)
            self.record_btn.setToolTip("关闭本机记录，不影响打印。" if running else "点击开启记录。" + hint)
            self.connect_btn.setToolTip(" · ".join(filter(None, (self.alias, rec.get("host")))))

    def update_stream_button(self):
        if self.all_printers or self.in_settings:
            self.stream_btn.hide()
        elif self.info:
            self.cameras.update_button(
                self.stream_btn, self.root, self.info["recorder"]["running"], hide=True
            )

    def toggle_stream(self):
        if self.info:
            self.cameras.toggle(self, self.root, self.info["recorder"]["running"])

    def switch(self, predicting):
        self.extensions.leave()
        self.rail.settings.setChecked(False)
        self.review_tab.setChecked(not predicting)
        self.predict_tab.setChecked(predicting)
        self.pages.setCurrentIndex(2 if predicting else int(bool((self.info or {}).get("records"))))
        if predicting:
            QTimer.singleShot(0, self.prediction.scale_preview)

    def show_printer_choices(self):
        self.switch(False)
        bar = self.review_bar if self.pages.currentIndex() == 1 else self.welcome_bar
        if bar.tabs.isHidden():
            bar.toggle_choices()

    def switch_printer(self, path, *, pair_new=False):
        """Load first, then replace the current device and its view together on the GUI thread."""
        if self.busy or self.exiting or QApplication.activeModalWidget() or getattr(self, "_background_update", None):
            return False
        self.review_bar.collapse()
        self.welcome_bar.collapse()
        if self.pages.currentIndex() not in (0, 1):
            self.switch(False)
        if path == self.root:
            self.refresh()
            return True
        if self.calibration_dialog is not None:
            dialog = self.calibration_dialog
            if any(ctrl.value() != limit for ctrl, limit in zip(dialog.limits, dialog.previous["limits"])):
                self.status.setText("请先保存校准提醒或关闭校准助手，再切换打印机。")
                return False
            dialog.close()
        # Leave the rail and shared workspaces alone while the new library loads.
        self.switching_printer = path
        self._locked_controls = [
            control for control in (self.pages.widget(0), self.pages.widget(1), self.device_notice,
                                    self.record_btn, self.tray_record, self.account_btn, self.connect_btn,
                                    self.vision_btn, self.stream_btn, self.calibration_btn, self.predict_tab,
                                    self.contribute_btn, self.cleanup_btn, self.upgrade)
            if control.isEnabled()
        ]
        for control in self._locked_controls:
            control.setEnabled(False)
        name = desktop.profile_alias(path) or desktop.profile_host(path) or "主库"

        def loaded(info):
            self.activate_printer(path, info)
            rec = info["recorder"]
            if (pair_new and self.root == path and not self.exiting and not QApplication.activeModalWidget()
                    and not rec.get("running") and not rec.get("paired_lan") and not rec.get("cloud")):
                self.pair(suggested=desktop.profile_host(path))

        self.dispatch("switch_printer", {"app_root": self.app_root, "path": path},
                      loaded, f"正在切换至 {name}…")
        return True

    def activate_printer(self, path, info):
        self.review_positions[self.root] = (self.filter, self.row and self.row["id"])
        self.profile_epoch += 1
        self.refreshing = False
        self.root = path
        self.directory_btn.setToolTip(str(path))
        self.start_error = ""
        self.filter = self.review_positions.get(path, (0, None))[0]
        self.jobs.blockSignals(True)
        self.jobs.clear()
        self.jobs.blockSignals(False)
        self.rows = []
        self.frame_key = None
        self.select(-1)
        for thumb in self.thumbs:
            thumb.setIcon(QIcon())
        self.prediction.change_printer()
        self.render(info)

    def welcome(self):
        page = QWidget()
        self.pages.addWidget(page)
        main = layout(page, gap=13)
        self.welcome_bar = PrinterBar(self)
        main.addWidget(self.welcome_bar)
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
        self.start = button(buttons, "连接 A1", self.welcome_action, "primary")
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
        self.review_bar = PrinterBar(self)
        main.addWidget(self.review_bar)
        self.count = self.review_bar.summary
        row = layout(horizontal=True, gap=14)
        main.addLayout(row, 1)
        left = card(row, margin=11)
        left.parentWidget().setFixedWidth(265)
        tabs = layout(horizontal=True, gap=3)
        left.addLayout(tabs)
        self.tabs = []
        for i, text in enumerate(["全部", "待复核", "可贡献", "已贡献"]):
            tab = button(tabs, text, lambda i=i: self.show_rows(i), "tab", 1)
            tab.setCheckable(True)
            tab.setStyleSheet("QPushButton#tab { padding:7px 3px; }")
            self.tabs.append(tab)
        self.tabs[2].setToolTip("已人工复核且尚无 GitHub 贡献回执")
        self.tabs[3].setToolTip("已提交到 GitHub，按盘去重。原件上传后仍可继续复核。")
        self.jobs = QListWidget()
        self.jobs.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.jobs.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.jobs.currentRowChanged.connect(self.select)
        left.addWidget(self.jobs, 1)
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
        menu.addAction("退出套件（采集继续，自动重试暂停）", self.exit_app)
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
        if not self.busy and not QApplication.activeModalWidget():
            self.extensions.receive_farm_page()
        signal = self.app_root / "显示贡献中心"
        if signal.exists():
            signal.unlink(missing_ok=True)
            self.restore()

    def closeEvent(self, event):
        self.cameras.close_all()
        if self.exiting:
            self.recorders.shutdown()
            self.tray.hide()
            event.accept()
            return
        event.ignore()
        active = self.info and (self.info["recorder"]["running"] or self.info["model"])
        if (active or self.recorders.enabled()) and self.tray.isVisible():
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
        if not self.extensions.shutdown():
            return
        self.exiting = True
        self.replay.reset()
        self.close()
        QApplication.quit()

    def open_root(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def upgrade_dialog(self, *, package_path=None):
        rec = (self.info or {}).get("recorder", {})
        home = updates.suite_home()
        current = updates.version_of()
        active = rec.get("recorder_version") or (
            "运行中" if rec.get("running") else "未运行"
        )
        frozen = getattr(sys, "frozen", False)
        dlg = Form(self, "独立升级  ·  只切换界面，不停录", cancel="关闭")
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
            path = package_path
            if path is None:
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
        if package_path and frozen:
            install()
        else:
            dlg.exec()

    def close_for_upgrade(self, ready):
        if ready and self.extensions.shutdown():
            self.exiting = True
            self.replay.reset()
            self.close()
            QApplication.quit()

    def dispatch(self, action, params, callback, wait=""):
        if wait:
            self.busy = True
            if action != "switch_printer":
                self.centralWidget().setEnabled(False)
            self.status.setText(wait)
        root = self.app_root if action == "upgrade_ui" else self.root
        if action == "switch_printer":
            root = params["path"]
        task = (action, callback, wait, self.profile_epoch)
        QThreadPool.globalInstance().start(Operation(root, action, params, task, self.result))

    @Slot(object, object, str)
    def completed(self, task, result, error):
        action, callback, wait, epoch = task
        if epoch != self.profile_epoch:
            return  # A late summary or video result belongs to a previous device.
        if action == "switch_printer":
            self.switching_printer = None
            for control in self._locked_controls:
                control.setEnabled(True)
            self._locked_controls.clear()
        if action == "summary":
            self.refreshing = False
            if self.switching_printer:
                return
        if wait:
            self.busy = False
            if action != "switch_printer":
                self.centralWidget().setEnabled(True)
            self.resume_btn.setEnabled(True)
            self.status.setText("本地处理  ·  原件需另行授权 · 录像留在本机")
        if error and action != "frames":
            if action == "forecast":
                self.prediction.failed(error)
                return
            if action in ("connect", "cloud", "find_address"):
                self.start_error = error
                self.reason.setText(error)
                self.refresh()
                return
            self.warning.setText(error)
            self.warning.show()
            if action == "switch_printer" and self.info is None:
                self.refresh()
            if wait and action != "switch_printer":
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

    def show_ai(self):
        if hasattr(self, "ai"):
            self.ai.show()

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
        # The launch library already has its own worker. Opening another library used
        # to start a whole second application, including this optional local service.
        if info.get("model") and self.root not in self.vision_roots:
            self.vision_roots.add(self.root)
            threading.Thread(target=dashboard.automatic_vision, args=(self.root,), daemon=True).start()
        cal = info["calibration"]
        self.calibration_btn.setText("校准助手 · 待复查" if cal["due"] else "校准助手")
        self.calibration_btn.setAccessibleName(self.calibration_btn.text())
        self.calibration_btn.caption = "校准助手"
        self.calibration_btn.badge = "!" if cal["due"] else ""
        self.calibration_btn.update()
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
        if stopping:
            QTimer.singleShot(1000, self.refresh)
        if running:
            self.start_error = ""
        self.recovery_box.setVisible(not running and bool(records or rec.get("paired_lan") or rec.get("cloud") or self.start_error))
        self.resume_btn.setVisible(bool(records))
        self.find_btn.setVisible(bool(rec.get("paired_lan")))
        self.recorder_note.setText(("记录已关闭" if rec.get("paused") else "采集器未运行")
                                   + ("  ·  " + rec["host"] if rec.get("host") else ""))
        self.reason.setText("\n".join(filter(None, (rec.get("stopped_reason"), self.start_error))))
        self.warning.setText(rec.get("storage_warning") or info["error"] or (rec["error"] if running else "") or "")
        self.warning.setVisible(bool(self.warning.text()))
        if self.review_tab.isChecked() and not self.extensions.active:
            self.pages.setCurrentIndex(int(bool(records)))
        if not records:
            self.step.setText("设备采集中" if running else "准备采集")
            self.head.setText("等待第一盘记录" if running else "记录第一盘打印")
            self.tip.setText(
                "记录会自动出现在这里。无录像时请核对实物，缺少切片时可手动关联。"
                if running
                else "沿用这台设备的切片监听和录像设置。开启后，打印记录会自动出现在这里。"
                if self.ready_to_record(rec)
                else "可用局域网或拓竹账号接入 A1。录像可选，无录像时请本人核对实物并确认反馈准确。"
            )
            self.start.setText(
                "查看采集状态"
                if running
                else "开启云端记录"
                if rec.get("cloud")
                else "开启本机记录"
                if self.ready_to_record(rec)
                else "连接 A1"
            )
            return
        n = sum(self.eligible(r) for r in records)
        submitted = sum(bool(r.get("contribution")) for r in records)
        self.count.setText(
            f"共 {len(records)} 盘   ·   已归档录像 {sum(r['video'] for r in records)} 段   ·   可贡献 {n} 盘   ·   已贡献 {submitted} 盘"
        )
        self.show_rows(self.filter)

    @staticmethod
    def eligible(row):
        return row["review_group"] == "ready"

    def show_rows(self, index):
        self.filter = index
        for i, tab in enumerate(self.tabs):
            tab.setChecked(i == index)
        records = self.info["records"]
        if index == 3:
            self.rows = [r for r in records if r.get("contribution")]
        else:
            group = (None, "pending", "ready")[index]
            self.rows = [r for r in records if not group or r["review_group"] == group]
        selected = self.row["id"] if self.row else self.review_positions.get(self.root, (0, None))[1]
        pos = next((i for i, r in enumerate(self.rows) if r["id"] == selected), 0)
        self.jobs.blockSignals(True)
        self.jobs.clear()
        for row in self.rows:
            status = "已排除" if row["excluded"] else row["status"]
            if row["annotation"] and not row["excluded"]:
                status = "炸单" if row["label"] == "visible_failure" else "成品有瑕疵"
            if row.get("video_released"):
                status += " · 录像已清理"
            if row.get("contribution"):
                status = "已贡献 · " + status
            self.jobs.addItem(
                f"{local_time(row['day'])}    {status}\n{description(row)}"
            )
            hint = description(row)
            if row.get("contribution"):
                hint += "\n已贡献 · " + row["contribution"]
            self.jobs.item(self.jobs.count() - 1).setToolTip(hint)
        self.jobs.setCurrentRow(pos)
        self.jobs.blockSignals(False)
        self.select(pos if self.rows else -1)

    def show_fleet(self):
        if self.busy:
            return
        self.welcome_bar.collapse()
        self.review_bar.collapse()
        if self.pages.currentIndex() not in (0, 1):
            self.switch(False)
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
        self.exclude.setText("恢复纳入" if r and r["excluded"] else "排除此单")
        self.title.setText(description(r) if r else "此筛选下暂无记录")
        self.subtitle.setText(
            f"{local_time(r['day'])}  ·  盘号 {r['plate'] or '待确认'}  ·  {'状态待核' if r.get('unconfirmed') else STATES.get(r['state'], r['state'])}"
            + ("  " + r["print_progress"] if r.get("print_progress") else "")
            if r
            else ""
        )
        verdict = ""
        details = []
        if r:
            verdict = "已排除" if r["excluded"] else r["status"]
            if r["label"] in LABELS:
                verdict += "  ·  " + LABELS[r["label"]]
            note = r["annotation"]
            if note:
                verdict = "炸单" if r["label"] == "visible_failure" else "成品有瑕疵"
                entries = annotation_entries(r)
                for entry in entries:
                    layer = f"第 {entry['layer']} 层" if entry["layer"] else "层号待定"
                    names = [entry.get("custom_issue") if k == "other" and entry.get("custom_issue")
                             else ISSUES[k] for k in entry["issues"]]
                    details.append(layer + " " + ("、".join(names) or "已标注"))
                summary = "  ·  ".join(details)
                if len(summary) > 68:
                    count = sum(len(e["issues"]) for e in entries)
                    summary = f"{len(entries)} 条标注  ·  {count} 项问题"
                verdict += "  ·  " + summary
                if note["regions"]:
                    verdict += f"  ·  旧视频标记 {len({stroke_key(s) for s in note['regions']})} 帧"
                if r.get("model_strokes"):
                    verdict += f"  ·  三维标注 {r['model_strokes']} 笔"
                if r["excluded"]:
                    verdict = "已排除  ·  " + verdict
            elif r["reason"]:
                verdict += "  ·  " + ISSUES[r["reason"]]
        if r and r.get("contribution"):
            verdict += "  ·  已贡献 " + r["contribution"]
        self.verdict.setText(verdict)
        self.verdict.setToolTip("\n".join(details) if details else "")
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
            self.photo.setText("录像已清理 · 记录和标注保留\n请核对实物，无法核实时选「无法判断」")
            return
        if r and r["state"] == "printing" and not r["video"]:
            self.photo.setText("本盘尚未归档 · 暂无跟拍状态")
            return
        if not r or not r["video"]:
            self.photo.setText(
                (
                    "无录像 · 已由本人确认反馈准确"
                    if r.get("confirmed_without_video")
                    else "无录像 · 选择确定结果即表示已核对实物\n无法核实时请选择「无法判断」"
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
            if onset is None:
                onset = min((entry["onset_frame"] for entry in annotation_entries(self.row)
                             if entry.get("onset_frame") is not None), default=None)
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
        if hasattr(self, "build_tag"):
            self.build_tag.setVisible(self.width() >= 1030)
        if hasattr(self, "jump_button"):
            self.jump_button.setVisible(self.width() >= 1090)
        super().resizeEvent(event)
        if hasattr(self, "rail"):
            self.rail.adapt(self.width())
        self.scale_photo()

    def github(self):
        GitHubDialog(self, self.root, self.row["id"] if self.row else None).exec()
        self.refresh()

    def choose_slice(self):
        row = self.row
        if not row:
            return
        root = self.root
        path, _ = QFileDialog.getOpenFileName(
            self, "关联本盘实际使用的切片（单盘直接关联）", "", "切片文件 (*.3mf *.gcode)"
        )
        if not path:
            return

        def picked(plates):
            if not plates:
                QMessageBox.warning(self, NAME, "文件中没有可关联的刀路。")
                return
            if (self.root != root or not self.row or self.row["id"] != row["id"]
                    or self.row["version"] != row["version"]):
                QMessageBox.warning(self, NAME, "所选打印记录已变化，请重新选择切片。")
                return
            if len(plates) == 1:
                plate = next(iter(plates))
                recorded = row.get("chosen_plate") or row.get("plate")
                if recorded and recorded != plate:
                    actual = ("单个 G-code，无法核实原盘号" if Path(path).suffix.lower() == ".gcode"
                              else f"切片只有第 {plate} 盘")
                    if QMessageBox.question(
                        self, "核对实际打印的盘号",
                        f"记录显示第 {recorded} 盘，{actual}。\n仍将 {Path(path).name} 关联到这条记录？",
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                    ) != QMessageBox.Yes:
                        return
            else:
                options = {
                    f"第 {n} 盘  ·  {item['features'].get('layer_count') or '—'} 层": n
                    for n, item in plates.items()
                }
                title, ok = QInputDialog.getItem(
                    self, "关联实际打印的切片",
                    f"{local_time(row['day'])} · 记录 {row['id']}\n{Path(path).name}\n"
                    "选择实际打印的盘号。确定后保存在本机，用于预测。",
                    list(options), 0, False,
                )
                if not ok:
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
            self.start_recorder()

    @staticmethod
    def ready_to_record(rec):
        return bool(rec.get("paired_lan") and rec.get("ca") and rec.get("host"))

    def welcome_action(self):
        if self.info and self.info["recorder"]["running"]:
            self.pair()
        else:
            self.start_recorder()

    def start_recorder(self):
        if self.busy or not self.info or self.info["recorder"]["running"]:
            return
        rec = self.info["recorder"]
        self.start_error = ""
        if self.root in self.cameras.windows:
            self.cameras.windows[self.root].close()
        if self.root in self.recorders.pending or self.root in self.recorders.editing:
            self.status.setText("此设备正在启动或更新配对。")
            return
        if rec.get("cloud"):
            self.resume_btn.setEnabled(False)
            self.dispatch("cloud", {}, lambda _: self.refresh(), "正在连接拓竹云端…")
            return
        if not self.ready_to_record(rec):
            self.restore()
            self.pair()
            return
        self.resume_btn.setEnabled(False)
        self.dispatch(
            "connect", dict(host=rec["host"], code="", certificate=rec["ca"],
                            watch=rec["watch"], video=rec["video_enabled"]),
            lambda _: self.refresh(), "正在核对设备身份并启动采集器…",
        )

    def find_printer(self):
        if self.busy or self.info["recorder"]["running"]:
            return
        self.dispatch("find_address", {}, lambda host: self.pair(suggested=host),
                      "正在监听这台 A1 的局域网广播，最多等待 16 秒…")

    def pair(self, *, suggested=None):
        rec = self.info["recorder"]
        if suggested and rec["running"]:
            return
        if not rec["running"] and rec.get("cloud"):
            self.start_recorder()
            return
        if not rec["running"] and desktop.profile_host(self.root).startswith("云端A1-"):
            Account(self).exec()
            return
        dlg = Form(self, "设备采集" if rec["running"] else "连接局域网 A1")
        dlg.device_settings_path = self.root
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
        host = dlg.field("打印机局域网 IPv4 地址", suggested or rec["host"])
        host.setReadOnly(bool(desktop.profile_host(self.root) and not rec.get("paired_lan")))
        if rec.get("paired_lan"):
            dlg.note(f"原地址 {rec['host']}。若地址变化，核对设备身份和实时状态后才会保存新地址与访问码，并沿用原记录。")
        if len(rec["choices"]) > 1:
            dlg.note("Studio 已连接的地址：" + "、".join(rec["choices"]))
        code = dlg.field("8 位局域网访问码（本机已配对可留空）", password=True)
        cert = dlg.field("打印机 CA 证书（验证后保存在本机）", rec.get("ca", ""))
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
        if rec.get("paused") and self.info["model"]:
            dlg.note("开启记录也会恢复已配置的本机视觉任务。")
        if dlg.confirm("验证并开始采集"):
            if self.root in self.cameras.windows:
                self.cameras.windows[self.root].close()
            self.dispatch(
                "connect",
                {
                    "host": host.text().strip(),
                    "previous_host": rec["host"] if rec.get("paired_lan") else None,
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
        if action == "review" and values.get("label") != "unknown" and not self.row["video"]:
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
        if self.row["annotation"]:
            row = self.row
            if not confirm(self, "改判会清除当前问题、层数与笔迹。保留标注请取消并选择编辑。继续改判？"):
                return
            if not self.row or (row["id"], row["version"]) != (self.row["id"], self.row["version"]):
                self.status.setText("记录已更新，请重新选择要改判的盘。")
                return
        self.change_row("review", label=label_key)

    def vision_settings(self):
        dlg = Form(self, "本机视觉设置")
        model = dlg.field("本机 Ollama 视觉模型（留空关闭）", self.info["model"])
        dlg.note("使用本机模型分析已归档的录像，候选结果留在本机供复核。")
        if dlg.confirm("保存设置"):
            self.dispatch(
                "vision-settings",
                {"model": model.text().strip()},
                lambda _: self.refresh(),
                "正在保存本机视觉设置…",
            )


def main():
    parser = argparse.ArgumentParser(description=NAME)
    parser.add_argument("--data", type=Path, default=default_root())
    parser.add_argument("--clean-videos", action="store_true", help="仅打开本地录像清理窗口")
    parser.add_argument("--open-plugin", metavar="ID", help="在新主窗口中打开已启用的本机插件")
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
                if args.open_plugin:
                    updates.start_interface(target, root, plugin=args.open_plugin)
                else:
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
    apply_theme(app)
    app.setApplicationName(NAME)
    translator = QTranslator(app)
    if translator.load(
        "qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.TranslationsPath)
    ):
        app.installTranslator(translator)
    app.setQuitOnLastWindowClosed(False)
    if args.clean_videos:
        clean_videos(root)
        return
    from . import ai_updates
    resume = ai_updates.resume_state(root, args.wait_ui, exe) if frozen else None
    try:
        if frozen and args.wait_ui:
            if resume:
                updates.handoff(args.wait_ui, home, exe, background_root=root)
                resume = ai_updates.resume_state(root, args.wait_ui, exe)
                if not resume:
                    return
            else:
                updates.handoff(args.wait_ui, home, exe)
        with single_instance(root, notify=not resume) as primary:
            if not primary:
                if resume:
                    ai_updates.finish_resume(root, resume, False)
                return
            with open_store(root) as store:
                init(store)
            if frozen:
                from .farm_upgrade import apply_board, apply_pending
                apply_pending(home, desktop.home(root))
                apply_board(home, desktop.home(root))
            from .ai_host import Host
            window = Window(root, review_profile=ai_updates.review_profile(root, resume))
            window.ai = Host(window)
            app.aboutToQuit.connect(window.ai.stop)
            if resume:
                if not window.ai.server.isListening():
                    raise RuntimeError("后台接口未就绪")
                ai_updates.restore(window, resume)
            else:
                window.show()
            if args.open_plugin:
                QTimer.singleShot(0, lambda: window.extensions.launch(args.open_plugin))
            if frozen and args.wait_ui:
                if not resume or resume["response"].get("name") != "app.restart":
                    updates.select(home, updates.UI, exe)
                if resume:
                    ai_updates.finish_resume(root, resume, True)
            threading.Thread(target=dashboard.automatic_vision, args=(root,), daemon=True).start()
            app.exec()
            QThreadPool.globalInstance().waitForDone()
    except Exception as exc:  # noqa: BLE001 - a windowed process has no console for startup errors
        if resume:
            if ai_updates.resume_state(root, args.wait_ui, exe):
                ai_updates.finish_resume(root, resume, False)
            raise SystemExit(1)
        QMessageBox.critical(
            None,
            NAME,
            f"无法打开套件。请完整解压到有写入权限的本地目录，并检查数据目录。\n{root}\n{type(exc).__name__}: {str(exc)[:180]}",
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
