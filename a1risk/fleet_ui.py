"""Each device owns its window, worker process, private library and credentials."""

import os
import subprocess
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import QListWidget, QMessageBox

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
    dlg = Form(window, "多机管理")
    dlg.resize(640, 465)
    dlg.note(
        "每台 A1 使用独立窗口、样本库和采集进程。打开其他设备不会停止当前采集。标注、预测和贡献只使用所在窗口的样本库。"
    )
    listing = QListWidget()
    dlg.body.addWidget(listing, 1)
    info = dlg.note("")
    paths = []

    def refresh():
        rows = desktop.discover(root, fleet=True)
        index = listing.currentRow()
        selected = paths[index] if index >= 0 else root
        listing.clear()
        paths.clear()
        count = 0
        for p, host, running, stage, progress, error in rows["fleet"]:
            desc = "主库" if not paths else "A1"
            status = "未采集" if host else "未连接"
            if running:
                count += 1
                status = {
                    "ready": "等待下一单",
                    "printing": f"打印中 {progress or 0}%",
                    "collecting": "归档中",
                    "pairing": "正在连接",
                }.get(stage, "采集中")
                if error:
                    status += " · 请查看设备提示"
            listing.addItem(
                f"  {desc}    {host or '待配对'}     ·     {status}"
                + ("    ·    当前窗口" if p == root else "")
            )
            paths.append(p)
        listing.setCurrentRow(paths.index(selected) if selected in paths else 0)
        info.setText(f"{count} 台正在采集    ·    双击打开设备窗口，在对应窗口连接或停止采集。")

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

    host = dlg.field("新 A1 的局域网 IPv4 地址")
    host.setPlaceholderText("填写地址后点「添加 A1」，在新窗口连接并输入访问码")
    actions = layout(horizontal=True)
    dlg.body.addLayout(actions)
    button(actions, "打开所选设备", choose)
    button(actions, "添加 A1", add, "primary")
    listing.itemDoubleClicked.connect(lambda _: choose())
    refresh()
    timer = QTimer(dlg)
    timer.timeout.connect(refresh)
    timer.start(6000)
    dlg.exec()
