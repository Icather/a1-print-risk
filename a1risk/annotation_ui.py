"""Frame-specific paint overlays and layer-aware print review."""

from copy import deepcopy

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QGridLayout,
    QScrollArea,
    QSlider,
    QSpinBox,
    QWidget,
)

from .annotations import ISSUES, MAX_POINTS, MAX_STROKES, SCALE, stroke_key, validate_annotation
from .replay_ui import Replay
from .desktop_ui import button, label, layout


def draw_strokes(painter, rect, regions, pct):
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.Antialiasing)
    for stroke in regions:
        if stroke_key(stroke) != pct:
            continue
        points = QPolygonF(
            [
                QPointF(rect.x() + x * rect.width() / SCALE, rect.y() + y * rect.height() / SCALE)
                for x, y in stroke["points"]
            ]
        )
        width = max(1, rect.width() * stroke["width"] / SCALE)
        painter.setPen(QPen(QColor(255, 72, 30, 158), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if len(points) == 1:
            painter.drawPoint(points[0])
        else:
            painter.drawPolyline(points)
    painter.restore()


def overlay(pix, regions, pct):
    copy = pix.copy()
    p = QPainter(copy)
    draw_strokes(p, QRectF(copy.rect()), regions, pct)
    p.end()
    return copy


class Canvas(QWidget):
    changed = Signal()
    drawing = Signal()

    def __init__(self, frames, regions):
        super().__init__()
        self.frames = frames
        self.regions = regions
        self.pct = None
        self.width_pct = 350
        self.stroke = None
        self.editable = True
        self.setMinimumSize(240, 130)
        self.setCursor(Qt.CrossCursor if frames else Qt.ArrowCursor)

    def image_rect(self):
        pix = self.frames.get(self.pct)
        if not pix:
            return QRectF()
        size = pix.size().scaled(self.size(), Qt.KeepAspectRatio)
        return QRectF(
            (self.width() - size.width()) / 2,
            (self.height() - size.height()) / 2,
            size.width(),
            size.height(),
        )

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#142b2e"))
        pix = self.frames.get(self.pct)
        if pix:
            rect = self.image_rect()
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.drawPixmap(rect, pix, QRectF(pix.rect()))
            draw_strokes(p, rect, self.regions, self.pct)
        else:
            p.setPen(QColor("#dae8e5"))
            p.drawText(self.rect(), Qt.AlignCenter, "暂无可用画面\n仍可标注问题与发生层数")
        p.end()

    def point(self, pos):
        rect = self.image_rect()
        if rect.isEmpty() or not rect.contains(pos):
            return None
        return [
            round((pos.x() - rect.x()) * SCALE / rect.width()),
            round((pos.y() - rect.y()) * SCALE / rect.height()),
        ]

    def count(self):
        return sum(len(s["points"]) for s in self.regions)

    def mousePressEvent(self, event):
        self.drawing.emit()
        if not self.editable:
            return
        point = self.point(event.position())
        if (
            event.button() != Qt.LeftButton
            or not point
            or len(self.regions) >= MAX_STROKES
            or self.count() >= MAX_POINTS
        ):
            return
        anchor = {"frame_index": self.pct[1]} if isinstance(self.pct, tuple) else {"frame_pct": self.pct}
        self.stroke = {**anchor, "width": self.width_pct, "points": [point]}
        self.regions.append(self.stroke)
        self.changed.emit()
        self.update()

    def mouseMoveEvent(self, event):
        if self.stroke is None:
            return
        point = self.point(event.position())
        if not point:
            self.stroke = None
            return
        last = self.stroke["points"][-1]
        if sum((x - y) ** 2 for x, y in zip(point, last)) < 35**2 or self.count() >= MAX_POINTS:
            return
        self.stroke["points"].append(point)
        self.changed.emit()
        self.update()

    def mouseReleaseEvent(self, event):
        self.stroke = None

    def erase(self, all_in_frame=False):
        self.stroke = None
        for i in range(len(self.regions) - 1, -1, -1):
            if stroke_key(self.regions[i]) == self.pct:
                self.regions.pop(i)
                if not all_in_frame:
                    break
        self.changed.emit()
        self.update()


class Review(QDialog):
    def __init__(self, parent, row, frames, active, fail=True, *, clip=None, index=0):
        super().__init__(parent)
        self.setWindowTitle("a1炸单检测套件  ·  标注问题")
        self.setMinimumSize(805, 515)
        bounds = self.screen().availableGeometry()
        self.resize(min(1080, bounds.width() - 55), min(724, bounds.height() - 72))
        self.setObjectName("review")
        note = row.get("annotation") or {}
        self.mapped = clip["frames"] if clip else []
        self.onset = row.get("onset_frame")
        self.layers = row["layers"] or max((f.get("total") or 0 for f in self.mapped), default=0)
        self.video = row["video"]
        self.issues = list(note.get("issues", [row["reason"]] if row["reason"] else []))
        self.values = None
        main = layout(self, margin=17, gap=12)
        top = layout(horizontal=True)
        main.addLayout(top)
        label(top, "标注问题", "title")
        label(top, "可多选，首选项作为主要问题", "muted")
        top.addStretch()
        self.outcome = QButtonGroup(self)
        for i, text in enumerate(["成品有瑕疵", "炸单"]):
            btn = button(top, text, lambda: None, "danger" if i else "tab")
            btn.setCheckable(True)
            self.outcome.addButton(btn, i)
            btn.setChecked(i == int(fail))
        columns = layout(horizontal=True, gap=16)
        main.addLayout(columns, 1)
        left = layout(gap=9)
        columns.addLayout(left, 1)
        self.canvas = Canvas(frames, deepcopy(note.get("regions", [])))
        left.addWidget(self.canvas, 1)
        self.replay = Replay()
        left.addWidget(self.replay)
        self.replay.shown.connect(self.display)
        self.replay.locating.connect(self.locating)
        self.canvas.drawing.connect(self.replay.pause)
        self.finished.connect(lambda *_: self.replay.reset())
        self.frames = {}
        thumb = layout(horizontal=True, gap=4)
        left.addLayout(thumb)
        for pct in frames:
            b = button(thumb, str(pct) + "%", lambda pct=pct: self.select(pct), "tab", 1)
            b.setCheckable(True)
            self.frames[pct] = b
        tools = layout(horizontal=True, gap=7)
        left.addLayout(tools)
        label(tools, "笔宽", "muted")
        size = QSlider(Qt.Horizontal)
        size.setRange(50, 1200)
        size.setValue(self.canvas.width_pct)
        size.setEnabled(bool(frames or self.mapped))
        size.valueChanged.connect(lambda v: setattr(self.canvas, "width_pct", v))
        tools.addWidget(size, 1)
        self.undo = button(tools, "撤销", self.canvas.erase)
        self.clear = button(tools, "清空此帧", lambda: self.canvas.erase(True))
        self.status = label(left, "", "muted", True)
        self.canvas.changed.connect(self.update_count)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(372)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea, QWidget#options {background:white;}")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pane = QWidget()
        pane.setObjectName("options")
        scroll.setWidget(pane)
        columns.addWidget(scroll)
        right = layout(pane, gap=8)
        self.primary = label(right, "", "accent")
        grid = QGridLayout()
        grid.setSpacing(6)
        right.addLayout(grid)
        self.options = {}
        for i, (key, text) in enumerate(ISSUES.items()):
            b = button(right, text, lambda key=key: self.toggle(key))
            b.setCheckable(True)
            b.setChecked(key in self.issues)
            b.setStyleSheet("padding:7px 5px;")
            grid.addWidget(b, i // 2, i % 2)
            self.options[key] = b
        self.update_primary()
        line = layout(horizontal=True)
        right.addLayout(line)
        label(line, "首次出现层", "accent")
        self.layer = QSpinBox()
        self.layer.setRange(0, min(int(self.layers or 50000), 50000))
        self.layer.setSpecialValueText("不确定")
        self.layer.setValue(note.get("layer") or 0)
        self.layer.setMinimumSize(105, 33)
        line.addWidget(self.layer)
        label(line, f"/ {self.layers} 层" if self.layers else "总层数未知", "muted")
        self.layer.valueChanged.connect(self.manual_layer)
        self.take = button(right, "采用当前画面的上报层号", self.use_frame, "primary")
        self.take.setVisible(bool(self.mapped))
        self.onset_label = label(right, "", "muted", True)
        self.describe_onset()
        right.addStretch()
        self.share = QCheckBox("贡献时附上问题类型和层号，精确时刻与逐帧涂绘仅存本地" if self.mapped
                               else "贡献时附上详细标签、层号和涂绘坐标")
        self.share.setChecked(row.get("share_annotation", False))
        main.addWidget(self.share)
        footer = layout(horizontal=True)
        main.addLayout(footer)
        self.hint = label(
            footer, "仅本地保存标注。贡献包默认保留主因，原图和录像留在本机。", "muted", True, 1
        )
        self.share.toggled.connect(self.sharing)
        self.sharing(self.share.isChecked())
        button(footer, "取消", self.reject)
        button(footer, "保存标注", self.save, "primary")
        self.select(active if active in frames else next(iter(frames), None))
        if clip:
            try:
                self.replay.load(clip, index)
                if active in frames and not self.mapped:
                    self.select(active)
            except (OSError, ValueError, IndexError, RuntimeError):
                self.take.setEnabled(False)
                self.status.setText("无法打开录像，可手动填写层数。")

    def manual_layer(self, _):
        self.onset = None
        self.describe_onset()

    def describe_onset(self):
        if self.onset is not None and 0 <= self.onset < len(self.mapped):
            stamp = self.mapped[self.onset]["time"][11:23]
            self.onset_label.setText(f"已定位到第 {self.onset+1} 帧 · {stamp}。手改层号将解除时刻关联。")
        else:
            self.onset_label.setText("换层附近请对照前后帧。收帧和曝光可能有延迟，不确定时留空。"
                                     if self.mapped else "层号从 1 起算。普通录像没有层号记录，不确定时请留空。")

    def use_frame(self):
        self.replay.pause()
        if self.replay.pending:
            return
        layer = self.replay.layer
        if layer and layer <= self.layer.maximum():
            self.layer.setValue(layer)
            self.onset = self.replay.index
            self.describe_onset()

    def locating(self, busy):
        self.canvas.editable = not busy and (bool(self.mapped) or not isinstance(self.canvas.pct, tuple))
        layer = self.replay.layer
        self.take.setEnabled(bool(not busy and layer and layer <= self.layer.maximum()))
        if busy:
            self.canvas.stroke = None
            self.undo.setEnabled(False)
            self.clear.setEnabled(False)
        else:
            self.update_count()

    def display(self, pix, index):
        key = ("frame", index)
        self.canvas.frames = {key: pix} if self.mapped else {
            **{k: v for k, v in self.canvas.frames.items() if not isinstance(k, tuple)}, key: pix
        }
        self.select(key)
        layer = self.replay.layer
        self.take.setEnabled(bool(not self.replay.pending and layer and layer <= self.layer.maximum()))
        self.take.setText(f"用第 {layer} 层和当前帧填报" if layer else "当前画面没有层号")

    def sharing(self, enabled):
        self.hint.setText(
            "下一次贡献将包含详细标注，原图和录像留在本机。"
            if enabled
            else "详细标注仅存本地。贡献时只附炸单主因，不含原图和录像。"
        )

    def toggle(self, key):
        if key in self.issues:
            self.issues.remove(key)
        else:
            self.issues.append(key)
        self.update_primary()

    def update_primary(self):
        self.primary.setText(
            f"主要问题  ·  {ISSUES[self.issues[0]]}     已选 {len(self.issues)} 项"
            if self.issues
            else "选择问题类型"
        )

    def select(self, pct):
        if not isinstance(pct, tuple):
            self.replay.pause()
            if pct is not None and self.replay.decoder:
                self.replay.select_thumbnail(pct)
        self.canvas.editable = not self.replay.pending and bool(self.mapped or not isinstance(pct, tuple))
        self.canvas.setCursor(Qt.CrossCursor if self.canvas.editable and pct is not None else Qt.ArrowCursor)
        self.canvas.pct = pct
        self.canvas.stroke = None
        self.canvas.update()
        self.update_count()

    def update_count(self):
        marked = [stroke_key(s) for s in self.canvas.regions]
        for pct, b in self.frames.items():
            b.setText(f"{pct}%" + (" •" if pct in marked else ""))
            b.setChecked(self.canvas.pct == pct)
        count = marked.count(self.canvas.pct)
        self.undo.setEnabled(count > 0 and self.canvas.editable)
        self.clear.setEnabled(count > 0 and self.canvas.editable)
        if self.replay.pending:
            self.status.setText("定位原帧后可涂绘并填报层号。")
        elif not self.canvas.editable:
            self.status.setText("普通录像可播放预览，点击上方百分比画面后可涂绘。")
        elif len(marked) >= MAX_STROKES or self.canvas.count() >= MAX_POINTS:
            self.status.setText("本单涂绘已达上限。可撤销或清空此帧再继续。")
        else:
            self.status.setText(
                f"按住左键涂绘问题区域。本帧 {count} 笔，已标 {len(set(marked))} 帧。"
                if self.canvas.frames
                else "未加载录像时，区域标注不可用。"
            )

    def save(self):
        failure = self.outcome.checkedId() == 1
        note = {
            "issues": self.issues,
            "layer": self.layer.value() or None,
            "regions": self.canvas.regions,
        }
        if not any(note.values()):
            if not failure:
                self.hint.setText("请至少选择一类瑕疵，或在复核页选择「外观完成」。")
                return
            note["issues"] = ["other"]
        try:
            validate_annotation(note, self.layers, self.video, frame_count=len(self.mapped))
        except ValueError as exc:
            self.hint.setText(str(exc))
            return
        self.values = {
            "label": "visible_failure" if failure else "visibly_complete",
            "annotation": note,
            "share_annotation": self.share.isChecked(),
            "onset_frame": self.onset,
        }
        self.accept()
