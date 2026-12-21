"""3D defect painting with synchronized, read-only video evidence."""

from copy import deepcopy

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QGridLayout,
    QLineEdit,
    QSizePolicy,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QWidget,
)

from .annotations import CUSTOM_ISSUE_LIMIT, ISSUES, SCALE, custom_issue, stroke_key, validate_annotation
from .desktop_ui import button, label, layout
from .model_ui import ModelTools
from .replay_ui import Replay


def draw_strokes(painter, rect, regions, pct):
    painter.save()
    painter.setClipRect(rect)
    painter.setRenderHint(QPainter.Antialiasing)
    for stroke in regions:
        if stroke_key(stroke) != pct:
            continue
        points = QPolygonF(
            [
                QPointF(
                    rect.x() + x * rect.width() / SCALE,
                    rect.y() + y * rect.height() / SCALE,
                )
                for x, y in stroke["points"]
            ]
        )
        width = max(1, rect.width() * stroke["width"] / SCALE)
        painter.setPen(
            QPen(
                QColor(255, 72, 30, 158), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin
            )
        )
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
    """Video is read-only. Preserve old annotations without generating new 2D strokes."""

    def __init__(self, frames, regions):
        super().__init__()
        self.frames = frames
        self.regions = regions
        self.pct = None
        self.setMinimumSize(140, 130)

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
            p.drawText(
                self.rect(), Qt.AlignCenter, "暂无可用画面\n仍可标注问题与发生层数"
            )
        p.end()


