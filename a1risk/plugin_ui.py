"""Explicit local install and user-initiated launch. Extensions run as trusted desktop code."""

from __future__ import annotations

import os
from pathlib import Path
import time

from PySide6.QtCore import (
    Qt,
    QTimer,
    QFileSystemWatcher,
    QLockFile,
    QSize,
    QObject,
    QThreadPool,
    QRunnable,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import desktop, plugin_catalog, plugins, recording
from .forecast import forecast
from .motion import ActionButton
from .workspace_ui import ACCENT, COLORS, Switch, glyph, icon
from .store import open_store


class PluginContext:
    def __init__(self, window, key, *, api=1, manager=None):
        self.key = key
        self.api = api
        self._manager = manager
        self.window = window
        self.data_dir = desktop.home(self.profile_dir) / "插件数据" / plugins._check_id(key)

    @property
    def profile_dir(self):
        return Path(self.window.root)

    def available(self, key):
        """Report whether the current OS user has enabled a workspace."""
        return self._manager is not None and self._manager.available(key)

    def navigate(self, key, action="open", payload=None):
        if self._manager is None or not self.available(key):
            return False
        return self._manager.launch(key, action, payload)

    def badge(self, count=0):
        if self._manager is not None:
            self._manager.badge(self.key, count)

    def shared(self, name, create):
        """For cooperating, trusted plugins in this host window. Never loads another package."""
        if self._manager is None:
            raise ValueError("此宿主不支持共享会话")
        return self._manager.shared(name, create)

    def release_shared(self, name, instance):
        if self._manager is not None and self._manager.services.get(name) is instance:
            del self._manager.services[name]

    def close_page(self):
        if self._manager is not None:
            return self._manager.close_page(self.key)
        return False

    def profiles(self):
        items = []
        active = self.profile_dir
        for root in desktop.profiles(active):
            try:
                live = desktop.state(root)
                updated = (root / "连续采集.json").stat().st_mtime
                report = live.get("report") or {}
                if not isinstance(report, dict):
                    report = {}
            except (OSError, ValueError, AttributeError):
                live, updated, report = {}, 0, {}
            items.append(
                {
                    "path": root,
                    "alias": desktop.profile_alias(root),
                    "active": root == active,
                    "host": live.get("host") or desktop.profile_host(root) or "",
                    "source": live.get("source", ""),
                    "stage": live.get("stage", ""),
                    "updated": updated,
                    "report": report,
                    "run": live.get("run"),
                }
            )
        return items

    def _profile(self, path):
        root = self.profile_dir if path is None else Path(path)
        if root not in desktop.profiles(self.profile_dir):
            raise ValueError("设备不在当前本机库内")
        return root

    def preview(self, profile=None):
        root = self._profile(profile)
        live = desktop.state(root)
        if live.get("stage") != "printing" or not live.get("run"):
            return None
        return recording.latest_preview(root, live, pixels=True)

    def open_idle_camera(self, queue_device_id):
        """Explicit UI action or approved camera request only. No frame bytes leave the viewer."""
        from .ai_devices import _camera_open

        result = _camera_open(self.window, {"queue_device_id": queue_device_id})
        return {k: result[k] for k in ("preview_open", "frame_ready", "frame_age_ms", "stream_state", "reason")}

    def paint_idle_camera(self, profile, label):
        """Mirror only an already open, fresh local stream onto its device card. Never connect."""
        from .ai_devices import FRAME_MAX_AGE_MS

        viewer = self.window.cameras.windows.get(profile)
        if not viewer or viewer.stream.done.is_set() or viewer.pix is None or viewer.frame_received is None:
            return False
        if not 0 <= (time.monotonic() - viewer.frame_received) * 1000 <= FRAME_MAX_AGE_MS:
            return False
        label.setPixmap(viewer.pix.scaled(max(175, label.width() - 4), 132, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        label.setToolTip("空闲实时串流 · 看完请关闭串流窗口")
        return True

    def selection(self):
        view = self.window.prediction
        if not view.path or not view.data or view.results.isHidden():
            return None
        return {"path": Path(view.path), "plate": view.plates.currentData()}

    def analyze(self, path, profile=None):
        with open_store(self._profile(profile)) as store:
            return forecast(store, Path(path))

    def show_prediction(self, path, plate=None):
        if self.window.busy or not self.window.info:
            raise ValueError("主窗口正在处理其他操作，请稍后重试")
        self.window.switch(True)
        self.window.prediction.load(Path(path), plate=plate)
        self.window.restore()

    def manage_devices(self):
        self.window.show_fleet()


def question(parent, title, text):
    prompt = QMessageBox(QMessageBox.Question, title, "", parent=parent)
    prompt.setTextFormat(Qt.PlainText)
    prompt.setText(text)
    prompt.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    prompt.setDefaultButton(QMessageBox.No)
    prompt.button(QMessageBox.Yes).setText("确认")
    prompt.button(QMessageBox.No).setText("取消")
    return prompt.exec() == QMessageBox.Yes


def _text(layout, text, key="", stretch=0, *, wrap=False):
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(key)
    label.setText(text)
    label.setWordWrap(wrap)
    if stretch:
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    layout.addWidget(label, stretch)
    return label


def _line(parent, spacing=10):
    row = QHBoxLayout()
    row.setSpacing(spacing)
    parent.addLayout(row)
    return row


def _btn(row, text, fn, key="", symbol=None):
    w = ActionButton(text)
    w.setObjectName(key)
    w.setCursor(Qt.PointingHandCursor)
    w.clicked.connect(lambda: fn())
    if symbol:
        w.setIcon(icon(symbol, "#171a22" if key == "installLocal" else ACCENT))
        w.setIconSize(QSize(17, 17))
    row.addWidget(w)
    return w


class _FetchEvents(QObject):
    finished = Signal(str, object)


class _Fetch(QRunnable):
    def __init__(self, release):
        super().__init__()
        self.release = release
        self.cancelled = False
        self.events = _FetchEvents()

    def run(self):
        try:
            package = plugin_catalog.download(self.release)
        except Exception:
            package = None
        self.events.finished.emit(self.release.key, package)


class Manager(QWidget):
    """The management surface is separate from the business workspaces."""

    def __init__(self, ext):
        super().__init__()
        self.ext = ext
        self.pending, self.offers = {}, {}
        self.setObjectName("pluginManager")
        self.setStyleSheet("""
            QWidget#pluginManager {background:transparent;}
            QLabel {color:#d8dbe3;font-size:13px;background:transparent;}
            QLabel#heading {font-size:23px;font-weight:700;color:#e6e8ed;}
            QLabel#hint, QLabel#count, QLabel#small {color:#a1a6b1;}
            QLabel#count, QLabel#small {font-size:12px;}
            QLabel#name {font-size:16px;font-weight:600;color:#e6e8ed;}
            QLabel#version {background:#232933;color:#b7c3d6;border-radius:4px;padding:3px 7px;
                font-family:"Cascadia Mono","Consolas","Microsoft YaHei UI";font-size:12px;}
            QLabel#state {color:#aec0dd;font-size:12px;font-weight:600;}
            QLabel#broken {color:#d1ab78;font-weight:600;}
            QLabel#feedback {color:#e0e9f5;background:#2c3443;border-radius:5px;padding:9px 12px;}
            QFrame#entry {background:#191a1e;border:1px solid #303238;border-radius:7px;}
            QFrame#entry:hover {border-color:#505965;}
            QFrame#strip {background:#303238;border:0;}
            QPushButton {padding:7px 14px;font-size:13px;min-height:18px;}
            QPushButton#installLocal {font-size:14px;background:#dfe5ee;color:#171a22;border-color:#dfe5ee;
                font-weight:600;padding:8px 15px;}
            QPushButton#installLocal:hover {background:#f1f4f9;}
            QPushButton#filter {border:0;background:transparent;padding:7px 13px;color:#aeb9c8;}
            QPushButton#filter:hover, QPushButton#more:hover, QPushButton#repo:hover {background:#292f39;}
            QPushButton#filter:checked {background:#2c3443;color:#d5deec;font-weight:600;}
            QPushButton#open {border-color:#414c60;color:#aec0dd;background:#282e3a;font-weight:600;}
            QPushButton#open:hover {background:#353f50;}
            QPushButton#more {border:0;background:transparent;padding:7px;}
            QPushButton#repo {border:0;background:transparent;color:#afbbcc;font-size:12px;padding:5px 3px;}
            QPushButton#open:disabled {background:#1a1e24;color:#7c8797;border-color:#2b3039;}
            QLineEdit {padding:7px 8px;font-size:13px;}
            QScrollArea {background:transparent;border:none;}
        """)
        box = QVBoxLayout(self)
        box.setContentsMargins(5, 6, 5, 8)
        box.setSpacing(14)
        head = _line(box)
        _text(head, "插件管理", "heading")
        self.count = _text(head, "", "count", 1)
        self.add_btn = _btn(head, "从本机安装", lambda: ext.install(self), "installLocal", "plus")
        self.add_btn.setToolTip("从本机选择一个或多个受信任的 .a1plugin 安装包")
        top = _line(box, 4)
        self.filters = {}
        self.mode = "all"
        for key, title in (("all", "已安装"), ("on", "已启用"), ("off", "已停用"), ("catalog", "发现插件")):
            b = _btn(top, title, lambda k=key: self.filter(k), "filter")
            b.setCheckable(True)
            self.filters[key] = b
        top.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索插件名称或标识")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(210)
        self.search.setMaximumWidth(305)
        self.search.setAccessibleName("搜索已安装插件")
        self.search.addAction(icon("search", "#a1a6b1"), QLineEdit.LeadingPosition)
        self.search.textChanged.connect(self.rebuild)
        top.addWidget(self.search, 1)
        self.feedback = _text(box, "", "feedback", wrap=True)
        self.feedback.hide()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        box.addWidget(self.scroll, 1)
        self.hint = _text(
            box,
            "启用后，入口会出现在左侧导航。插件使用当前用户的权限运行，请核对安装包来源。",
            "small",
            wrap=True,
        )
        self.cards = {}
        self.filter("all")

    def feedback_text(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def filter(self, key):
        self.mode = key
        self.feedback_text("")
        self.rebuild()

    def rebuild(self, *_):
        for key, b in self.filters.items():
            b.setChecked(self.mode == key)
        entries = self.ext.entries
        enabled = sum(e[1] is True for e in entries.values())
        self.count.setText(f"已安装 {len(entries)} 个    ·    已启用 {enabled} 个")
        query = self.search.text().strip().casefold()
        parent = QWidget()
        parent.setObjectName("cardList")
        parent.setStyleSheet("QWidget#cardList {background:transparent;}")
        layout = QVBoxLayout(parent)
        layout.setContentsMargins(0, 2, 4, 0)
        layout.setSpacing(12)
        self.cards = {}
        self.offers = {}
        self.wide = None
        self.grid = QGridLayout()
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(14)
        layout.addLayout(self.grid)
        browsing = self.mode == "catalog"
        self.hint.setText(
            "点击后核对来源和摘要，匹配即安装。插件以当前用户权限运行。核验期间可取消。"
            if browsing
            else "启用后，入口会出现在左侧导航。可直接拖入 .a1plugin 文件安装或更新。"
        )
        if browsing:
            for release in plugin_catalog.catalog():
                meta = release.manifest
                if (
                    not query
                    or query
                    in (
                        release.key
                        + " "
                        + meta["name"]
                        + " "
                        + meta["description"]
                        + " "
                        + release.repository
                    ).casefold()
                ):
                    self.add_offer(self.grid, release)
        for key, (meta, on, digest) in entries.items():
            if browsing:
                break
            if (
                query
                and query not in (key + " " + meta["name"] + " " + meta["description"]).casefold()
                or (self.mode == "on" and not on)
                or (self.mode == "off" and on)
            ):
                continue
            self.add_card(self.grid, key, meta, on, digest)
        if not self.cards and not self.offers:
            empty = not entries and not browsing and not query and self.mode == "all"
            frame = QFrame()
            frame.setObjectName("entry")
            layout.addWidget(frame, 1)
            wrap = QVBoxLayout(frame)
            wrap.setSpacing(10)
            wrap.addStretch()
            symbol = _text(wrap, "")
            symbol.setPixmap(glyph("puzzle" if empty else "search", ACCENT, 64, True))
            symbol.setAlignment(Qt.AlignCenter)
            _text(wrap, "从一个插件开始" if empty else "没有匹配的插件", "name").setAlignment(Qt.AlignCenter)
            _text(
                wrap,
                "把 .a1plugin 文件拖到这里，或浏览公开插件。" if empty else "换个名称或筛选条件试试",
                "hint",
            ).setAlignment(Qt.AlignCenter)
            if empty:
                browse = _line(wrap)
                browse.addStretch()
                _btn(browse, "发现插件", lambda: self.filter("catalog"), "open", "arrow")
                browse.addStretch()
            wrap.addStretch()
        else:
            self.position_cards()
            layout.addStretch()
        before = self.scroll.verticalScrollBar().value()
        old = self.scroll.takeWidget()
        if old is not None:
            old.hide()
            old.deleteLater()
        self.scroll.setWidget(parent)
        self.scroll.verticalScrollBar().setValue(before)
        self.setAcceptDrops(True)

    def add_offer(self, layout, release):
        meta = release.manifest
        frame = QFrame()
        frame.setObjectName("entry")
        layout.addWidget(frame)
        v = QVBoxLayout(frame)
        v.setContentsMargins(19, 18, 17, 16)
        v.setSpacing(13)
        head = _line(v, 14)
        sym = meta["ui"]["icon"]
        _text(head, "").setPixmap(glyph(sym, COLORS.get(sym, ACCENT), 48, True))
        col = QVBoxLayout()
        col.setSpacing(5)
        head.addLayout(col, 1)
        title = _line(col, 8)
        _text(title, meta["name"], "name")
        _text(title, "v" + meta["version"], "version")
        title.addStretch()
        _text(col, meta["description"], "hint", wrap=True)
        rule = QFrame()
        rule.setObjectName("strip")
        rule.setFixedHeight(1)
        v.addWidget(rule)
        bottom = _line(v, 9)
        link = _btn(
            bottom, ("随附插件  ·  " if release.bundled else "") + release.repository + "  ↗", lambda: QDesktopServices.openUrl(QUrl(release.source)), "repo"
        )
        link.setToolTip(release.source)
        bottom.addStretch()
        key = release.key
        status = release.status(self.ext.entries.get(key))
        if key in self.pending:
            status = "已取消" if self.pending[key].cancelled else "取消安装"
        control = _btn(bottom, status, lambda: self.fetch(release), "open")
        control.setToolTip(f"来源   {release.source}\nSHA-256   {release.digest}")
        control.setAccessibleName(status + meta["name"])
        control.setEnabled(status not in ("已安装", "已取消", "已装更高版本"))
        self.offers[key] = (frame, control)

    def fetch(self, release):
        key = release.key
        if key in self.pending:
            self.pending[key].cancelled = True
            self.feedback_text("已取消安装，核验结束后不会更改插件。")
            self.rebuild()
            return
        state = release.status(self.ext.entries.get(key))
        if state == "启用":
            self.ext.toggle(key, True)
            return
        if state in ("已安装", "已装更高版本"):
            return
        task = _Fetch(release)
        task.before = self.ext.entries.get(key)
        task.events.finished.connect(self.fetched, Qt.QueuedConnection)
        self.pending[key] = task
        self.feedback_text(("正在核对随附插件「" if release.bundled else "正在从 GitHub 下载并核对「") + release.manifest["name"] + "」…")
        self.rebuild()
        QThreadPool.globalInstance().start(task)

    @Slot(str, object)
    def fetched(self, key, package):
        task = self.pending.pop(key, None)
        if not task or self.ext._closing:
            return
        release = task.release
        if task.cancelled:
            self.feedback_text("已取消安装。")
        elif (package is None or package.key != key or package.digest != release.digest
              or package.manifest != release.manifest):
            self.feedback_text("下载或校验未通过，插件未更改。")
        else:
            self.install_verified(task, package)
        self.rebuild()

    def install_verified(self, task, package):
        from . import ai_plugins

        # The card click names one pinned release and one prior installation.
        # A later manual change takes precedence, even if the file watcher has not run.
        key = package.key
        try:
            current = self.ext.registry.read(key) if key in self.ext.registry.keys() else None
            state = (current[0].manifest, current[1], current[0].digest) if current else None
        except (ValueError, FileNotFoundError):
            state = ({"name": key, "description": "文件缺失或校验不一致，已阻止运行。"}, None, "")
        except OSError:
            self.feedback_text("无法读取本机插件状态，未进行安装。")
            return
        if task.before != state or self.ext.entries.get(key) != state:
            self.feedback_text("核验期间插件状态已改变，保留最新状态。")
            self.ext.reload(preserve_open=True)
            return
        release = task.release
        prepared = ai_plugins.Prepared(package, release.digest, "bundled" if release.bundled else "catalog")
        result = ai_plugins.finish(self.ext.window, "plugins.install_catalog", {"plugin_id": key}, prepared)
        if result.get("error") == "plugin_busy":
            self.feedback_text("此插件的工作页或任务仍在使用，请在结束后重试。")
        elif result.get("error"):
            self.feedback_text("安装未完成，请检查本机插件目录和套件状态。")
        else:
            self.feedback_text("已安装「" + package.manifest["name"] + "」，可从左侧导航打开。")

    def position_cards(self):
        if not self.cards and not self.offers:
            return
        wide = self.width() >= 986
        if self.wide == wide:
            return
        self.wide = wide
        frames = [row[0] for row in (self.offers if self.mode == "catalog" else self.cards).values()]
        columns = 2 if wide and len(frames) > 1 else 1
        for i, frame in enumerate(frames):
            self.grid.removeWidget(frame)
            self.grid.addWidget(frame, i // columns, i % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, int(columns == 2))

    def showEvent(self, event):
        super().showEvent(event)
        self.position_cards()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "grid"):
            self.position_cards()

    def add_card(self, layout, key, meta, on, digest):
        card = QFrame()
        card.setObjectName("entry")
        whole = QVBoxLayout(card)
        whole.setContentsMargins(19, 18, 17, 16)
        whole.setSpacing(12)
        layout.addWidget(card)
        head = _line(whole, 15)
        symbol = meta.get("ui", {}).get("icon", "puzzle") if on is not None else "alert"
        tile = _text(head, "")
        tile.setPixmap(glyph(symbol, COLORS.get(symbol, ACCENT if on is not None else "#d1ab78"), 48, True))
        text = QVBoxLayout()
        text.setSpacing(5)
        head.addLayout(text, 1)
        title = _line(text, 8)
        name = _text(title, meta["name"], "name")
        name.setToolTip(key)
        if meta.get("version"):
            _text(title, "v" + meta["version"], "version")
        title.addStretch()
        _text(text, meta["description"], "hint", wrap=True)
        status = "需修复" if on is None else "已启用" if on else "已停用"
        _text(head, status, "broken" if on is None else "state" if on else "small")
        switch = Switch(("停用" if on else "启用") + meta["name"])
        switch.setChecked(bool(on))
        switch.setVisible(on is not None)
        switch.clicked.connect(lambda checked: self.ext.toggle(key, checked))
        head.addWidget(switch)
        sep = QFrame()
        sep.setObjectName("strip")
        sep.setFixedHeight(1)
        whole.addWidget(sep)
        bottom = _line(whole)
        fields = ["主导航"] if on else []
        if meta.get("ui", {}).get("prediction"):
            fields.append("炸单预测")
        summary = (
            ("入口    " + "   /   ".join(fields))
            if on
            else ("已隐藏入口，数据保留" if on is False else "请重新安装受信任的文件")
        )
        if key in self.ext.opened and on:
            summary += "      ·      已打开"
        info = _text(bottom, summary, "small", 1)
        info.setToolTip(key)
        launch = _btn(bottom, "打开", lambda: self.ext.launch(key), "open", "arrow")
        launch.setVisible(bool(on))
        launch.setAccessibleName("打开" + meta["name"])
        more = _btn(bottom, "", lambda: None, "more")
        more.setIcon(icon("more", "#bdc6d4"))
        more.setAccessibleName(meta["name"] + "的更多操作")
        more.setToolTip("插件详情、重新安装或卸载")
        more.setStyleSheet("QPushButton::menu-indicator {width:0px;height:0px;}")
        menu = QMenu(more)
        menu.addAction("插件详情", lambda: self.ext.details(key))
        menu.addAction("从文件更新…", lambda: self.ext.install(self, expected=key))
        if key in self.ext.opened:
            menu.addAction("关闭工作页", lambda: self.ext.close_page(key))
        menu.addSeparator()
        menu.addAction("卸载插件（保留本地数据）", lambda: self.ext.remove(key))
        more.setMenu(menu)
        self.cards[key] = (card, switch, launch, more)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if urls and all(u.isLocalFile() and u.toLocalFile().lower().endswith(".a1plugin") for u in urls):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths and all(p.lower().endswith(".a1plugin") for p in paths):
            event.acceptProposedAction()
            self.ext.install(self, paths)


class Extensions:
    def __init__(self, window, button, registry=None, *, rail=None):
        self.window, self.button = window, button
        self.registry = registry or plugins.Registry()
        self.rail = rail
        self.pages = getattr(window, "pages", None)
        self.opened, self.containers, self.services = {}, {}, {}
        self.entries, self.badges, self.actions = {}, {}, {}
        self.active, self.manager = None, None
        self._changing = False
        self._closing = False
        self.button.setToolTip("插件管理")
        self.button.clicked.connect(self.manage)
        self.reload()
        self.watcher = QFileSystemWatcher(window)
        self.debounce = QTimer(window)
        self.debounce.setSingleShot(True)
        self.debounce.timeout.connect(self._changed)
        self.watcher.directoryChanged.connect(lambda *_: self.debounce.start(200))
        self.watch()

    def watch(self):
        root = self.registry.root
        if root.is_dir() and str(root) not in self.watcher.directories():
            self.watcher.addPath(str(root))

    def _changed(self):
        if self._closing:
            return
        if self._changing or QApplication.activeModalWidget():
            self.debounce.start(450)
            return
        self.reload()
        self.watch()

    def shared(self, name, create):
        if name not in self.services:
            self.services[name] = create()
        return self.services[name]

    def available(self, key):
        return bool(self.entries.get(key, (None, False, None))[1])

    def badge(self, key, count):
        value = "" if type(count) is not int or count < 1 else "99+" if count > 99 else str(count)
        self.badges[key] = value
        if self.rail and key in self.rail.items:
            self.rail.items[key].badge = value
            self.rail.items[key].update()

    def reload(self, *, preserve_open=False):
        entries = {}
        for key in self.registry.keys():
            try:
                pkg, enabled = self.registry.read(key)
                entries[key] = (pkg.manifest, enabled, pkg.digest)
            except Exception:
                entries[key] = ({"name": key, "description": "文件缺失或校验不一致，已阻止运行。"}, None, "")
        entries = dict(
            sorted(entries.items(), key=lambda item: (item[1][0].get("ui", {}).get("order", 100), item[0]))
        )
        for key in list(self.opened):
            current = entries.get(key)
            if not current or not current[1] or current[2] != self.entries.get(key, (None, None, None))[2]:
                if preserve_open:
                    entries[key] = self.entries[key]
                elif not self._close_external_change(key):
                    entries[key] = (self.entries[key][0], None, "")
                    if hasattr(self, "debounce"):
                        self.debounce.start(1100)
        changed = entries != self.entries
        self.entries = entries
        if changed and (host := getattr(self.window, "ai", None)):
            host.catalog_changed()
        if changed and self.rail:
            self.rail.rebuild([(k, meta) for k, (meta, on, _) in entries.items() if on], self.launch)
            for key in self.rail.items:
                self.rail.items[key].badge = self.badges.get(key, "")
            self.rail.choose(self.active)
            self._prediction_buttons()
        if self.manager and changed:
            self.manager.rebuild()

    def _prediction_buttons(self):
        view = getattr(self.window, "prediction", None)
        if not hasattr(view, "plugin_actions"):
            return
        for b in self.actions.values():
            view.plugin_actions.removeWidget(b)
            b.hide()
            b.deleteLater()
        self.actions.clear()
        for key, (meta, on, _) in self.entries.items():
            ui = meta.get("ui", {})
            if not on or not ui.get("prediction"):
                continue
            button = _btn(
                view.plugin_actions, ui["prediction"], lambda k=key: self._from_prediction(k), "", ui["icon"]
            )
            button.setToolTip("在「" + meta["name"] + "」中打开当前盘")
            button.setStyleSheet(
                "QPushButton{color:#aec0dd;background:#282e3a;border:1px solid #414c60;padding:8px 13px;font-weight:600;} QPushButton:hover{background:#353f50;}"
            )
            self.actions[key] = button
        self.update_prediction()

    def update_prediction(self):
        view = getattr(self.window, "prediction", None)
        for key, button in self.actions.items():
            path = getattr(view, "path", None)
            formats = self.entries[key][0]["ui"].get("formats", [".3mf", ".gcode"])
            button.setVisible(
                bool(
                    path
                    and view.data
                    and not view.results.isHidden()
                    and Path(path).suffix.lower() in formats
                )
            )
        if hasattr(view, "intro"):
            view.intro.setVisible(not any(not b.isHidden() for b in self.actions.values()))

    def _from_prediction(self, key):
        payload = PluginContext(self.window, key).selection()
        if payload:
            self.launch(key, "prediction", payload)

    def _highlight(self, key):
        self.active = key
        if self.rail:
            self.rail.choose(key)
        if key:
            for attr in ("review_tab", "predict_tab"):
                btn = getattr(self.window, attr, None)
                if btn:
                    btn.setChecked(False)

    def leave(self):
        previous = self.opened.get(self.active)
        if previous is not None and hasattr(previous, "on_deactivate"):
            previous.on_deactivate()
        self._highlight(None)

    def _select(self, key, page):
        if self.active != key:
            self.leave()
        self._highlight(key)
        self.pages.setCurrentWidget(page)

    def manage(self):
        self.reload()
        if not self.manager:
            self.manager = Manager(self)
            if self.pages is not None:
                self.pages.addWidget(self.manager)
        self.manager.rebuild()
        if self.pages is None:
            self.manager.setWindowTitle("插件管理")
            self.manager.resize(790, 510)
            self.manager.show()
        else:
            self._select("@manage", self.manager)

    def _farm_dir(self):
        return desktop.home(self.window.root) / "插件数据" / "a1_local_farm"

    def _route_farm_page(self, key):
        # Only switch tabs. Never transfer a job, file path, credentials or dispatch request.
        if key not in ("a1_print_orders", "a1_print_queue"):
            return False
        import psutil
        folder = self._farm_dir()
        try:
            owner = int((folder / "管理会话.lock").read_text("utf8").splitlines()[0])
            if owner == os.getpid() or owner <= 0:
                return False
            process = psutil.Process(owner)
            if not process.is_running() or "--live" in process.cmdline():
                return False
            if not (folder / f".工作页-{owner}").is_file():
                return False
            (folder / f".切换-{owner}-{key}").touch()
        except (psutil.Error, OSError, ValueError, IndexError):
            return False
        if self.rail:
            self.rail.choose(self.active)
        return True

    def receive_farm_page(self):
        if self._closing or not {"a1_print_orders", "a1_print_queue"}.intersection(self.opened):
            return
        folder = self._farm_dir()
        for key in ("a1_print_orders", "a1_print_queue"):
            request = folder / f".切换-{os.getpid()}-{key}"
            try:
                stamp = request.stat().st_mtime
                request.unlink()
            except OSError:
                continue
            if 0 <= time.time() - stamp <= 60 and self.available(key) and self.launch(key):
                self.window.restore()

    def launch(self, key, action="open", payload=None, *, background=False):
        if self._closing:
            return False
        try:
            package, enabled = self.registry.read(key)
            if not enabled:
                raise ValueError("已停用")
            if self.entries.get(key, (None, None, None))[2] != package.digest:
                self.reload()
                if not self.available(key):
                    raise ValueError("插件已变化")
            api = package.manifest["api"]
            view = self.opened.get(key)
            if view is None:
                if not background and action == "open" and payload is None and self._route_farm_page(key):
                    return True
                context = PluginContext(self.window, key, api=api, manager=self)
                context.background = background
                view = package.open(context)
                if view is None:
                    return False
                if not isinstance(view, QWidget):
                    raise TypeError("插件需要返回 Qt 控件")
                if api == 2:
                    if self.pages is None:
                        raise ValueError("当前窗口没有工作区")
                    pane = QScrollArea()
                    pane.setFrameShape(QFrame.NoFrame)
                    pane.setStyleSheet("QScrollArea#workspaceView {border:0;background:transparent;}")
                    pane.setObjectName("workspaceView")
                    pane.viewport().setAutoFillBackground(False)
                    pane.setWidgetResizable(True)
                    pane.setWidget(view)
                    view.setAutoFillBackground(False)
                    self.pages.addWidget(pane)
                    self.containers[key] = pane
                else:
                    if not view.isWindow():
                        raise ValueError("旧版插件需返回独立窗口")
                    view.setAttribute(Qt.WA_DeleteOnClose)
                self.opened[key] = view
                if key in ("a1_print_orders", "a1_print_queue") and hasattr(self.window, "poll_reopen"):
                    try:
                        (self._farm_dir() / f".工作页-{os.getpid()}").touch()
                    except OSError:
                        pass
                view.destroyed.connect(lambda *_: self._forget(key, view))
            if background and api == 2:
                return True
            if api == 2:
                self._select(key, self.containers[key])
                if hasattr(view, "on_activate"):
                    view.on_activate(action, payload)
            else:
                if view.isMinimized():
                    view.showNormal()
                view.show()
                view.raise_()
                view.activateWindow()
                if self.rail:
                    self.rail.choose(self.active)
            return True
        except (Exception, SystemExit) as exc:
            if background:
                return False
            if self.rail:
                self.rail.choose(self.active)
            QMessageBox.warning(
                self.window,
                "插件未能打开",
                f"请核对插件是否启用、版本是否匹配或重新安装。错误类型 {type(exc).__name__}",
            )
            return False

    def _forget(self, key, view, *, background=False):
        if self.opened.get(key) is view:
            self.opened.pop(key, None)
            if key in ("a1_print_orders", "a1_print_queue") and not {"a1_print_orders", "a1_print_queue"}.intersection(self.opened):
                try:
                    (self._farm_dir() / f".工作页-{os.getpid()}").unlink(missing_ok=True)
                except OSError:
                    pass
            self.badges.pop(key, None)
            pane = self.containers.pop(key, None)
            if pane is not None and not self._closing:
                was_active = self.active == key
                if was_active and background:
                    self._highlight(None)
                self.pages.removeWidget(pane)
                pane.deleteLater()
                if was_active and background and hasattr(self.window, "switch"):
                    self.window.switch(False)
                elif was_active and not background:
                    self._highlight(None)
                    self.manage()

    def close_page(self, key, quiet=False, *, background=False):
        view = self.opened.get(key)
        if view is None:
            return True
        if hasattr(view, "can_close") and not view.can_close():
            if not quiet:
                QMessageBox.information(self.window, "正在处理", "请等当前操作完成后再关闭此工作页。")
            return False
        if not view.close():
            return False
        self._forget(key, view, background=background)
        self.badge(key, 0)
        if self.manager and not self._closing:
            self.manager.rebuild()
        return True

    def _close_external_change(self, key):
        # Another data library can change the same per-user registry. Never lose an in-use page.
        if self.background_change_block(key):
            return False
        if key in ("a1_print_queue", "a1_print_orders"):
            from .ai_updates import farm_change_block
            try:
                if farm_change_block(self, key):
                    return False
            except Exception:
                return False
        elif not hasattr(self.opened[key], "can_close"):
            return False
        return self.close_page(key, quiet=True, background=True)

    def background_change_block(self, key):
        if self._changing or self._closing:
            return "desktop_busy"
        view = self.opened.get(key)
        modal = QApplication.activeModalWidget()
        if view is not None and modal is not None and (modal is view or view.isAncestorOf(modal)):
            return "workspace_open"
        if self.manager and key in self.manager.pending:
            return "catalog_request_pending"
        if key in ("a1_print_queue", "a1_print_orders"):
            lock = self._farm_dir() / "管理会话.lock"
            if lock.exists():
                pid, _, _ = QLockFile(str(lock)).getLockInfo()
                if pid != os.getpid() or "a1_local_farm/workspace/2" not in self.services:
                    return "farm_session_other_window"
        return None

    def shutdown(self):
        for view in self.opened.values():
            if hasattr(view, "can_close") and not view.can_close():
                QMessageBox.information(self.window, "插件正在处理", "请等后台操作完成后再退出套件。")
                return False
        self._closing = True
        for key in list(self.opened):
            if not self.close_page(key):
                self._closing = False
                return False
        return True

    def install(self, parent=None, paths=None, *, expected=None):
        parent = parent or self.window
        if not paths:
            paths, _ = QFileDialog.getOpenFileNames(parent, "安装本机插件", "", "桌面插件 (*.a1plugin)")
        if not paths:
            return
        names = []
        self._changing = True
        try:
            for path in paths:
                package = path if isinstance(path, plugins.Package) else plugins.inspect_package(path)
                meta = package.manifest
                if expected and expected != package.key:
                    QMessageBox.warning(parent, "插件标识不同", "请选用同一插件的更新包。")
                    continue
                verb = "替换已安装的插件" if package.key in self.registry.keys() else "安装插件"
                if not question(
                    parent,
                    verb,
                    (
                        f"{meta['name']}    v{meta['version']}    ·    {meta['id']}\n{meta['description']}\n\n"
                        "插件以当前用户的权限运行，可读写文件、访问网络和系统凭据。请只安装你信任的来源。\n\n"
                        f"SHA-256\n{package.digest[:32]}\n{package.digest[32:]}\n\n确认{verb}？"
                    ),
                ):
                    continue
                if not self.close_page(package.key):
                    continue
                self.registry.install(package, package.digest)
                names.append(meta["name"])
        except Exception:
            QMessageBox.warning(parent, "未能安装", "请检查文件完整性、清单、接口版本和本机写入权限。")
        finally:
            self._changing = False
            self.watch()
            self.reload()
        if names and self.manager:
            self.manager.search.clear()
            if self.manager.mode != "catalog":
                self.manager.filter("all")
            self.manager.feedback_text("已安装 " + "、".join(names) + "，可从左侧导航直接打开。")

    def toggle(self, key, on):
        try:
            if not on and not self.close_page(key):
                return
            self.registry.enable(key, on)
        except Exception:
            QMessageBox.warning(self.window, "无法切换状态", "请检查本地文件和插件完整性。")
        finally:
            self.reload()
            if self.manager:
                self.manager.rebuild()

    def remove(self, key):
        if not self.close_page(key):
            return
        try:
            self.registry.uninstall(key)
        except Exception:
            QMessageBox.warning(self.window, "操作未完成", "请检查安装目录和本机写入权限。")
        self.reload()

    def details(self, key):
        meta, on, digest = self.entries[key]
        dlg = QMessageBox(self.window)
        dlg.setWindowTitle("插件详情")
        dlg.setTextFormat(Qt.PlainText)
        dlg.setText(meta["name"] + "   " + meta.get("version", ""))
        dlg.setInformativeText(
            f"{meta['description']}\n\n标识    {key}\n接口    v{meta.get('api', '—')}\n"
            f"类型    {'主窗口工作页' if meta.get('api') == 2 else '独立窗口'}\n\nSHA-256\n"
            + (digest[:32] + "\n" + digest[32:] if digest else "校验失败")
        )
        dlg.addButton("关闭", QMessageBox.AcceptRole)
        dlg.exec()
