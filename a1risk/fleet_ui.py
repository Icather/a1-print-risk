"""Each device owns its window, worker process, private library and credentials."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QProcess, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QLineEdit, QMessageBox, QTableWidget, QTableWidgetItem,
)

from . import desktop
from .contributions import review_counts
from .desktop_ui import Form, button, label, layout


def _counts(paths):
    return {path: review_counts(path) for path in paths}


def _table():
    table = QTableWidget(0, 5)
    table.setAccessibleName("各台打印机的状态和复核数量")
    table.setHorizontalHeaderLabels(["设备", "连接地址", "打印状态", "待复核", "可贡献"])
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    head = table.horizontalHeader()
    head.setHighlightSections(False)
    head.setSectionsClickable(False)
    head.setSectionResizeMode(QHeaderView.Fixed)
    head.setSectionResizeMode(2, QHeaderView.Stretch)
    head.setFixedHeight(34)
    for col, width in ((0, 176), (1, 162), (3, 90), (4, 90)):
        table.setColumnWidth(col, width)
    for col in range(3):
        table.horizontalHeaderItem(col).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    table.horizontalHeaderItem(3).setToolTip("已结束且仍需核对结果或补齐切片等信息的记录")
    table.horizontalHeaderItem(4).setToolTip("符合贡献条件的人工复核记录，包括已提交的记录")
    table.setStyleSheet("""
        QTableWidget { border:1px solid #dce6e2; background:white; outline:none;
                       selection-background-color:#def3eb; selection-color:#075e4c; }
        QHeaderView::section { background:#eff5f3; padding:0 9px; border:none;
                               font-weight:600; color:#466460; }
        QTableWidget::item { border-bottom:1px solid #edf3f1; padding:0 9px; }
    """)
    return table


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
    dlg.setMinimumWidth(850)
    dlg.resize(960, 624)
    dlg.note(
        "每台 A1 独立采集。重命名只改本机显示名称。空闲串流只在本机显示，开始打印时自动关闭。"
    )
    totals = label(dlg.body, "正在统计本机记录…", "accent")
    listing = _table()
    dlg.body.addWidget(listing, 1)
    info = dlg.note("")
    paths = []
    running_by_path = {}
    counts = {}
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-counts")
    pending = None
    poll = QTimer(dlg)

    def show_counts():
        review = ready = unavailable = 0
        for row, path in enumerate(paths):
            pair = counts.get(path)
            if pair is not None:
                review += pair[0]
                ready += pair[1]
            else:
                unavailable += 1
            for col, title, color in ((3, "待复核", "#995413"), (4, "可贡献", "#00745e")):
                value = pair[col - 3] if pair is not None else None
                item = listing.item(row, col)
                item.setText(str(value) if value is not None else "…" if path not in counts else "—")
                item.setTextAlignment(Qt.AlignCenter)
                item.setForeground(QColor(color if value else "#708884"))
                item.setToolTip(f"{title} {value} 条" if value is not None else
                                "正在统计" if path not in counts else "暂时无法读取，稍后自动重试")
        if any(path not in counts for path in paths):
            totals.setText("正在统计本机记录…")
        elif unavailable == len(paths):
            totals.setText("暂无可读取的统计，稍后自动重试")
        else:
            suffix = f"    ·    {unavailable} 台暂未计入" if unavailable else ""
            totals.setText(f"合计    待复核 {review} 条    ·    可贡献 {ready} 条{suffix}")

    def receive_counts():
        nonlocal pending, counts
        if pending is not None and pending.done():
            poll.stop()
            counts = pending.result()
            pending = None
            show_counts()

    poll.timeout.connect(receive_counts)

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
        nonlocal pending
        rows = desktop.discover(root, fleet=True)
        selected = selected_path() or root
        scroll = listing.verticalScrollBar().value()
        listing.blockSignals(True)
        listing.setRowCount(len(rows["fleet"]))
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
                if notice or error:
                    status += "\n" + (notice or "请查看设备提示")
            row = len(paths)
            listing.setRowHeight(row, 56 if "\n" in status else 44)
            name = desc + ("（当前）" if p == root else "")
            for col, value in enumerate((name, host or "待配对", status, "", "")):
                item = listing.item(row, col)
                if item is None:
                    item = QTableWidgetItem()
                    listing.setItem(row, col, item)
                item.setText(value)
                item.setToolTip(value)
            paths.append(p)
        show_counts()
        listing.setCurrentCell(paths.index(selected) if selected in paths else 0, 0)
        listing.verticalScrollBar().setValue(scroll)
        listing.blockSignals(False)
        update_actions()
        if pending is None:
            pending = executor.submit(_counts, tuple(paths))
            poll.start(80)

    def rename():
        path = selected_path()
        if path is None:
            return
        edit = Form(dlg, "重命名打印机")
        edit.note(listing.item(listing.currentRow(), 0).text())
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
    button(controls, "释放空间", lambda: window.clean_recordings(dlg), "good").setToolTip(
        "查看所有设备的本地录像，选择并确认后才会删除"
    )
    dlg.note("添加另一台打印机")
    host = QLineEdit()
    host.setPlaceholderText("填写新 A1 的局域网 IPv4 地址，打开对应窗口后再输入访问码")
    actions = layout(horizontal=True)
    dlg.body.addLayout(actions)
    actions.addWidget(host, 1)
    button(actions, "添加 A1", add, "primary")
    listing.itemDoubleClicked.connect(lambda _: choose())
    listing.currentCellChanged.connect(update_actions)
    window.cameras.changed.connect(update_actions)
    refresh()
    timer = QTimer(dlg)
    timer.timeout.connect(refresh)
    timer.start(6000)
    try:
        dlg.exec()
    finally:
        timer.stop()
        poll.stop()
        executor.shutdown(wait=False, cancel_futures=True)
        window.cameras.changed.disconnect(update_actions)
        window.cameras.close_all(dlg)
