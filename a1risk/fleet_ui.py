"""Switch local review libraries in place. Recorders and credentials stay per device."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QHeaderView, QLineEdit, QMenu, QMessageBox, QSizePolicy,
    QTabBar, QTableWidget, QTableWidgetItem, QWidget,
)

from . import bambu_cloud, desktop, fleet_recorders, studio_pairing
from .pairing_ui import edit_pairing
from .contributions import review_counts
from .desktop_ui import Form, button, label, layout


def _counts(paths):
    return {path: review_counts(path, with_contributed=True) for path in paths}


def _table():
    table = QTableWidget(0, 6)
    table.setAccessibleName("各台打印机的状态和复核数量")
    table.setHorizontalHeaderLabels(["设备", "连接地址", "打印状态", "待复核", "可贡献", "已贡献"])
    table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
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
    for col, width in ((0, 176), (1, 162), (3, 90), (4, 90), (5, 90)):
        table.setColumnWidth(col, width)
    for col in range(3):
        table.horizontalHeaderItem(col).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    table.horizontalHeaderItem(3).setToolTip("已结束且仍需核对结果或补齐切片等信息的记录")
    table.horizontalHeaderItem(4).setToolTip("已人工复核且尚无 GitHub 贡献回执的盘")
    table.horizontalHeaderItem(5).setToolTip("已有 GitHub 提交回执的盘，重复提交只计一次。未复核原件仍可待复核。")
    table.setStyleSheet("QHeaderView::section, QTableWidget::item {padding:0 9px;}")
    return table


class PrinterTabs(QTabBar):
    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.tabBarClicked.emit(self.currentIndex())
        elif key in (Qt.Key_Home, Qt.Key_End):
            self.setCurrentIndex(0 if key == Qt.Key_Home else self.count() - 1)
        else:
            super().keyPressEvent(event)


class PrinterBar(QWidget):
    """The printer choices occupy the summary line, even in an empty library."""

    def __init__(self, window):
        super().__init__()
        self.host = window
        row = layout(self, horizontal=True)
        label(row, "结果标注", "title")
        self.summary = label(row, "", "muted", wrap=True, stretch=1)
        self.current = label(row, "", "accent")
        self.tabs = PrinterTabs()
        self.tabs.setAccessibleName("选择打印机")
        self.tabs.setAccessibleDescription("用左右键选择，按回车切换，按 Esc 收起")
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.tabs.setCursor(Qt.PointingHandCursor)
        self.tabs.setStyleSheet("""
            QTabBar::tab { padding: 6px 12px; margin-right: 4px; border: 1px solid #373e49;
                           border-radius: 5px; background: #20242b; color: #bac4d2; }
            QTabBar::tab:hover { background: #292f38; color: white; }
            QTabBar::tab:selected { background: #2d3442; border-color: #617491; color: #e3eaf5; }
        """)
        self.tabs.tabBarClicked.connect(self.choose)
        row.addWidget(self.tabs, 1)
        self.manage = button(row, "管理设备", window.show_fleet, "link")
        self.toggle = button(row, "打印机切换", self.toggle_choices, "good")
        self.toggle.setCheckable(True)
        self.toggle.setToolTip("在这里切换打印机，采集和打印继续运行")
        self.collapse()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and not self.tabs.isHidden():
            self.collapse()
            self.toggle.setFocus()
        else:
            super().keyPressEvent(event)

    def identify(self, name, address):
        self.current.setText(self.current.fontMetrics().elidedText(name, Qt.ElideRight, 150))
        self.current.setToolTip(" · ".join(dict.fromkeys(filter(None, (name, address)))))

    def toggle_choices(self):
        if not self.tabs.isHidden():
            self.collapse()
            return
        while self.tabs.count():
            self.tabs.removeTab(0)
        paths = list(desktop.profiles(self.host.app_root))
        names = [desktop.profile_alias(p) or desktop.profile_host(p) or "主库" for p in paths]
        captions = [self.tabs.fontMetrics().elidedText(n, Qt.ElideRight, 142) for n in names]
        counts = Counter(captions)
        for path, name, caption in zip(paths, names, captions):
            address = desktop.profile_host(path) or "主库"
            if counts[caption] > 1:
                caption += " · " + address
            index = self.tabs.addTab(caption.replace("&", "&&"))
            self.tabs.setTabData(index, path)
            self.tabs.setTabToolTip(index, name if name == address else f"{name} · {address}")
        self.tabs.setCurrentIndex(paths.index(self.host.root) if self.host.root in paths else -1)
        self.summary.hide()
        self.current.hide()
        self.manage.show()
        self.tabs.show()
        self.toggle.setChecked(True)
        self.tabs.setFocus()

    def collapse(self):
        self.tabs.hide()
        self.manage.hide()
        self.summary.show()
        self.current.show()
        self.toggle.setChecked(False)

    def choose(self, index=None):
        path = self.tabs.tabData(self.tabs.currentIndex() if index is None else index)
        if path is not None:
            self.host.switch_printer(path)


def manage(window):
    root = window.root
    if not hasattr(window, "recorders"):
        window.recorders = fleet_recorders.Recorders(window)
    rec = window.recorders
    dlg = Form(window, "多机管理", cancel="关闭")
    dlg.setMinimumWidth(850)
    dlg.resize(960, 624)
    dlg.note(
        "右键设备可修改 IP 和配对码，或从本机 Studio 同步。手动关闭记录后暂停自动重试。"
    )
    totals = label(dlg.body, "正在统计本机记录…", "accent")
    listing = _table()
    dlg.body.addWidget(listing, 1)
    info = dlg.note("")
    paths = []
    running_by_path = {}
    hosts = {}
    counts = {}
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-counts")
    pending = None
    poll = QTimer(dlg)

    def show_counts():
        review = ready = submitted = unavailable = 0
        for row, path in enumerate(paths):
            pair = counts.get(path)
            if pair is not None:
                review += pair[0]
                ready += pair[1]
                submitted += pair[2]
            else:
                unavailable += 1
            for col, title, color in ((3, "待复核", "#d1ab78"), (4, "可贡献", "#aec0dd"),
                                      (5, "已贡献", "#9aafd1")):
                value = pair[col - 3] if pair is not None else None
                item = listing.item(row, col)
                item.setText(str(value) if value is not None else "…" if path not in counts else "—")
                item.setTextAlignment(Qt.AlignCenter)
                item.setForeground(QColor(color if value else "#97a5b7"))
                item.setToolTip(f"{title} {value} 条" if value is not None else
                                "正在统计" if path not in counts else "暂时无法读取，稍后自动重试")
        if any(path not in counts for path in paths):
            totals.setText("正在统计本机记录…")
        elif unavailable == len(paths):
            totals.setText("暂无可读取的统计，稍后自动重试")
        else:
            suffix = f"    ·    {unavailable} 台暂未计入" if unavailable else ""
            totals.setText(f"合计    待复核 {review} 条    ·    可贡献 {ready} 条    ·    已贡献 {submitted} 条{suffix}")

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
        starting = path in rec.pending
        running = running_by_path.get(path, False)
        start_btn.setEnabled(bool(path) and not running and not starting)
        start_btn.setText("正在启动…" if starting else "启动采集器")
        start_btn.setToolTip("此设备正在采集" if running else "使用所选设备原有的配对和记录设置")
        auto.setEnabled(bool(path))
        auto.setChecked(bool(path) and fleet_recorders.configured(path))
        if path:
            window.cameras.update_button(stream_btn, path, running_by_path[path])
            count = sum(running_by_path.values())
            hint = stream_btn.toolTip() if not stream_btn.isEnabled() else "双击设备可在结果标注中切换打印机。"
            if starting:
                stream_btn.setEnabled(False)
            detail = rec.status(path) if not running else ""
            info.setText(f"{count} 台正在采集    ·    {detail or hint}")

    def refresh():
        nonlocal pending
        rows = desktop.discover(root, fleet=True)
        selected = selected_path() or root
        scroll = listing.verticalScrollBar().value()
        listing.blockSignals(True)
        listing.setRowCount(len(rows["fleet"]))
        paths.clear()
        running_by_path.clear()
        hosts.clear()
        for p, host, running, stage, _, error, progress_text in rows["fleet"]:
            running_by_path[p] = running
            hosts[p] = host or ""
            desc = desktop.profile_alias(p) or ("主库" if not paths else "A1")
            status = "未采集" if host else "未连接"
            if not running and p in rec.pending:
                status = "正在启动…"
            elif not running and fleet_recorders.stopped(p):
                status = "已手动关闭"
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
            if fleet_recorders.configured(p):
                status += "\n自动重试已开"
            row = len(paths)
            listing.setRowHeight(row, max(44, 14 + 21 * (1 + status.count("\n"))))
            name = desc + ("（当前）" if p == root else "")
            for col, value in enumerate((name, host or "待配对", status, "", "", "")):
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

    def device_menu(point):
        row = listing.rowAt(point.y())
        if not 0 <= row < len(paths):
            return
        listing.setCurrentCell(row, 0)
        path = paths[row]
        host = hosts[path]
        name = listing.item(row, 0).text()
        menu = QMenu(dlg)
        try:
            menu.setToolTipsVisible(True)
            edit = menu.addAction("修改 IP 和配对码…")
            sync = menu.addAction("从本机 Studio 同步 IP 和配对码")
            auto_sync = menu.addAction("启动采集前自动同步 Studio")
            auto_sync.setCheckable(True)
            try:
                source = desktop.state(path).get("source")
            except (ValueError, OSError):
                QMessageBox.warning(dlg, "多机管理", "无法读取设备状态，请稍后重试。")
                return
            auto_sync.setChecked(studio_pairing.enabled(path, source))
            cloud = (path / bambu_cloud.SESSION).is_file()
            busy = running_by_path[path] or path in rec.pending
            if cloud:
                reason = "此档案仅支持拓竹账号连接"
            elif busy:
                reason = "采集中，请先停止该设备采集再修改配对"
            else:
                reason = ""
            edit.setEnabled(not reason)
            sync.setEnabled(not reason and bool(source))
            auto_sync.setEnabled(not cloud and bool(source))
            if reason:
                menu.addAction(reason).setEnabled(False)
            elif not source:
                sync.setToolTip("请先手动配对，确认设备身份。")
            auto_sync.setToolTip("只在这台设备启动采集时核对已保存的 Studio 配对，不影响当前采集。")
            menu.addSeparator()
            rename_action = menu.addAction("重命名")
            chosen = menu.exec(listing.viewport().mapToGlobal(point))
            if chosen is None or path not in paths:
                return
            listing.setCurrentCell(paths.index(path), 0)
            if chosen is rename_action:
                rename()
                return
            if chosen is auto_sync:
                try:
                    studio_pairing.set_enabled(path, source, auto_sync.isChecked())
                    rec.reset(path)
                    info.setText(f"{name}  ·  启动前自动同步已{'开启' if auto_sync.isChecked() else '关闭'}")
                except (ValueError, OSError):
                    QMessageBox.warning(dlg, "自动同步", "设置未保存，请检查本机配对和数据目录。")
                return
            if chosen not in (edit, sync):
                return
            if running_by_path[path] or path in rec.pending or host != hosts[path]:
                QMessageBox.information(dlg, "多机管理", "采集状态或地址已变化，请重新选择。")
                return
            result = edit_pairing(dlg, rec, path, name, host, sync=chosen is sync)
            refresh()
            if result:
                info.setText(f"{name}  ·  {result}  ·  已核对设备身份及实时状态，配对已更新。")
        finally:
            menu.deleteLater()

    def start_selected():
        path = selected_path()
        if not path or running_by_path[path] or path in rec.pending:
            return
        paused = fleet_recorders.stopped(path)
        cloud = (path / bambu_cloud.SESSION).is_file()
        if paused or cloud:
            name = listing.item(listing.currentRow(), 0).text()
            detail = ("仅订阅云端状态，不获取切片或录像。" if cloud else
                      "沿用之前的切片监听和录像设置。")
            if QMessageBox.question(dlg, "启动采集器", f"确认恢复「{name}」的记录？{detail}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        rec.request(path, resume=paused)

    def change_auto(checked):
        path = selected_path()
        if not path:
            return
        try:
            fleet_recorders.configure(path, checked)
            rec.reset(path)
        except (ValueError, OSError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "无法保存设置，请检查数据目录。"
            QMessageBox.warning(dlg, "自动重试启动采集", message)
        refresh()

    def toggle_stream():
        path = selected_path()
        if path:
            window.cameras.toggle(dlg, path, running_by_path[path])

    def launch(path):
        dlg.accept()
        window.switch_printer(path)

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
    start_btn = button(controls, "启动采集器", start_selected, "primary")
    auto = QCheckBox("自动重试启动采集")
    auto.setToolTip("套件运行时自动启动本机记录，失败后逐步延长重试间隔，最长 5 分钟。取消勾选不会停止采集。")
    auto.clicked.connect(change_auto)
    controls.addWidget(auto)
    button(controls, "切换到此机", choose)
    rename_btn = button(controls, "重命名", rename)
    stream_btn = button(controls, "开启串流", toggle_stream, "good")
    controls.addStretch()
    button(controls, "释放空间", lambda: window.clean_recordings(dlg), "good").setToolTip(
        "查看所有设备的本地录像，选择并确认后才会删除"
    )
    dlg.note("添加另一台打印机")
    host = QLineEdit()
    host.setPlaceholderText("填写新 A1 的局域网 IPv4 地址，切换后再输入访问码")
    actions = layout(horizontal=True)
    dlg.body.addLayout(actions)
    actions.addWidget(host, 1)
    button(actions, "添加 A1", add, "primary")
    listing.setContextMenuPolicy(Qt.CustomContextMenu)
    listing.customContextMenuRequested.connect(device_menu)
    listing.itemDoubleClicked.connect(lambda _: choose())
    listing.currentCellChanged.connect(update_actions)
    window.cameras.changed.connect(update_actions)
    rec.changed.connect(refresh)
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
        rec.changed.disconnect(refresh)
        window.cameras.changed.disconnect(update_actions)
        window.cameras.close_all(dlg)
