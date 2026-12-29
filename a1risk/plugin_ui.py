"""Explicit local install and user-initiated launch. Extensions run as trusted desktop code."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from . import desktop, plugins, recording
from .forecast import forecast
from .store import open_store


class PluginContext:
    api = plugins.API

    def __init__(self, window, key):
        self.window = window
        self.profile_dir = Path(window.root)
        self.data_dir = desktop.home(self.profile_dir) / "插件数据" / plugins._check_id(key)

    def profiles(self):
        items = []
        for root in desktop.profiles(self.profile_dir):
            try:
                live = desktop.state(root)
                updated = (root / "连续采集.json").stat().st_mtime
                report = live.get("report") or {}
                if not isinstance(report, dict):
                    report = {}
            except (OSError, ValueError, AttributeError):
                live, updated, report = {}, 0, {}
            items.append({
                "path": root, "alias": desktop.profile_alias(root), "active": root == self.profile_dir,
                "host": live.get("host") or desktop.profile_host(root) or "",
                "source": live.get("source", ""), "stage": live.get("stage", ""),
                "updated": updated, "report": report, "run": live.get("run"),
            })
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


class Extensions:
    def __init__(self, window, button, registry=None):
        self.window, self.registry = window, registry or plugins.Registry()
        self.opened = {}
        self.menu = QMenu(button)
        self.menu.aboutToShow.connect(self.populate)
        button.setMenu(self.menu)
        button.setToolTip("安装、启停与打开本机插件")

    def populate(self):
        self.menu.clear()
        for key in self.registry.keys():
            try:
                package, enabled = self.registry.read(key)
            except Exception:
                self.menu.addAction(key + "（需修复）").setEnabled(False)
                continue
            if enabled:
                self.menu.addAction(package.manifest["name"], lambda _=False, k=key: self.launch(k))
        if self.menu.actions():
            self.menu.addSeparator()
        self.menu.addAction("管理本机插件…", self.manage)
        self.menu.addAction("从文件安装…", self.install)

    def launch(self, key):
        try:
            win = self.opened.get(key)
            if win is None:
                win = self.registry.launch(key, PluginContext(self.window, key))
                if win is None:
                    return
                if not isinstance(win, QWidget) or not win.isWindow():
                    raise ValueError("插件入口需要返回一个独立窗口")
                win.setAttribute(Qt.WA_DeleteOnClose)
                self.opened[key] = win
                win.destroyed.connect(lambda *_: self.opened.pop(key, None))
            if win.isMinimized():
                win.showNormal()
            win.show()
            win.raise_()
            win.activateWindow()
        except (Exception, SystemExit) as exc:
            QMessageBox.warning(self.window, "插件未能启动",
                                f"请检查插件版本或重新安装。错误类型 {type(exc).__name__}")

    def idle(self, key, parent):
        if key not in self.opened:
            return True
        QMessageBox.information(parent, "插件正在运行", "请先关闭该插件窗口，再执行此操作。")
        return False

    def install(self, checked=False, parent=None):
        parent = parent or self.window
        path, _ = QFileDialog.getOpenFileName(parent, "选择本机插件", "", "桌面插件 (*.a1plugin)")
        if not path:
            return
        try:
            package = plugins.inspect_package(path)
            if not self.idle(package.key, parent):
                return
            meta = package.manifest
            verb = "替换已安装的同名插件" if package.key in self.registry.keys() else "安装插件"
            if not question(parent, verb, (
                f"{meta['name']}  v{meta['version']}  ·  {meta['id']}\n{meta['description']}\n\n"
                "插件在本机以你的权限运行，能够读写文件、使用网络及访问系统凭据。"
                "仅安装你完全信任的代码。安装后需从菜单手动打开。\n\n"
                f"SHA-256\n{package.digest[:32]}\n{package.digest[32:]}\n\n确认{verb}？"
            )):
                return
            self.registry.install(package, package.digest)
            QMessageBox.information(parent, "安装完成", "从主窗口的「插件」菜单打开。")
        except Exception:
            QMessageBox.warning(parent, "未能安装", "请检查文件完整性、清单、接口版本和本机写入权限。")

    def manage(self):
        dialog = QDialog(self.window)
        dialog.setWindowTitle("本机插件")
        dialog.resize(515, 370)
        box = QVBoxLayout(dialog)
        box.setContentsMargins(20, 20, 20, 20)
        box.setSpacing(12)
        box.addWidget(QLabel("插件只在手动打开时运行。卸载会保留插件数据。"))
        listing = QListWidget()
        box.addWidget(listing)
        note = QLabel()
        note.setWordWrap(True)
        note.setTextFormat(Qt.PlainText)
        note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(note)
        row = QHBoxLayout()
        box.addLayout(row)
        install, toggle, remove, close = [QPushButton(x) for x in ("从文件安装", "停用", "卸载", "完成")]
        for item in (install, toggle, remove, close):
            row.addWidget(item)

        def detail():
            item = listing.currentItem()
            value = item.data(Qt.UserRole) if item else None
            remove.setEnabled(bool(value))
            toggle.setEnabled(bool(value and value[1] is not None))
            toggle.setText("停用" if not value or value[1] else "启用")
            note.setText(value[2] if value else "尚未安装插件。请选择来源可信的 .a1plugin 文件。")

        def reload_list():
            listing.clear()
            for key in self.registry.keys():
                try:
                    package, enabled = self.registry.read(key)
                    m = package.manifest
                    state = "已启用" if enabled else "已停用"
                    text = f"{m['name']}   {m['version']}  ·  {state}"
                    info = f"{key}\n{m['description']}\nSHA-256  {package.digest[:32]}\n{package.digest[32:]}"
                except Exception:
                    text, info, enabled = key, "安装内容异常，已阻止加载。请卸载或重新安装。", None
                entry = QListWidgetItem(text)
                entry.setData(Qt.UserRole, (key, enabled, info))
                listing.addItem(entry)
            listing.setCurrentRow(0)
            detail()

        def change(delete):
            key, enabled, _ = listing.currentItem().data(Qt.UserRole)
            if not self.idle(key, dialog):
                return
            try:
                if delete:
                    if question(dialog, "卸载本机插件", f"确定卸载 {key}？本地数据将保留。"):
                        self.registry.uninstall(key)
                else:
                    self.registry.enable(key, not enabled)
            except Exception:
                QMessageBox.warning(dialog, "操作未完成", "请检查插件完整性和写入权限。")
            reload_list()

        listing.currentRowChanged.connect(detail)
        install.clicked.connect(lambda: (self.install(parent=dialog), reload_list()))
        toggle.clicked.connect(lambda: change(False))
        remove.clicked.connect(lambda: change(True))
        close.clicked.connect(dialog.accept)
        reload_list()
        dialog.exec()
        dialog.deleteLater()
