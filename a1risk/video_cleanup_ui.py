"""Explicit selection and confirmation for the desktop-only cleanup operation."""
from collections import Counter
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHeaderView, QMessageBox, QTableWidget, QTableWidgetItem,
)

from .desktop_ui import button, label, layout


def size(value):
    return f"{value / 2**30:.2f} GiB" if value >= 2**30 else f"{value / 2**20:.1f} MiB"


def totals(items):
    drives = Counter()
    for item in items:
        drives[item.path.drive or "本地"] += item.size
    return "    ".join(f"{key}  {size(n)}" for key, n in sorted(drives.items()))


class Cleanup(QDialog):
    def __init__(self, parent, videos):
        super().__init__(parent)
        self.videos = videos
        self.setWindowTitle("释放空间 · 本地录像")
        bounds = self.screen().availableGeometry()
        self.resize(min(945, bounds.width() - 48), min(660, bounds.height() - 48))
        box = layout(self, margin=20, gap=12)
        label(box, "清理已归档录像", "brand")
        label(box, f"全部设备共 {len(videos)} 段可清理    {totals(videos)}", "muted", True)
        label(box, "保留打印条目、切片、逐层记录和标注。录像未上传 GitHub，永久删除后无法从套件恢复。", "warn", True)
        bar = layout(horizontal=True)
        box.addLayout(bar)
        self.drive = QComboBox()
        self.drive.addItem("所有磁盘", "")
        for drive in sorted({v.path.drive for v in videos if v.path.drive}):
            self.drive.addItem(drive, drive)
        bar.addWidget(self.drive)
        button(bar, "只选已复核成功", lambda: self.mark("good"))
        button(bar, "全选当前列表", lambda: self.mark("all"))
        button(bar, "取消选择", lambda: self.mark("none"), "link")
        bar.addStretch()
        self.table = t = QTableWidget(0, 6)
        t.setHorizontalHeaderLabels(["磁盘", "时间", "设备", "人工复核", "大小", "切片信息 / 任务号"])
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setAlternatingRowColors(True)
        t.setWordWrap(False)
        t.setStyleSheet("""
            QTableWidget { background:white; alternate-background-color:#f3f8f7;
                gridline-color:#e1ebe8; border:1px solid #d0dedb;
                selection-color:#11483f; selection-background-color:#d4f1e9; }
            QTableWidget::item { padding:3px 6px; }
            QHeaderView::section { background:#e6f2ef; color:#254942; padding:6px;
                border:none; border-bottom:1px solid #c6ddd7; font-weight:600; }
        """)
        t.verticalHeader().setDefaultSectionSize(34)
        t.verticalHeader().hide()
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        box.addWidget(t, 1)
        label(box, "仅列出已结束、文件可用且未共用的当前归档。打印中、归档中、终态缺失和相机暂存均跳过。切换磁盘会清空选择。", "muted", True)
        foot = layout(horizontal=True)
        box.addLayout(foot)
        self.summary = label(foot, "", stretch=1)
        button(foot, "取消", self.reject)
        self.remove = button(foot, "删除所选录像…", self.ask, "primary")
        self.remove.setAutoDefault(False)
        self.drive.currentIndexChanged.connect(self.populate)
        t.itemChanged.connect(self.update_total)
        self.populate()

    def populate(self):
        drive = self.drive.currentData()
        self.rows = [v for v in self.videos if not drive or v.path.drive == drive]
        t = self.table
        t.blockSignals(True)
        t.setRowCount(len(self.rows))
        for i, item in enumerate(self.rows):
            try:
                when = datetime.fromisoformat(item.date).astimezone().strftime("%Y-%m-%d %H:%M")
            except ValueError:
                when = "时间待确认"
            verdict = {"visibly_complete": "外观完成", "defect": "有瑕疵", "visible_failure": "炸单",
                       "unknown": "无法判断"}.get(item.verdict, "待复核")
            for col, text in enumerate((item.path.drive, when, item.device, verdict, size(item.size), item.description)):
                cell = QTableWidgetItem(text)
                cell.setToolTip(str(item.path) if col == 0 else text)
                if col == 0:
                    cell.setCheckState(Qt.Unchecked)
                t.setItem(i, col, cell)
        t.blockSignals(False)
        self.update_total()

    def mark(self, mode):
        self.table.blockSignals(True)
        for i, v in enumerate(self.rows):
            good = v.verdict == "visibly_complete" and v.state == "completed"
            selected = mode == "all" or (mode == "good" and good)
            self.table.item(i, 0).setCheckState(Qt.Checked if selected else Qt.Unchecked)
        self.table.blockSignals(False)
        self.update_total()

    def update_total(self):
        self.chosen = [v for i, v in enumerate(self.rows) if self.table.item(i, 0).checkState() == Qt.Checked]
        self.remove.setEnabled(bool(self.chosen))
        self.summary.setText(f"已选 {len(self.chosen)} 段    {totals(self.chosen)}")

    def ask(self):
        if not self.chosen:
            return
        extra = sum(v.verdict != "visibly_complete" or v.state != "completed" for v in self.chosen)
        warning = f"其中 {extra} 段含异常或尚未确认成功。\n" if extra else ""
        message = (f"永久删除这 {len(self.chosen)} 段本地录像？\n{totals(self.chosen)}\n{warning}\n"
                   "不经过回收站，也没有 GitHub 录像备份。打印记录和标注将保留。")
        if QMessageBox.warning(self, "最后确认", message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.accept()


def clean_videos(root, parent=None):
    from concurrent.futures import ThreadPoolExecutor
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QProgressDialog
    from .video_cleanup import release, scan

    try:
        videos = scan(root)
        if not videos:
            QMessageBox.information(parent, "释放空间", "没有可清理的已归档录像。当前跟拍和未完成任务已跳过。")
            return
        dialog = Cleanup(parent, videos)
        if parent is None:
            rect = min((s.availableGeometry() for s in QApplication.screens()),
                       key=lambda r: (r.top(), -r.right()))
            dialog.resize(min(dialog.width(), rect.width() - 32), min(dialog.height(), rect.height() - 32))
            dialog.move(rect.center() - dialog.rect().center())
        if dialog.exec() != QDialog.Accepted:
            return
        chosen = dialog.chosen
        progress = QProgressDialog("正在核对归档摘要…", "停止后续清理", 0, len(chosen), parent)
        progress.setWindowTitle("释放空间")
        progress.setMinimumWidth(425)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.move(dialog.pos())
        progress.setWindowModality(Qt.ApplicationModal)
        removed, skipped = [], []
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = iter(chosen)
            jobs = []

            def advance():
                if jobs:
                    if not jobs[0].done():
                        return
                    ok, bad = jobs.pop().result()
                    removed.extend(ok)
                    skipped.extend(bad)
                item = next(pending, None)
                if not item or progress.wasCanceled():
                    timer.stop()
                    progress.accept()
                    return
                progress.setValue(len(removed) + len(skipped))
                progress.setLabelText(f"正在校验并清理第 {len(removed)+len(skipped)+1} / {len(chosen)} 段 · {size(item.size)}")
                jobs.append(pool.submit(release, root, [item]))

            timer = QTimer(progress)
            timer.timeout.connect(advance)
            timer.start(80)
            progress.exec()
            timer.stop()
            if jobs:
                ok, bad = jobs[0].result()
                removed.extend(ok)
                skipped.extend(bad)
        message = f"已删除 {len(removed)} 段    {totals(removed)}\n未删除 {len(chosen)-len(removed)} 段。"
        if skipped:
            message += "\n" + "\n".join(f"{v.device} · {v.run}  {reason}" for v, reason in skipped[:5])
        QMessageBox.information(dialog, "清理结果", message)
    except Exception as exc:
        QMessageBox.warning(parent, "清理未完成", f"请重新扫描并核对剩余录像。\n{str(exc)[:240]}")
