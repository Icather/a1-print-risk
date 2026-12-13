"""On-device history and optional reminders, with no printer commands."""

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QSpinBox, QTableWidget, QTableWidgetItem

from .desktop_ui import Form, button, card, label, layout


def moment(seconds, date=True):
    if seconds is None:
        return "—"
    return datetime.fromtimestamp(seconds).strftime("%m/%d  %H:%M:%S" if date else "%H:%M:%S")


def duration(event):
    start, end = event["start"], event["end"]
    if not start or not end or end < start:
        return "—"
    minutes, seconds = divmod(end - start, 60)
    return ("至少 " if event["partial"] else "") + f"{minutes} 分 {seconds:02d} 秒"


class CalibrationDialog(Form):
    def __init__(self, window, data):
        device = window.alias or window.info["recorder"].get("host") or "当前设备"
        super().__init__(window, "校准助手  ·  " + device, cancel="关闭")
        self.owner = window
        self.resize(785, 565)
        self.setMinimumWidth(675)
        self.previous = None
        metrics = layout(horizontal=True, gap=10)
        self.body.addLayout(metrics)
        self.values = []
        for title in ("最近一次设备报完成", "此后结束的打印", "其中人工复核"):
            box = card(metrics, margin=14, stretch=1)
            label(box, title, "muted")
            self.values.append(label(box, "", "brand"))
        section = layout(horizontal=True)
        self.body.addLayout(section)
        self.title = label(section, "自动校准记录", "accent", stretch=1)
        self.first = button(section, "回看校准后首盘", self.open_first, "link")
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["开始 / 接入", "结束", "观测时长", "末次进度", "设备状态"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(110)
        self.table.setStyleSheet(
            "QTableWidget{border:1px solid #dce6e2;border-radius:6px;alternate-background-color:#f4f8f7;}"
            "QHeaderView::section{background:#eaf3f0;color:#385b54;border:0;padding:8px;}"
        )
        self.body.addWidget(self.table, 1)
        self.details = label(self.body, "", "muted", True)
        panel = card(self.body, margin=12)
        line = layout(horizontal=True, gap=8)
        panel.addLayout(line)
        label(line, "本机复查提醒", "accent")
        self.limits = []
        for i, unit in enumerate(("天", "盘")):
            if i:
                label(line, "或", "muted")
            ctrl = QSpinBox()
            ctrl.setRange(0, 9999)
            ctrl.setSuffix(" " + unit)
            ctrl.setSpecialValueText("不按" + unit + "提醒")
            ctrl.setAccessibleName("按" + unit + "复查")
            ctrl.setValue(data["limits"][i])
            ctrl.setMinimumWidth(128)
            line.addWidget(ctrl)
            self.limits.append(ctrl)
        line.addStretch()
        self.save = button(line, "保存提醒", self.save_limits)
        self.reminder = label(panel, "", "muted", True)
        self.render(data)

    def render(self, data):
        if self.previous == data:
            return
        self.previous = data
        items = data["history"]
        self.title.setText(f"自动校准记录  ·  {len(items)} 次")
        self.values[0].setText(moment(data["last"]))
        self.values[1].setText(f"{data['jobs']} 盘" if data["last"] else "—")
        self.values[2].setText(
            f"{data['reviewed']} 盘 · 炸单 {data['failures']} 盘" if data["reviewed"] else "暂无复核"
        )
        self.first.setEnabled(bool(data["first"]))
        self.first.setToolTip("按本机记录的结束时间排序，打开最早结束的那盘打印")
        self.table.setVisible(bool(items))
        self.table.setRowCount(len(items))
        for i, event in enumerate(items):
            progress = event["progress"]
            values = (moment(event["start"]), moment(event["end"], False), duration(event),
                      f"{progress}%" if progress is not None else "—", event["status"])
            for j, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setTextAlignment(Qt.AlignCenter)
                if j == 4 and event["finished"]:
                    cell.setForeground(Qt.darkGreen)
                if j == 1:
                    cell.setToolTip(moment(event["end"]))
                if j == 2 and event["partial"]:
                    cell.setToolTip("中途才接入，仅能确认观察到的时间。")
                self.table.setItem(i, j, cell)
        self.details.setText(
            "「至少」表示中途接入。只有设备明确上报完成才重置计数。进度和时长无法证明校准质量。"
            if items else
            "当前设备还没有可识别的校准记录。开启局域网记录后，照常在打印机上执行自动校准即可。"
            "历史记录需要保留原任务文件。仅有层数为 0 的记录不会被认定为校准。"
        )
        if not any(data["limits"]):
            text = "提醒默认关闭。设置后，任一条件达到时会在套件内提示，不会自动操作打印机。"
        elif not data["last"]:
            text = "已保存提醒，等待设备首次上报校准完成。"
        else:
            elapsed = "不足 1 天" if not data["days"] else f"{data['days']} 天"
            text = f"距上次完成 {elapsed}，已有 {data['jobs']} 盘结束。"
            text += "已到你设定的复查时间。" if data["due"] else "尚未达到复查条件。"
        self.reminder.setText(text)

    def save_limits(self):
        days, jobs = (c.value() for c in self.limits)
        self.owner.dispatch("calibration_limits", {"days": days, "jobs": jobs},
                            self.owner.saved_limits, "正在保存复查提醒…")

    def open_first(self):
        job = self.previous["first"]
        if job:
            self.accept()
            self.owner.switch(False)
            self.owner.show_rows(0)
            for index, row in enumerate(self.owner.rows):
                if row["id"] == job:
                    self.owner.jobs.setCurrentRow(index)
                    break