class Review(QDialog):
    def __init__(self, parent, row, frames, active, fail=True, *, clip=None, index=0):
        super().__init__(parent)
        self.setWindowTitle("a1炸单检测套件  ·  标注问题")
        self.setMinimumSize(805, 515)
        bounds = self.screen().availableGeometry()
        self.resize(min(1410, bounds.width() - 55), min(850, bounds.height() - 72))
        self.setObjectName("review")
        note = row.get("annotation") or {}
        self.mapped = clip["frames"] if clip else []
        self.onset = row.get("onset_frame")
        self.layers = row["layers"] or max(
            (f.get("total") or 0 for f in self.mapped), default=0
        )
        self.released = row.get("video_released", False)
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
        self.replay = Replay()
        self.model = ModelTools(
            getattr(parent, "root", None),
            row,
            self.replay,
            max((f.get("total") or 0 for f in self.mapped), default=0),
        )
        self.model.adopt.connect(self.adopt_layer)
        self.finished.connect(lambda *_: self.model.close_session())
        self.panes = QSplitter(Qt.Horizontal)
        self.panes.addWidget(self.canvas)
        self.panes.addWidget(self.model.view)
        self.panes.setSizes([385, 535])
        self.panes.setHandleWidth(7)
        if not frames and not clip:
            self.canvas.hide()
        left.addWidget(self.panes, 1)
        left.addWidget(self.model)
        left.addWidget(self.replay)
        self.replay.shown.connect(self.display)
        self.replay.locating.connect(self.locating)
        self.finished.connect(lambda *_: self.replay.reset())
        self.frames = {}
        thumb = layout(horizontal=True, gap=4)
        left.addLayout(thumb)
        for pct in frames:
            b = button(
                thumb, str(pct) + "%", lambda pct=pct: self.select(pct), "tab", 1
            )
            b.setCheckable(True)
            self.frames[pct] = b
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(346)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea, QWidget#options {background:white;}")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pane = QWidget()
        pane.setObjectName("options")
        scroll.setWidget(pane)
        columns.addWidget(scroll)
        right = layout(pane, gap=8)
        self.primary = label(right, "", "accent")
        self.primary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        manual = layout(horizontal=True, gap=6)
        right.addLayout(manual)
        label(manual, "手动输入", "accent")
        self.custom = QLineEdit()
        self.custom.setAccessibleName("手动输入问题类型")
        self.custom.setPlaceholderText("例如：接缝鼓包（仅本机）")
        self.custom.setToolTip(f"最多 {CUSTOM_ISSUE_LIMIT} 字。可与预设类型多选，清空即可取消。贡献时仅记为「其他」。")
        self.custom.setMaxLength(CUSTOM_ISSUE_LIMIT)
        self.custom.setClearButtonEnabled(True)
        self.custom.setText(row.get("custom_issue") or "")
        manual.addWidget(self.custom, 1)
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
        self.custom.textChanged.connect(self.custom_changed)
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
        self.share = QCheckBox("私下交换附详细标注。加密训练表可含主因和失败层，不含手填原文和笔迹")
        self.share.setChecked(row.get("share_annotation", False))
        main.addWidget(self.share)
        footer = layout(horizontal=True)
        main.addLayout(footer)
        self.hint = label(
            footer,
            "仅本地保存标注。贡献包默认保留主因，原图和录像留在本机。",
            "muted",
            True,
            1,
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
                self.hint.setText("无法打开录像，可手动填写层数。")

    def manual_layer(self, _):
        self.onset = None
        self.describe_onset()

    def describe_onset(self):
        if self.onset is not None and 0 <= self.onset < len(self.mapped):
            if self.mapped[self.onset].get("basis") == "ipcam":
                self.onset_label.setText(f"第 {self.onset + 1} 帧 · SD 补录，层号为估计值，请核对。")
                return
            if self.mapped[self.onset].get("basis") == "gcode":
                self.onset_label.setText(f"已定位第 {self.onset + 1} 帧 · 刀路推算。手改层号将解除关联。")
                return
            stamp = self.mapped[self.onset]["time"][11:23]
            self.onset_label.setText(
                f"已定位到第 {self.onset + 1} 帧 · {stamp}。手改层号将解除时刻关联。"
            )
        else:
            self.onset_label.setText(
                "层号按切片拍摄指令推算，确认画面对应后再填报。"
                if self.mapped and self.mapped[0].get("basis") == "gcode" else
                "换层附近请对照前后帧。收帧和曝光可能有延迟，不确定时留空。"
                if self.mapped
                else "层号从 1 起算。普通录像没有层号记录，不确定时请留空。"
            )

    def use_frame(self):
        self.replay.pause()
        if self.replay.pending:
            return
        layer = self.replay.layer
        if layer and layer <= self.layer.maximum():
            self.layer.setValue(layer)
            self.onset = self.replay.index
            self.describe_onset()

    def adopt_layer(self, layer):
        if layer > self.layer.maximum():
            self.hint.setText("所选层超出本盘层数，请核对模型。")
            return
        if layer == self.replay.layer and not self.replay.pending:
            self.use_frame()
        else:
            self.onset = None
            self.layer.setValue(layer)
            self.describe_onset()

    def locating(self, busy):
        layer = self.replay.layer
        self.take.setEnabled(bool(not busy and layer and layer <= self.layer.maximum()))

    def display(self, pix, index):
        key = ("frame", index)
        self.canvas.frames = (
            {key: pix}
            if self.mapped
            else {
                **{
                    k: v
                    for k, v in self.canvas.frames.items()
                    if not isinstance(k, tuple)
                },
                key: pix,
            }
        )
        self.select(key)
        layer = self.replay.layer
        self.model.video_frame(layer)
        self.take.setEnabled(
            bool(not self.replay.pending and layer and layer <= self.layer.maximum())
        )
        self.take.setText(
            f"确认推算的第 {layer} 层和此帧" if layer and self.replay.decoder.inferred else
            f"用第 {layer} 层和当前帧填报" if layer else "当前画面没有层号"
        )

    def sharing(self, enabled):
        self.hint.setText(
            "下一次贡献将包含详细标注，原图和录像留在本机。"
            if enabled
            else "详细标注仅存本地。贡献时只附炸单主因，不含原图和录像。"
        )

    def keyPressEvent(self, event):
        # QDialog would otherwise toggle the first outcome button on Return.
        if self.custom.hasFocus() and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.accept()
            return
        super().keyPressEvent(event)

    def custom_changed(self, text):
        if text.strip():
            if "other" not in self.issues:
                self.issues.append("other")
        elif "other" in self.issues and not self.options["other"].isChecked():
            self.issues.remove("other")
        self.update_primary()

    def toggle(self, key):
        if key in self.issues:
            self.issues.remove(key)
        else:
            self.issues.append(key)
        self.update_primary()

    def update_primary(self):
        text = self.custom.text().strip()
        other = self.options["other"]
        other.setEnabled(not text)
        other.setChecked("other" in self.issues and not text)
        if not self.issues:
            self.primary.setText("选择问题类型")
            self.primary.setToolTip("")
            return
        key = self.issues[0]
        name = text if key == "other" and text else ISSUES[key]
        short = name if len(name) <= 10 else name[:9] + "…"
        self.primary.setText(f"主要问题  ·  {short}     已选 {len(self.issues)} 项")
        self.primary.setToolTip(name)

    def select(self, pct):
        if not isinstance(pct, tuple):
            self.replay.pause()
            if pct is not None and self.replay.decoder:
                self.replay.select_thumbnail(pct)
        self.canvas.pct = pct
        self.canvas.update()
        marked = [stroke_key(s) for s in self.canvas.regions]
        for position, b in self.frames.items():
            b.setText(f"{position}%" + (" •" if position in marked else ""))
            b.setChecked(self.canvas.pct == position)

    def save(self):
        failure = self.outcome.checkedId() == 1
        text = self.custom.text()
        if text:
            try:
                text = custom_issue(text)
            except ValueError as exc:
                self.hint.setText(str(exc))
                self.custom.setFocus()
                return
        note = {
            "issues": self.issues,
            "layer": self.layer.value() or None,
            "regions": self.canvas.regions,
        }
        if self.model.view.strokes and not note["issues"] and not note["layer"]:
            note["issues"] = ["other"]
        if not any(note.values()):
            if not failure:
                self.hint.setText("请至少选择一类瑕疵，或在复核页选择「外观完成」。")
                return
            note["issues"] = ["other"]
        try:
            validate_annotation(
                dict(note, regions=[]) if self.released else note, self.layers, self.video, frame_count=len(self.mapped)
            )
        except ValueError as exc:
            self.hint.setText(str(exc))
            return
        self.values = {
            "label": "visible_failure" if failure else "visibly_complete",
            "custom_issue": text or None,
            "annotation": note,
            "share_annotation": self.share.isChecked(),
            "onset_frame": self.onset,
        }
        try:
            self.model.save_into(self.values)
        except ValueError as exc:
            self.hint.setText(str(exc))
            self.values = None
            return
        self.accept()
