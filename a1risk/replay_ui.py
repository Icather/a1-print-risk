"""In-process local playback. Only a matching per-frame index supplies layer numbers."""
from datetime import datetime

import av
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QSlider, QSpinBox, QWidget

from .desktop_ui import button, label, layout
from .recording import RATE, number, timeline


def clip_for_row(store, params):
    from .dashboard import api, local_rows, public_row, rid

    row = next((r for r in local_rows(store) if rid(r) == params["id"]), None)
    if not row or not row["video"] or public_row(row)["version"] != params["version"]:
        raise ValueError("录像已变化，请刷新后重新选择。")
    path = store.object_path(row["video"])
    if not path.is_file():
        raise ValueError("本地录像文件缺失")
    frames = timeline(store, row)
    # The path stays inside the desktop process, never the HTTP API.
    result = {} if frames else api(store, "frames", params)
    return {**result, "clip": {"path": str(path), "frames": frames}}


def display_time(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    return f"{minutes:02d}:{ms // 1000:02d}.{ms % 1000:03d}"


class Decoder:
    def __init__(self, clip):
        self.container = av.open(clip["path"])
        try:
            self.stream = self.container.streams.video[0]
            self.stream.thread_count = 2
            self.frames = clip["frames"]
            self.rate = RATE if self.frames else float(self.stream.average_rate or 25)
            self.rate = max(.1, min(120, self.rate))
            self.duration = float(self.stream.duration * self.stream.time_base
                                  if self.stream.duration else (self.container.duration or 0) / av.time_base)
            self.count = len(self.frames) or max(1, round(self.duration * self.rate))
            if self.frames and (self.stream.frames != self.count or
                                abs(self.duration - self.count / RATE) > .001):
                raise ValueError("录像帧数或时长与层号索引不符")
            self.last = -2
            self.iterator = None
        except Exception:
            self.close()
            raise

    def close(self):
        self.container.close()

    def read(self, index):
        target = index / self.rate
        if index != self.last + 1 or self.iterator is None:
            offset = int(target / float(self.stream.time_base) + .00001)
            self.container.seek(offset + (self.stream.start_time or 0), stream=self.stream)
            self.iterator = self.container.decode(self.stream)
        for frame in self.iterator:
            stamp = (float((frame.pts - (self.stream.start_time or 0)) * self.stream.time_base)
                     if frame.pts is not None else None)
            if stamp is not None and stamp + .0005 < target:
                continue
            if self.frames and (stamp is None or abs(stamp - target) > .0005):
                raise ValueError("解码时间与层号索引不一致，已停止定位")
            self.last = index
            image = frame.to_image().convert("RGB")
            raw = image.tobytes()
            pix = QPixmap.fromImage(QImage(raw, image.width, image.height, image.width * 3,
                                           QImage.Format_RGB888))
            return pix, stamp if stamp is not None else target
        raise ValueError("该时刻没有可解码画面")


class Replay(QWidget):
    shown = Signal(object, int)

    def __init__(self):
        super().__init__()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.tick)
        self.decoder = self.clip = self.index = self.layer = None
        box = layout(self, gap=4)
        info = layout(horizontal=True, gap=6)
        box.addLayout(info)
        self.info = label(info, "", "accent", True, 1)
        self.clock = label(info, "", "muted")
        self.position = QSlider(Qt.Horizontal)
        self.position.setAccessibleName("录像进度，左右键逐帧查看")
        box.addWidget(self.position)
        self.position.valueChanged.connect(self.seek)
        self.position.sliderPressed.connect(self.pause)
        tools = layout(horizontal=True, gap=5)
        box.addLayout(tools)
        self.play = button(tools, "播放", self.toggle, "primary")
        self.prev = button(tools, "上一帧", lambda: self.seek(self.index - 1))
        self.next = button(tools, "下一帧", lambda: self.seek(self.index + 1))
        tools.addStretch()
        self.target = QSpinBox()
        self.target.setSuffix(" 层")
        self.target.setKeyboardTracking(False)
        self.target.setMinimumWidth(86)
        self.target.setAccessibleName("要跳转的打印层号")
        tools.addWidget(self.target)
        self.go = button(tools, "跳到层", self.jump, "link")
        self.hint = label(box, "", "muted", True)
        for b in (self.play, self.prev, self.next, self.go):
            b.setAutoDefault(False)
            b.setStyleSheet("padding:5px 9px;")
        self.hide()

    def reset(self):
        self.pause()
        if self.decoder:
            self.decoder.close()
        self.decoder = self.clip = self.index = self.layer = None
        self.hide()

    def load(self, clip, index=0):
        self.reset()
        decoder = Decoder(clip)
        self.decoder, self.clip = decoder, clip
        self.first = {}
        self.gaps = {}
        last = None
        total = 0
        for i, frame in enumerate(decoder.frames):
            layer = number(frame.get("layer"))
            total = max(total, number(frame.get("total")) or 0, layer or 0)
            if layer:
                self.first.setdefault(layer, i)
                if last and layer > last + 1:
                    self.gaps[i] = (last + 1, layer - 1)
                last = layer
        self.target.setRange(1, total or 50000)
        self.target.setVisible(bool(self.first))
        self.go.setVisible(bool(self.first))
        self.position.blockSignals(True)
        self.position.setRange(0, decoder.count - 1)
        self.position.blockSignals(False)
        self.timer.setInterval(max(1, round(1000 / decoder.rate)))
        self.show()
        self.render(max(0, min(index, decoder.count - 1)))

    def jump(self):
        self.pause()
        layer = self.target.value()
        if layer not in self.first:
            self.hint.setText(f"第 {layer} 层没有留存画面，当前画面未切换。可手动填写层号。")
            return
        self.seek(self.first[layer])

    def toggle(self):
        if self.timer.isActive():
            self.pause()
        else:
            if self.index == self.decoder.count - 1:
                self.seek(0)
            if self.decoder and self.index < self.decoder.count - 1:
                self.timer.start()
                self.play.setText("暂停")

    def pause(self):
        self.timer.stop()
        self.play.setText("播放")

    def hideEvent(self, event):
        self.pause()
        super().hideEvent(event)

    def tick(self):
        if self.index + 1 < self.decoder.count:
            self.render(self.index + 1)
        if self.decoder and self.index + 1 >= self.decoder.count:
            self.pause()

    def seek(self, index):
        self.pause()
        if self.decoder and 0 <= index < self.decoder.count:
            self.render(index)

    def render(self, index):
        try:
            pix, pts = self.decoder.read(index)
        except (ValueError, OSError, RuntimeError, IndexError) as exc:
            self.pause()
            self.position.blockSignals(True)
            self.position.setValue(self.index or 0)
            self.position.blockSignals(False)
            self.hint.setText("该帧无法定位，画面停留在上一次成功解码的位置。")
            if self.index is None:
                self.reset()
                raise ValueError("录像和索引无法核对，请检查本地文件。") from exc
            return
        self.index = index
        self.position.blockSignals(True)
        self.position.setValue(index)
        self.position.blockSignals(False)
        self.prev.setEnabled(index > 0)
        self.next.setEnabled(index + 1 < self.decoder.count)
        self.play.setEnabled(self.decoder.count > 1)
        self.clock.setText(f"{display_time(pts)} / {display_time(self.decoder.duration)}")
        self.layer = None
        if self.decoder.frames:
            frame = self.decoder.frames[index]
            self.layer = number(frame["layer"])
            if self.layer:
                self.target.setValue(self.layer)
            stamp = datetime.fromisoformat(frame["time"])
            name = f"第 {self.layer} 层" if self.layer else "层号未知"
            self.info.setText(f"{name}  ·  {stamp:%H:%M:%S}.{stamp.microsecond//1000:03d}  ·  第 {index+1} 帧")
            age = frame.get("layer_age_ms")
            marker = frame.get("since_change_ms")
            if age is not None:
                text = f"层号上报距收帧 {age/1000:.3f} 秒"
                if frame.get("trigger") == "before_change" or (marker is not None and marker <= 3000):
                    text += " · 临近换层，建议复核相邻帧"
                elif age >= 15000:
                    text += " · 层号较久未刷新，请复核"
                else:
                    text += " · 以设备上报为准"
            else:
                text = "按收帧时设备状态定位，未记录上报延迟"
            if index in self.gaps:
                a, b = self.gaps[index]
                text = f"第 {a if a == b else f'{a}–{b}'} 层缺帧 · 已恢复收帧"
            elif frame.get("gap"):
                text = "此处跟拍恢复，之前可能缺帧"
            elif self.gaps:
                text += " · 本盘有缺层"
            self.hint.setText(text)
        else:
            self.info.setText("普通录像 · 层号未知")
            self.hint.setText("没有同步层号记录，请根据实物手动填写。")
        self.shown.emit(pix, index)
