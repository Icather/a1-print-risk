"""Local, read-only timeline for a single print. No video or slice required."""

import csv
from datetime import datetime, timezone

from PySide6.QtCore import QAbstractTableModel, Qt
from PySide6.QtWidgets import QAbstractItemView, QFileDialog, QMessageBox, QSpinBox, QTableView

from .desktop_ui import Form, button, label, layout

COLUMNS = (
    ("layer", "层号"), ("received_ms", "本机接收时间"), ("speed_pct", "速度倍率"),
    ("speed_level", "档位"), ("state", "状态"), ("nozzle_c", "喷嘴 °C"),
    ("nozzle_target_c", "目标 °C"), ("bed_c", "热床 °C"), ("bed_target_c", "目标 °C"),
    ("progress_pct", "进度"), ("remaining_min", "剩余分钟"),
)


def format_cell(key, value):
    if value is None:
        return "—"
    if key == "received_ms":
        return datetime.fromtimestamp(value / 1000).strftime("%H:%M:%S.%f")[:-3]
    if key == "state":
        return "暂停" if value == "PAUSE" else "打印"
    if key.endswith("_pct"):
        return f"{value}%"
    return f"{value:g}"


class Events(QAbstractTableModel):
    def __init__(self, rows, parent):
        super().__init__(parent)
        self.rows = self.visible = rows
        self.layers = {}
        for row in rows:
            self.layers.setdefault(row["layer"], []).append(row)

    def filter_layer(self, layer):
        self.beginResetModel()
        self.visible = self.layers.get(layer, []) if layer else self.rows
        self.endResetModel()

    def rowCount(self, parent=None):
        return len(self.visible)

    def columnCount(self, parent=None):
        return len(COLUMNS)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role == Qt.DisplayRole:
            key = COLUMNS[index.column()][0]
            return format_cell(key, self.visible[index.row()][key])
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section][1]


class LayerHistory(Form):
    def __init__(self, parent, rows):
        super().__init__(parent, "逐层记录  ·  本机数据", cancel="关闭")
        self.table = QTableView()
        self.events = Events(rows, self.table)
        self.resize(min(1060, self.screen().availableGeometry().width() - 50), 545)
        controls = layout(horizontal=True)
        self.body.addLayout(controls)
        label(controls, "筛选层号", "muted")
        self.layer = QSpinBox()
        self.layer.setRange(0, 50000)
        self.layer.setSpecialValueText("全部层")
        self.layer.setKeyboardTracking(False)
        self.layer.setMinimumWidth(108)
        self.layer.setAccessibleName("筛选层号，0 显示全部层")
        controls.addWidget(self.layer)
        button(controls, "全部", lambda: self.layer.setValue(0), "link")
        self.summary = label(controls, "", "accent", True, 1)
        self.table.setModel(self.events)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        for i, width in enumerate((60, 130, 90, 55, 65, 84, 84, 84, 84, 65, 90)):
            self.table.setColumnWidth(i, width)
        self.body.addWidget(self.table, 1)
        self.note("按接收顺序显示打开时的记录。倍率来自设备上报，非喷头瞬时速度。"
                  "换层、倍率、暂停和目标温度变化时立即留样，其他状态约每 15 秒留样。"
                  "空缺表示未收到数据，断线或中途接入可能漏记。")
        button(self.actions, "导出本盘 CSV", self.export, "link")
        self.layer.valueChanged.connect(self.filter_layer)
        self.filter_layer(0)
        self.table.scrollToBottom()

    def filter_layer(self, n):
        self.events.filter_layer(n)
        rows = self.events.visible
        if not n:
            known = {r["layer"] for r in rows if r["speed_pct"] is not None}
            text = f"已记录 {len(self.events.layers)} 层 · {len(known)} 层有倍率 · 共 {len(rows)} 条"
        elif not rows:
            text = "本层没有记录"
        else:
            speeds = []
            for row in rows:
                speed = format_cell("speed_pct", row["speed_pct"])
                if not speeds or speeds[-1] != speed:
                    speeds.append(speed)
            text = "本层倍率  " + " → ".join(speeds[:8]) + (" …" if len(speeds) > 8 else "")
        self.summary.setText(text)

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出本盘全部记录", "逐层打印记录.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["层号", "本机接收时间（含时区）", "速度倍率(%)", "档位", "状态",
                                 "喷嘴(°C)", "喷嘴目标(°C)", "热床(°C)", "热床目标(°C)", "进度(%)", "预计剩余分钟"])
                for row in self.events.rows:
                    stamp = datetime.fromtimestamp(row["received_ms"] / 1000, timezone.utc).astimezone()
                    writer.writerow([row["layer"], stamp.isoformat(timespec="milliseconds"),
                                     *[row[key] for key, _ in COLUMNS[2:]]])
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
