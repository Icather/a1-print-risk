"""Each device owns its window, worker process, private library and credentials."""

import os
import subprocess
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import QLineEdit, QListWidget, QMessageBox

from . import desktop
from .desktop_ui import Form, button, layout


def open_profile(path):
    args = [] if getattr(sys, "frozen", False) else ["-m", "a1risk.portable"]
    args.extend(["--data", str(path)])
    if getattr(sys, "frozen", False):
        # The new window must outlive the PyInstaller process that opened it.
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        subprocess.Popen(
            [sys.executable, *args], env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    elif not QProcess.startDetached(sys.executable, args)[0]:
        raise ValueError("无法打开设备窗口")


def manage(window):
    root = window.root
    dlg = Form(window, "多机管理", cancel="关闭")
    dlg.resize(850, 500)
    dlg.note(
        "每台 A1 独立采集。重命名只改本机显示名称。空闲串流只在本机显示，开始打印时自动关闭。"
    )
    listing = QListWidget()
    dlg.body.addWidget(listing, 1)
    info = dlg.note("")
    paths = []
    running_by_path = {}

    def selected_path():
        index = listing.currentRow()
        return paths[index] if 0 <= index < len(paths) else None

    def update_actions():
        path = selected_path()
        rename_btn.setEnabled(bool(path))
        stream_btn.setEnabled(bool(path))
        if path:
            window.cameras.update_button(stream_btn, path, running_by_path[path])
            count = sum(running_by_path.values())
            hint = stream_btn.toolTip() if not stream_btn.isEnabled() else "双击列表可打开对应设备窗口。"
            info.setText(f"{count} 台正在采集    ·    {hint}")

    def refresh():
        rows = desktop.discover(root, fleet=True)
        selected = selected_path() or root
        listing.blockSignals(True)
        listing.clear()
        paths.clear()
        running_by_path.clear()
        for p, host, running, stage, _, error, progress_text in rows["fleet"]:
            running_by_path[p] = running
            desc = desktop.profile_alias(p) or ("主库" if not paths else "A1")
            status = "未采集" if host else "未连接"
            if running:
                status = {
                    "ready": "等待下一单",
                    "printing": f"打印中 {progress_text}",
                    "collecting": "归档中",
                    "pairing": "正在连接",
                }.get(stage, "采集中")
                notice = rows.get("camera_warnings", {}).get(p)
                if notice:
                    status += " · " + notice
                if error:
                    status += " · 请查看设备提示"
            listing.addItem(
                f"  {desc}    {host or '待配对'}     ·     {status}"
                + ("    ·    当前窗口" if p == root else "")
            )
            item = listing.item(listing.count() - 1)
            item.setToolTip(item.text())
            paths.append(p)
        listing.setCurrentRow(paths.index(selected) if selected in paths else 0)
        listing.blockSignals(False)
        update_actions()

    def rename():
        path = selected_path()
        if path is None:
            return
        edit = Form(dlg, "重命名打印机")
        edit.note(listing.currentItem().text().strip())
        name = edit.field("本机显示名称 · 最多 24 个字符", desktop.profile_alias(path))
        name.setPlaceholderText("留空恢复默认名称")
        name.selectAll()
        name.setFocus()
        edit.note("留空可恢复默认名称。改名不会更改打印机设置、配对信息、数据目录或已有记录。")
        if not edit.confirm("保存名称"):
            return
        try:
            desktop.rename_profile(path, name.text())
        except (ValueError, OSError) as exc:
            QMessageBox.warning(dlg, "无法重命名", str(exc))
            return
        if path == root:
            window.update_identity()
        if path in window.cameras.windows:
            window.cameras.windows[path].set_name()
        refresh()

    def toggle_stream():
        path = selected_path()
        if path:
            window.cameras.toggle(dlg, path, running_by_path[path])

    def launch(path):
        try:
            if path != root:
                open_profile(path)
            dlg.accept()
        except (ValueError, OSError):
            QMessageBox.warning(dlg, "多机管理", "未能打开设备窗口，请检查程序和数据目录。")

    def choose():
        if listing.currentRow() >= 0:
            launch(paths[listing.currentRow()])

    def add():
        try:
            path = desktop.new_profile(root, host.text().strip())
        except (ValueError, OSError) as exc:
            QMessageBox.warning(dlg, "无法添加设备", str(exc))
            return
        launch(path)

    controls = layout(horizontal=True, gap=8)
    dlg.body.addLayout(controls)
    button(controls, "打开所选设备", choose)
    rename_btn = button(controls, "重命名", rename)
    stream_btn = button(controls, "开启串流", toggle_stream, "good")
    controls.addStretch()
    dlg.note("添加另一台打印机")
    host = QLineEdit()
    host.setPlaceholderText("填写新 A1 的局域网 IPv4 地址，打开对应窗口后再输入访问码")
    actions = layout(horizontal=True)
    dlg.body.addLayout(actions)
    actions.addWidget(host, 1)
    button(actions, "添加 A1", add, "primary")
    listing.itemDoubleClicked.connect(lambda _: choose())
    listing.currentRowChanged.connect(update_actions)
    window.cameras.changed.connect(update_actions)
    refresh()
    timer = QTimer(dlg)
    timer.timeout.connect(refresh)
    timer.start(6000)
    try:
        dlg.exec()
    finally:
        timer.stop()
        window.cameras.changed.disconnect(update_actions)
        window.cameras.close_all(dlg)
