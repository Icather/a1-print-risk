"""Read-only slice selection and experimental pre-print reference."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QComboBox, QFileDialog, QSizePolicy, QWidget

from .annotations import ISSUES
from .desktop_ui import artwork, button, card, label, layout


def display(v, unit=""):
    if isinstance(v, list):
        v = " / ".join(str(i) for i in v if i)
    if v is None or v == "":
        return "—"
    if isinstance(v, float):
        v = f"{v:g}"
    return f"{v}{unit}"


class Prediction(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.path = self.data = None
        self.setAcceptDrops(True)
        main = layout(self, gap=12)
        title = layout(horizontal=True)
        main.addLayout(title)
        label(title, "炸单预测", "title")
        self.intro = label(title, "开打前  ·  仅读取切片，不会发单", "muted")
        title.addStretch()
        self.plugin_actions = layout(horizontal=True, gap=6)
        title.addLayout(self.plugin_actions)
        self.retry = button(title, "重新分析", lambda: self.load(self.path, plate=self.requested_plate))
        self.requested_plate = None
        self.retry.hide()
        button(title, "选择切片", self.choose, "primary")
        self.blank = QWidget()
        main.addWidget(self.blank, 1)
        welcome = card(layout(self.blank), margin=24)
        welcome.addStretch()
        pic = label(welcome, "")
        pic.setPixmap(artwork().scaled(380, 318, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        pic.setAlignment(Qt.AlignCenter)
        label(welcome, "把切片文件拖到这里", "title").setAlignment(Qt.AlignCenter)
        self.load_error = label(welcome, "", "warn", True)
        self.load_error.setAlignment(Qt.AlignCenter)
        self.load_error.hide()
        label(welcome, "支持 Bambu Studio 导出的 .gcode.3mf 和文本 .gcode", "muted").setAlignment(
            Qt.AlignCenter
        )
        label(welcome, "多盘文件可逐盘查看。同刀路历史和相似打印记录分别展示。", "muted").setAlignment(
            Qt.AlignCenter
        )
        welcome.addStretch()
        self.results = QWidget()
        main.addWidget(self.results, 1)
        self.results.hide()
        columns = layout(self.results, horizontal=True, gap=14)
        left = card(columns, stretch=4, margin=16)
        self.name = label(left, "", "brand")
        self.name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.plates = QComboBox()
        self.plates.setMinimumHeight(32)
        self.plates.currentIndexChanged.connect(self.render)
        left.addWidget(self.plates)
        self.thumb = label(left, "", stretch=1)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.thumb.setMinimumHeight(42)
        self.thumb.setStyleSheet("background:#11151a;border-radius:5px;color:#a5b1c2")
        self.fields = {}
        for title in ("打印机", "耗材", "层数 / 层高", "模型高度", "预计用料"):
            line = layout(horizontal=True)
            left.addLayout(line)
            label(line, title, "muted")
            field = label(line, "", stretch=1)
            field.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            field.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self.fields[title] = field
        right = layout(gap=12)
        columns.addLayout(right, 6)
        prediction = card(right, margin=17, stretch=3)
        head = layout(horizontal=True)
        prediction.addLayout(head)
        label(head, "相似刀路的炸单比例", "brand")
        head.addStretch()
        label(head, "实验基线", "badge")
        self.estimate = label(prediction, "", "hero")
        self.explain = label(prediction, "", "muted", True)
        self.matches = label(prediction, "", "muted", True)
        prediction.addStretch()
        self.counts = label(prediction, "", "accent", True)
        same = card(right, margin=17, stretch=2)
        label(same, "完全相同的刀路", "brand")
        self.hits = label(same, "", "accent", True)
        self.history = label(same, "", "muted", True)
        same.addStretch()
        label(
            main,
            "仅使用本机已人工复核的 A1 样本。按录像去重，冲突记录不参与计算。",
            "muted",
            True,
        )

    def change_printer(self):
        # A forecast uses the selected printer's history. Keep the file for recalculation.
        self.data = self.image = None
        self.requested_plate = None
        self.load_error.hide()
        self.results.hide()
        self.blank.show()
        self.retry.setVisible(bool(self.path))
        self.window.extensions.update_prediction()

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择已切片文件", "", "切片文件 (*.3mf *.gcode)")
        if path:
            self.load(Path(path))

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (
            len(urls) == 1
            and urls[0].isLocalFile()
            and Path(urls[0].toLocalFile()).suffix.lower() in (".3mf", ".gcode")
        ):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if not self.window.busy:
            event.acceptProposedAction()
            self.load(Path(event.mimeData().urls()[0].toLocalFile()))

    def load(self, path, *, plate=None):
        self.path = Path(path)
        self.requested_plate = plate
        self.load_error.hide()
        self.results.hide()
        if hasattr(self.window, "extensions"):
            self.window.extensions.update_prediction()
        self.blank.show()
        self.retry.show()
        self.retry.setToolTip(f"重新分析 {self.path.name}")
        self.window.dispatch("forecast", {"path": self.path}, self.loaded, "正在校验切片与历史记录…")

    def failed(self, error):
        self.load_error.setText(f"{self.path.name} · {error}\n修正原文件后点「重新分析」，或选择其他切片。")
        self.load_error.show()

    def loaded(self, data):
        previous = self.plates.currentData() if self.data and self.data["name"] == data["name"] else None
        if getattr(self, "requested_plate", None) in data["plates"]:
            previous = self.requested_plate
        self.requested_plate = None
        self.data = data
        self.plates.blockSignals(True)
        self.plates.clear()
        for index in sorted(data["plates"]):
            self.plates.addItem(
                f"第 {index} 盘" if self.path.suffix.lower() == ".3mf" else "单个 G-code", index
            )
        if previous in data["plates"]:
            self.plates.setCurrentIndex(self.plates.findData(previous))
        self.plates.blockSignals(False)
        self.retry.show()
        self.blank.hide()
        self.results.show()
        if hasattr(self.window, "extensions"):
            self.window.extensions.update_prediction()
        self.render()

    def render(self):
        plate = self.data["plates"][self.plates.currentData()]
        f = plate["features"]
        self.name.setToolTip(self.data["name"])
        self.name.setText(
            self.name.fontMetrics().elidedText(
                self.data["name"], Qt.ElideMiddle, max(210, int(self.width() * 0.38) - 50)
            )
        )
        values = [
            display(f.get("printer_model")),
            display(f.get("plate_filaments") or f.get("filament_type")),
            display(f.get("layer_count"), " 层") + " / " + display(f.get("layer_height"), " mm"),
            display(f.get("max_z_mm"), " mm"),
            display(f.get("estimated_grams"), " g"),
        ]
        for field, text in zip(self.fields.values(), values):
            field.setText(text)
            field.setToolTip(text)
        self.image = QPixmap()
        self.thumb.setText("切片未附预览图")
        if plate["preview"] and self.image.loadFromData(plate["preview"], "PNG"):
            self.scale_preview()
        stats = self.data["stats"]
        self.matches.setText(
            "\n".join(
                f"高度 {h:g} mm    ·    用料 {g:g} g    ·    {n} 盘中炸单 {failed} 次"
                for h, g, failed, n in plate.get("matches", [])
            )
        )
        self.matches.setVisible(bool(plate.get("matches")))
        self.counts.setText(f"人工复核 {stats['runs']} 盘  ·  {stats['groups']} 组刀路")
        if plate["status"] == "experimental_baseline":
            self.estimate.setText(f"{plate['neighbor_failure_fraction']:.1%}")
            self.explain.setText(
                f"按高度和用料选出最近的 {plate['neighbor_groups']} 组其他刀路，取各组炸单率的平均值。此比例未校准，不能当作本盘失败概率。"
            )
        elif plate["status"] == "insufficient_data":
            self.estimate.setText("样本不足")
            self.explain.setText(
                f"至少需要 3 组刀路，成功和炸单需各覆盖 2 组。目前成功 {stats['good']} 组、炸单 {stats['bad']} 组。可继续标注本机实打结果。"
            )
        else:
            self.estimate.setText("暂无法估计")
            self.explain.setText(
                "仅支持 Bambu Lab A1，需包含有效的模型高度和预计用料。请从 Bambu Studio 导出已切片的 .gcode.3mf。"
            )
        runs = plate["same_toolpath_runs"]
        bad = plate["same_toolpath_failures"]
        self.hits.setText(
            f"实打 {runs} 次    ·    完成 {runs - bad} 次    ·    炸单 {bad} 次"
            if runs
            else "尚无同刀路复核记录"
        )
        causes = "、".join(f"{ISSUES[k]} {n} 次" for k, n in plate["reasons"])
        self.history.setText(
            "历史问题  " + causes if causes else "仅对盘内 G-code 内容完全相同的实打进行统计。"
        )

    def scale_preview(self):
        if getattr(self, "image", None) and not self.image.isNull():
            self.thumb.setPixmap(
                self.image.scaled(self.thumb.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.scale_preview()
