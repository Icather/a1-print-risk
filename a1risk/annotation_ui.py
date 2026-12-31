"""3D defect painting with synchronized, read-only video evidence."""

from copy import deepcopy

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QGridLayout,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QWidget,
)

from .annotations import (
    CUSTOM_ISSUE_LIMIT, ISSUES, MAX_ENTRIES, SCALE, annotation_entries,
    custom_issue, stroke_key, validate_annotation,
)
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
        p.fillRect(self.rect(), QColor("#101114"))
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


class EntryList(QListWidget):
    def mousePressEvent(self, event):
        # Selecting a different row would seek its stored frame before the
        # context menu could capture the location the user just found.
        if event.button() == Qt.RightButton:
            event.accept()
            return
        super().mousePressEvent(event)


class Review(QDialog):
    def __init__(self, parent, row, frames, active, fail=True, *, clip=None, index=0):
        super().__init__(parent)
        self.setWindowTitle("a1炸单检测套件  ·  标注问题")
        self.setMinimumSize(805, 515)
        bounds = self.screen().availableGeometry()
        self.resize(min(1410, bounds.width() - 55), min(850, bounds.height() - 72))
        self.setObjectName("review")
        self.entries = deepcopy(annotation_entries(row))
        for source_index, entry in enumerate(self.entries):
            entry["source_index"] = source_index
        self.was_grouped = len(self.entries) > 1
        self.entry_index = 0
        note = self.entries[0]
        self.mapped = clip["frames"] if clip else []
        self.frame_ready = False
        self.picked_layer = None
        self.onset = note.get("onset_frame")
        self.layers = row["layers"] or max(
            (f.get("total") or 0 for f in self.mapped), default=0
        )
        self.released = row.get("video_released", False)
        self.video = row["video"]
        self.issues = note["issues"]
        self.values = None
        main = layout(self, margin=17, gap=12)
        top = layout(horizontal=True)
        main.addLayout(top)
        label(top, "标注问题", "title")
        label(top, "找到问题后点右侧「＋」标注当前层，每条可多选问题", "muted")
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
        self.canvas = Canvas(frames, note["regions"])
        self.replay = Replay()
        self.model = ModelTools(
            getattr(parent, "root", None),
            row,
            self.replay,
            max((f.get("total") or 0 for f in self.mapped), default=0),
            entries=self.entries,
        )
        self.model.layer_picked.connect(self.pick_layer)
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
        self.replay.missing_layer.connect(self.pick_layer)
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
        sidebar = layout(gap=7)
        columns.addLayout(sidebar)
        actions = layout(horizontal=True, gap=5)
        sidebar.addLayout(actions)
        self.add_entry = button(actions, "＋ 新增标注", self.new_entry, "primary", 1)
        self.remove_entry = button(actions, "删除本条", self.delete_entry, "link")
        for control in (self.add_entry, self.remove_entry):
            control.setAutoDefault(False)
            control.setStyleSheet("padding:6px 8px;")
        self.entry_list = EntryList()
        self.entry_list.setAccessibleName("分层标注列表")
        self.entry_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.entry_list.customContextMenuRequested.connect(self.entry_menu)
        self.entry_list.setFixedSize(346, 96)
        self.entry_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.entry_list.setTextElideMode(Qt.ElideRight)
        self.entry_list.setStyleSheet(
            "QListWidget {background:#1e2026; border:1px solid #393d45; border-radius:6px;}"
            "QListWidget::item {color:#d2d8df; padding:4px 8px; border-radius:4px;}"
            "QListWidget::item:selected {background:#254b47; color:#b3f5de;}"
        )
        sidebar.addWidget(self.entry_list)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(346)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea, QWidget#options {background:#16171b;}")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pane = QWidget()
        pane.setObjectName("options")
        scroll.setWidget(pane)
        sidebar.addWidget(scroll, 1)
        right = layout(pane, gap=8)
        line = layout(horizontal=True)
        right.addLayout(line)
        label(line, "首次出现层", "accent")
        self.layer = QSpinBox()
        self.layer.setAccessibleName("本条首次出现层")
        self.layer.setRange(0, min(int(self.layers or 50000), 50000))
        self.layer.setSpecialValueText("不确定")
        self.layer.setValue(note.get("layer") or 0)
        self.layer.setMinimumSize(105, 33)
        line.addWidget(self.layer)
        label(line, f"/ {self.layers} 层" if self.layers else "总层数未知", "muted")
        self.layer.valueChanged.connect(self.manual_layer)
        self.onset_label = label(right, "", "muted", True)
        self.describe_onset()
        label(right, "问题类型（可多选）", "accent")
        manual = layout(horizontal=True, gap=6)
        right.addLayout(manual)
        label(manual, "手动输入", "accent")
        self.custom = QLineEdit()
        self.custom.setAccessibleName("手动输入问题类型")
        self.custom.setPlaceholderText("例如：接缝鼓包")
        self.custom.setToolTip(f"最多 {CUSTOM_ISSUE_LIMIT} 字。可与预设类型多选，清空即可取消。训练表中归为「其他」。")
        self.custom.setMaxLength(CUSTOM_ISSUE_LIMIT)
        self.custom.setClearButtonEnabled(True)
        self.custom.setText(note.get("custom_issue") or "")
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
        self.refresh_entries()
        self.entry_list.currentRowChanged.connect(self.switch_entry)
        self.model.view.changed.connect(self.refresh_current)
        self.model.loaded.connect(self.model_loaded)
        self.update_issue_controls()
        right.addStretch()
        footer = layout(horizontal=True)
        main.addLayout(footer)
        self.hint = label(
            footer,
            "每个问题都计入统计，整盘结果只计一次。手填原文与笔迹仅随单独授权的加密原件提供。",
            "muted",
            True,
            1,
        )
        self.default_hint = self.hint.text()
        button(footer, "取消", self.reject)
        save_title = "保存标注" if row.get("video") else "已核对实物，保存标注"
        button(footer, save_title, self.save, "primary")
        self.select(active if active in frames else next(iter(frames), None))
        if clip:
            try:
                self.replay.load(clip, self.onset if self.onset is not None else index)
                if active in frames and not self.mapped:
                    self.select(active)
            except (OSError, ValueError, IndexError, RuntimeError):
                self.locating(True)
                self.hint.setText("无法打开录像，可手动填写层数。")

    def describe_entry(self, index):
        entry = self.entries[index]
        item = self.entry_list.item(index)
        layer = f"第 {entry['layer']} 层" if entry["layer"] else "层号待定"
        names = [entry.get("custom_issue") if k == "other" and entry.get("custom_issue")
                 else ISSUES[k] for k in entry["issues"]]
        title = "、".join(names) or "待选问题"
        count = self.model.stroke_count(entry)
        ink = f" · {count} 笔" if count else ""
        item.setText(f"第 {index + 1} 条   {layer}   ·   {title}{ink}")
        frame = entry.get("onset_frame")
        item.setToolTip(item.text() + (f" · 第 {frame + 1} 帧" if frame is not None else "")
                        + "\n右键可用当前位置修正本条。")

    def refresh_entries(self):
        with QSignalBlocker(self.entry_list):
            while self.entry_list.count() > len(self.entries):
                self.entry_list.takeItem(self.entry_list.count() - 1)
            for i in range(len(self.entries)):
                if self.entry_list.count() <= i:
                    self.entry_list.addItem("")
                self.describe_entry(i)
            self.entry_list.setCurrentRow(self.entry_index)
        self.update_add_button()
        self.remove_entry.setEnabled(len(self.entries) > 1)

    def refresh_current(self):
        # All controls edit the current draft only. Browsing video or the model
        # never changes the reported layer or captures a new frame by itself.
        self.entries[self.entry_index].update(
            issues=self.issues, layer=self.layer.value() or None, regions=self.canvas.regions,
            custom_issue=self.custom.text() or None, onset_frame=self.onset,
        )
        self.describe_entry(self.entry_index)

    def switch_entry(self, index, *, locate=True):
        if not 0 <= index < len(self.entries):
            return
        self.replay.pause()
        if locate:
            self.picked_layer = None
        self.entry_index = index
        entry = self.entries[index]
        self.issues = entry["issues"]
        self.onset = entry.get("onset_frame")
        self.canvas.regions = entry["regions"]
        self.canvas.update()
        with QSignalBlocker(self.layer), QSignalBlocker(self.custom):
            self.layer.setValue(entry["layer"] or 0)
            self.custom.setText(entry.get("custom_issue") or "")
        for key, option in self.options.items():
            option.setChecked(key in self.issues)
        self.refresh_entries()
        self.update_issue_controls()
        self.describe_onset()
        self.hint.setText(self.default_hint)
        self.model.select_entry(entry)
        if locate and self.replay.decoder:
            if self.onset is not None:
                self.replay.seek(self.onset)
            elif entry["layer"] and self.replay.first:
                # Partial recordings may end before the reported layer. Going
                # through the spin box could silently clamp it to a different one.
                self.replay.jump_to_layer(entry["layer"])
        self.update_thumbnails()

    def model_loaded(self):
        self.picked_layer = None
        self.refresh_entries()

    def pick_layer(self, layer):
        # A user-selected toolpath or a gap in the recording can supply a layer,
        # never the video frame still on screen from the preceding position.
        self.picked_layer = layer or None
        self.update_add_button()

    def position_for_entry(self):
        if self.picked_layer:
            return self.picked_layer, None
        if self.frame_ready and self.replay.layer and self.replay.index is not None:
            return self.replay.layer, self.replay.index
        return None, None

    def update_add_button(self):
        layer, frame = self.position_for_entry()
        seeking = self.replay.pending and not self.replay.play_step
        invalid = layer and layer > self.layer.maximum()
        if seeking:
            text, tip = "正在定位画面…", "定位到原帧后即可标注。"
        elif invalid:
            text, tip = "层号超出本盘范围", "请核对模型和录像，或手动填写层号。"
        elif frame is not None:
            approx = self.mapped[frame].get("basis") in ("gcode", "ipcam")
            text = f"＋ 标注{'约' if approx else ''}第 {layer} 层和此帧"
            tip = f"记下第 {frame + 1} 帧和{'估算' if approx else ''}层号，保留已有标注。"
        elif layer:
            text, tip = f"＋ 标注第 {layer} 层", "只记所选层号，不关联录像画面。"
        else:
            text, tip = "＋ 新增标注", "当前没有可用层号，可手动填写或留空。"
        self.add_entry.setText(text)
        self.add_entry.setToolTip(tip + " 右键标注列表可修正已有条目。")
        self.add_entry.setEnabled(not seeking and not invalid and len(self.entries) < MAX_ENTRIES)

    def new_entry(self):
        self.replay.pause()
        if self.replay.pending:
            return
        layer, frame = self.position_for_entry()
        if layer and layer > self.layer.maximum():
            return
        self.refresh_current()
        for i, entry in enumerate(self.entries):
            if entry["issues"] or entry["regions"] or self.model.stroke_count(entry):
                continue
            if not entry["layer"] or (entry["layer"], entry.get("onset_frame")) == (layer, frame):
                break
        else:
            if len(self.entries) >= MAX_ENTRIES:
                return
            i = len(self.entries)
            self.entries.append({"issues": [], "regions": [], "model_strokes": 0})
        self.entries[i].update(layer=layer, onset_frame=frame)
        self.switch_entry(i, locate=False)
        if not layer:
            self.layer.setFocus()
            self.layer.selectAll()

    def entry_menu(self, point):
        item = self.entry_list.itemAt(point)
        if not item:
            return
        self.replay.pause()
        layer, frame = self.position_for_entry()
        if self.replay.pending or not layer or layer > self.layer.maximum():
            self.hint.setText("先在录像或刀路中选好层号，再右键修正标注。")
            return
        menu = QMenu()
        detail = f"和第 {frame + 1} 帧" if frame is not None else "（不关联录像）"
        index = self.entry_list.row(item)
        action = menu.addAction(f"将第 {index + 1} 条修正为第 {layer} 层{detail}")
        if menu.exec(self.entry_list.viewport().mapToGlobal(point)) == action:
            self.correct_entry(index, layer, frame)

    def correct_entry(self, index, layer, frame):
        self.refresh_current()
        self.entries[index].update(layer=layer, onset_frame=frame)
        self.switch_entry(index, locate=False)

    def delete_entry(self):
        if len(self.entries) < 2:
            return
        entry = self.entries[self.entry_index]
        count = self.model.stroke_count(entry)
        if count and not self.model.view.geo:
            self.hint.setText("请等原标注模型加载后再删除带笔迹的标注。")
            return
        if self.released and entry["regions"]:
            self.hint.setText("录像已清理，不能删除原画面笔迹。")
            return
        if (entry["issues"] or entry["layer"] or entry["regions"] or count) and QMessageBox.question(
            self, "删除本条标注", "删除选中的问题及其笔迹？其他标注会保留，保存后生效。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self.entries.pop(self.entry_index)
        self.switch_entry(min(self.entry_index, len(self.entries) - 1))

    def manual_layer(self, _):
        self.onset = None
        self.describe_onset()
        self.refresh_current()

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

    def locating(self, busy):
        self.frame_ready = not busy and bool(self.mapped)
        self.picked_layer = None
        self.update_add_button()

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

    def keyPressEvent(self, event):
        # QDialog would otherwise toggle the first outcome button on Return.
        if any(widget.hasFocus() for widget in (
            self.custom, self.layer, self.entry_list, self.replay.target, self.model.layer
        )) and event.key() in (
            Qt.Key_Return, Qt.Key_Enter
        ):
            event.accept()
            return
        super().keyPressEvent(event)

    def custom_changed(self, text):
        if text.strip():
            if "other" not in self.issues:
                self.issues.append("other")
        elif "other" in self.issues and not self.options["other"].isChecked():
            self.issues.remove("other")
        self.update_issue_controls()

    def toggle(self, key):
        if key in self.issues:
            self.issues.remove(key)
        else:
            self.issues.append(key)
        self.update_issue_controls()

    def update_issue_controls(self):
        self.refresh_current()
        text = self.custom.text().strip()
        other = self.options["other"]
        other.setEnabled(not text)
        other.setChecked("other" in self.issues and not text)

    def select(self, pct):
        if not isinstance(pct, tuple):
            self.replay.pause()
            if pct is not None and self.replay.decoder:
                self.replay.select_thumbnail(pct)
        self.canvas.pct = pct
        self.canvas.update()
        self.update_thumbnails()

    def update_thumbnails(self):
        marked = [stroke_key(s) for s in self.canvas.regions]
        for position, b in self.frames.items():
            b.setText(f"{position}%" + (" •" if position in marked else ""))
            b.setChecked(self.canvas.pct == position)

    def save(self):
        failure = self.outcome.checkedId() == 1
        self.refresh_current()
        entries = []
        for index, draft in enumerate(self.entries):
            try:
                text = custom_issue(draft["custom_issue"]) if draft.get("custom_issue") else None
                part = {k: draft[k] for k in ("issues", "layer", "regions")}
                count = self.model.stroke_count(draft)
                if count and not part["issues"] and not part["layer"]:
                    part["issues"] = ["other"]
                if not any(part.values()):
                    if len(self.entries) > 1:
                        raise ValueError("请补充问题、层号或笔迹，或删除这条空标注。")
                    if not failure:
                        raise ValueError("请至少选择一类瑕疵，或在复核页选择「外观完成」。")
                    part["issues"] = ["other"]
                if not (self.released and part["regions"]):
                    validate_annotation(part, self.layers, self.video, frame_count=len(self.mapped))
                entries.append(dict(part, custom_issue=text, onset_frame=draft.get("onset_frame"),
                                    model_strokes=count, source_index=draft.get("source_index")))
            except ValueError as exc:
                self.switch_entry(index)
                self.hint.setText(f"第 {index + 1} 条标注 · {exc}")
                if draft.get("custom_issue"):
                    self.custom.setFocus()
                return
        self.values = {"label": "visible_failure" if failure else "visibly_complete"}
        if len(entries) > 1 or self.was_grouped:
            self.values["annotation"] = {"entries": entries}
        else:
            (entry,) = entries
            self.values.update(
                annotation={k: entry[k] for k in ("issues", "layer", "regions")},
                custom_issue=entry["custom_issue"],
                onset_frame=entry["onset_frame"],
            )
        try:
            self.model.save_into(self.values)
        except ValueError as exc:
            self.hint.setText(str(exc))
            self.values = None
            return
        self.accept()
