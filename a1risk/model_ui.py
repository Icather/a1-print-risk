"""One review's model tools. The video is reference-only and never a paint target."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QWidget,
)

from . import geometry
from .annotations import annotation_entries, validate_model
from .desktop_ui import button, label, layout
from .model_view import ModelView


class ModelTools(QWidget):
    adopt = Signal(int)
    loaded = Signal()

    def __init__(self, root, row, replay, total, *, entries=None):
        super().__init__()
        self.root, self.row, self.replay, self.total = root, row, replay, total
        self.view = ModelView()
        self.entries = entries if entries is not None else [dict(e) for e in annotation_entries(row)]
        self.active = self.entries[0]
        self.view.strokes = self.active.setdefault("strokes", [])
        self.view.pressed.connect(self.replay.pause)
        self.replay.missing_layer.connect(self.show_missing_layer)
        self.view.changed.connect(self.summary)
        self.future = self.stop = self.last_video = None
        self.session = ThreadPoolExecutor(1, thread_name_prefix="local-geometry")
        self.check = QTimer(self)
        self.check.setInterval(75)
        self.check.timeout.connect(self.finished)
        self.requested = None
        self.candidate = self.edited = False
        self.title = ""

        box = layout(self, gap=5)
        fileline = layout(horizontal=True, gap=6)
        box.addLayout(fileline)
        self.open = button(fileline, "选择 STL / 切片", self.choose, "link")
        self.info = label(fileline, "精确涂画 · 加载本盘模型", "accent", True, 1)
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.confirm = QCheckBox("确认模型与本盘相符")
        self.confirm.setToolTip("仅用于本地涂画，不自动变更训练样本关联的切片")
        self.confirm.hide()
        fileline.addWidget(self.confirm)
        self.views = QPushButton("视角")
        menu = QMenu(self.views)
        for name, yaw, pitch in (
            ("立体", -32, 39), ("俯视", 0, 90), ("仰视", 0, -90),
            ("正面", 0, 0), ("背面", 180, 0), ("左侧", -90, 0), ("右侧", 90, 0),
        ):
            menu.addAction(name).triggered.connect(
                lambda checked=False, a=yaw, b=pitch: self.view.set_view(a, b)
            )
        self.views.setMenu(menu)
        fileline.addWidget(self.views)
        self.fit = button(fileline, "复位视角", self.view.fit)
        line = layout(horizontal=True, gap=5)
        box.addLayout(line)
        self.link = QCheckBox("视频联动")
        self.prefer_link = True
        self.link.toggled.connect(self.relink)
        line.addWidget(self.link)
        self.only = QCheckBox("按层涂画 · 仅当前层")
        self.only.setToolTip("切到俯视，隐藏上下层并只允许涂画所选层")
        self.only.toggled.connect(self.isolate)
        line.addWidget(self.only)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setAccessibleName("刀路层号")
        self.slider.valueChanged.connect(self.pick_layer)
        line.addWidget(self.slider, 1)
        self.layer = QSpinBox()
        self.layer.setKeyboardTracking(False)
        self.layer.setSuffix(" 层")
        self.layer.setMinimumWidth(90)
        self.layer.valueChanged.connect(self.pick_layer)
        line.addWidget(self.layer)
        self.assign = button(
            line, "填入此层", lambda: self.adopt.emit(self.layer.value()), "link"
        )
        paint = layout(horizontal=True, gap=7)
        box.addLayout(paint)
        self.mode = QButtonGroup(self)
        self.rotate = button(paint, "旋转", lambda: self.view.set_painting(False))
        self.paint = button(paint, "涂画", lambda: self.view.set_painting(True))
        for control in (self.rotate, self.paint):
            control.setCheckable(True)
            self.mode.addButton(control)
        self.rotate.setChecked(True)
        self.rotate.setToolTip("左键拖动可自由旋转模型，不会留下笔迹")
        self.paint.setToolTip("左键在模型上涂画，按住右键拖动仍可旋转")
        self.width = label(paint, "笔径 2.0 mm", "muted")
        self.size_control = QSlider(Qt.Horizontal)
        self.size_control.setAccessibleName("笔刷直径，单位为十分之一毫米")
        self.size_control.setRange(3, 150)
        self.size_control.setValue(20)
        self.size_control.valueChanged.connect(self.pen)
        paint.addWidget(self.size_control, 1)
        self.count = label(paint, "尚未涂画", "muted")
        self.undo = button(paint, "撤销", lambda: self.view.erase())
        self.clear = button(paint, "清空本层", lambda: self.view.erase(True))
        for b in (self.open, self.assign, self.views, self.fit, self.rotate, self.paint, self.undo, self.clear):
            b.setStyleSheet("padding:5px 9px;")
            b.setAutoDefault(False)
        self.note = label(
            box,
            "左键拖动旋转 · 选择「涂画」后可标注模型 · 右键旋转 · 中键平移 · 滚轮缩放",
            "muted",
            True,
        )
        self.view.notice.connect(self.note.setText)
        self.enable()
        if root and row.get("id"):
            self.start()
        else:
            self.info.setText("未加载模型")

    def enable(self):
        ready = self.view.geo is not None
        sliced = ready and bool(self.view.geo.layers)
        for control in (self.layer, self.slider, self.only, self.assign):
            control.setEnabled(sliced)
        for control in (self.fit, self.views, self.rotate, self.paint):
            control.setEnabled(ready)
        bound = (self.replay.clip or {}).get("bound")
        matches = not bound or (sliced and tuple(bound) == (
            self.view.geo.ref["blob"], self.view.geo.ref["plate"]
        ))
        can_link = bool(sliced and self.replay.first and matches
                        and (not self.total or self.total == self.view.geo.layers))
        self.link.blockSignals(True)
        self.link.setEnabled(can_link)
        self.link.setChecked(can_link and self.prefer_link)
        self.link.blockSignals(False)
        self.link.setToolTip(
            "视频与三维刀路双向跟随" if can_link else
            "推算层号只适用于本盘原始切片" if not matches else
            "需要有对应层号的录像和总层数一致的刀路"
        )
        self.size_control.setEnabled(ready)
        self.undo.setEnabled(False)
        self.clear.setEnabled(False)

    def select_entry(self, entry):
        """Only the selected entry's brush history is visible and editable."""
        self.active = entry
        others = [s for e in self.entries if e is not entry for s in e.get("strokes", [])]
        self.view.other_marks = len(others)
        self.view.other_dabs = sum(len(s["points"]) for s in others)
        self.view.strokes = entry.setdefault("strokes", [])
        self.view.stroke = None
        self.view.invalidate()
        layer = entry.get("layer")
        if not layer and self.view.strokes:
            layer = self.view.strokes[-1]["layer"]
        self.show_layer(layer)
        self.summary()

    def stroke_count(self, entry):
        if not self.view.geo:
            return entry.get("model_strokes", 0)
        return len(entry.get("strokes", []))

    def choose(self):
        self.replay.pause()
        if (
            any(self.stroke_count(e) for e in self.entries)
            and QMessageBox.question(
                self,
                "更换模型",
                "更换模型会清空本盘所有标注的三维笔迹，保留各条层号和问题类型。继续吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        name, _ = QFileDialog.getOpenFileName(
            self, "打开本盘模型或刀路", "", "三维模型和切片 (*.stl *.3mf *.gcode)"
        )
        if not name:
            return
        path = Path(name)
        plate = 1
        if path.suffix.lower() == ".3mf":
            try:
                options = geometry.plate_numbers(path)
            except (OSError, ValueError, geometry.zipfile.BadZipFile):
                self.note.setText("请选择含已切片刀路的 3MF 文件。")
                return
            plate = options[0]
            if len(options) > 1:
                name, ok = QInputDialog.getItem(
                    self, "选择本盘刀路", "盘号", list(map(str, options)), 0, False
                )
                if not ok:
                    return
                plate = int(name)
        self.start((path, plate))

    def start(self, manual=None):
        if self.stop:
            self.stop.set()
        self.stop = threading.Event()
        self.requested = manual
        self.info.setText("正在后台准备三维模型…")
        self.open.setEnabled(False)
        self.view.message = "解析文件并建立分层索引…"
        self.view.update()
        self.progress = (0, 0)

        def report(n, layer):
            self.progress = n, layer

        self.future = self.session.submit(
            geometry.resolve, self.root, self.row, self.total, self.stop, report, manual
        )
        self.check.start()

    def finished(self):
        if not self.future.done():
            length, layer = self.progress
            if length:
                self.info.setText(
                    f"后台解析 · {length / 1048576:.1f} MiB · 第 {layer} 层"
                )
            return
        self.check.stop()
        self.open.setEnabled(True)
        try:
            result = self.future.result()
            if not result:
                self.info.setText("暂无已关联刀路，可选择 STL 或切片")
                self.view.message = "模型涂画区\n选择本盘 STL、.gcode 或 .gcode.3mf"
                self.view.update()
                return
            geo, title, marks, candidate = result
            if not self.requested and sum(e.get("model_strokes", 0) for e in self.entries) != len(marks):
                raise ValueError("笔迹数量与标注不符，请重新打开本盘核对。")
            self.view.load(geo, [])
            offset = 0
            for entry in self.entries:
                n = 0 if self.requested else entry.get("model_strokes", 0)
                entry["strokes"] = marks[offset:offset + n]
                offset += n
            self.rotate.setChecked(True)
            self.view.set_painting(False)
            self.title, self.candidate = title, candidate
            self.confirm.setVisible(candidate)
            self.confirm.setChecked(False)
            self.edited = bool(self.requested)
            self.only.setChecked(False)
            self.clear.setText("清空本层" if geo.layers else "清空笔迹")
            for ctrl in (self.layer, self.slider):
                ctrl.blockSignals(True)
                ctrl.setRange(1, geo.layers or 1)
                ctrl.setValue(geo.layers or 1)
                ctrl.blockSignals(False)
            self.enable()
            self.select_entry(self.active)
            if self.link.isEnabled() and self.link.isChecked() and self.last_video:
                self.show_layer(self.last_video)
            if geo.layers and self.total and geo.layers != self.total:
                self.note.setText(
                    "刀路总层数与录像不一致，已关闭联动。请核对文件和盘号。"
                )
            elif geo.layers and self.replay.decoder and not self.link.isEnabled():
                self.note.setText("未联动 · " + self.link.toolTip())
            else:
                self.note.setText(
                    "左键按所选模式旋转或涂画 · 右键旋转 · 中键平移 · 滚轮缩放"
                    + ("" if geo.layers else " · STL 无切片层号")
                )
            self.summary()
            self.loaded.emit()
        except Exception as exc:  # noqa: BLE001 - contain parser and graphics driver failures in this panel
            message = (
                str(exc)[:100]
                if isinstance(exc, ValueError)
                else "文件或三维显示不可用，请检查模型与 OpenGL 3.3 支持"
            )
            self.info.setText("三维模型未加载")
            self.note.setText(message)
            self.view.message = message
            self.view.update()

    def pen(self, v):
        self.view.diameter = v / 10
        self.width.setText(f"笔径 {v / 10:.1f} mm")

    def summary(self):
        geo = self.view.geo
        if not geo:
            return
        marks = self.view.strokes
        if geo.layers:
            n = self.view.layer
            here = sum(m["layer"] == n for m in marks)
            z = geo.heights[n - 1]
            level = f"Z {z:.2f} mm" if z is not None else "本层无路径"
            extra = (
                " · 历史层已简化"
                if len(geo.data) > geometry.LOD and not self.only.isChecked()
                else ""
            )
            self.info.setText(f"{self.title} · {n}/{geo.layers} 层 · {level}{extra}")
            self.count.setText(f"本层 {here} 笔 · 本条 {len(marks)} 笔")
            self.clear.setEnabled(bool(here))
            self.undo.setEnabled(
                bool(here) if self.view.only else any(s["layer"] <= n for s in marks)
            )
        else:
            self.info.setText(f"{self.title} · STL · {len(geo.data):,} 个三角面")
            self.count.setText(f"{len(marks)} 笔")
            self.undo.setEnabled(bool(marks))
            self.clear.setEnabled(bool(marks))

    def isolate(self, state):
        self.replay.pause()
        self.view.only = state
        self.view.fit()
        self.summary()

    def show_layer(self, n):
        geo = self.view.geo
        if not geo or not n or not 1 <= n <= geo.layers:
            return
        for ctrl in (self.layer, self.slider):
            ctrl.blockSignals(True)
            ctrl.setValue(n)
            ctrl.blockSignals(False)
        self.view.change_layer(n)
        self.summary()

    def relink(self, enabled):
        self.prefer_link = enabled
        if enabled and self.link.isEnabled():
            self.show_layer(self.replay.layer)

    def video_frame(self, n):
        self.last_video = n
        if self.link.isEnabled() and self.link.isChecked() and n:
            if self.view.layer != n:
                self.show_layer(n)

    def show_missing_layer(self, n):
        if self.link.isEnabled() and self.link.isChecked():
            self.show_layer(n)

    def pick_layer(self, n):
        self.replay.pause()
        self.show_layer(n)
        if not self.link.isEnabled() or not self.link.isChecked():
            return
        if n in self.replay.first:
            self.replay.drag(self.replay.first[n])
        else:
            self.replay.cancel_request()
            self.replay.missing(n)
            self.replay.hint.setText(f"第 {n} 层无画面，视频保持原位置，三维区已切换。")

    def save_into(self, values):
        if self.future and self.requested and self.check.isActive():
            raise ValueError("请等待所选模型加载完成后再保存。")
        if not self.view.geo:
            return
        strokes = [s for entry in self.entries for s in entry.get("strokes", [])]
        if self.candidate and strokes and not self.confirm.isChecked():
            raise ValueError(
                "这条刀路只按层数和时间筛选。请先核对模型，勾选确认或选择正确文件。"
            )
        if strokes:
            values["model_marks"] = validate_model({
                "ref": self.view.geo.ref,
                "strokes": strokes,
            })
        elif self.edited or self.row.get("model_strokes"):
            values["model_marks"] = None

    def close_session(self):
        self.check.stop()
        if self.stop:
            self.stop.set()
        self.future = None
        self.session.shutdown(wait=False, cancel_futures=True)
        self.view.reset()
