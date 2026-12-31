"""In-process local playback. Only a matching per-frame index supplies layer numbers."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import av
from PySide6.QtCore import QBuffer, QIODevice, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QSlider, QSpinBox, QWidget

from .desktop_ui import button, label, layout
from .recording import RATE, number
from .timelapse import playback_map


def clip_for_row(store, params):
    from .dashboard import api, local_rows, public_row, rid

    row = next((r for r in local_rows(store) if rid(r) == params["id"]), None)
    if not row or not row["video"] or row["released"] or public_row(row)["version"] != params["version"]:
        raise ValueError("录像已变化，请刷新后重新选择。")
    path = store.object_path(row["video"])
    if not path.is_file():
        raise ValueError("本地录像文件缺失")
    frames, bound = playback_map(store, row)
    # The path stays inside the desktop process, never the HTTP API.
    result = {} if frames else api(store, "frames", params)
    return {**result, "clip": {"path": str(path), "frames": frames, "bound": bound,
                               "completed": row["state"] == "completed"}}


def display_time(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    return f"{minutes:02d}:{ms // 1000:02d}.{ms % 1000:03d}"


def _image(frame, width=None):
    """Detach pixels from FFmpeg. Only the GUI thread constructs a QPixmap."""
    width = width or frame.width
    height = max(1, round(frame.height * width / frame.width))
    rgb = frame.reformat(width=width, height=height, format="rgb24")
    plane = rgb.planes[0]
    return QImage(memoryview(plane), width, height, plane.line_size, QImage.Format_RGB888).copy()


class PreviewCache:
    """One bounded in-memory scrub cache, shared by the viewer and its review dialog."""

    LIMIT = 32 * 1024 * 1024

    def __init__(self):
        self.images = {}
        self.size = 0
        self.users = 0
        self.stop = threading.Event()
        self.task = None

    def acquire(self, clip, decoder):
        self.users += 1
        if self.users != 1 or decoder.count > 1800:
            return
        # A separate container lets playback seek while the preview scans forward.
        pool = ThreadPoolExecutor(1, thread_name_prefix="replay-thumbnail")
        self.task = pool.submit(self.build, clip["path"], decoder.rate, decoder.count)
        pool.shutdown(wait=False)

    def release(self):
        self.users -= 1
        if self.users == 0:
            self.stop.set()
            self.images.clear()

    def build(self, path, rate, count):
        try:
            with av.open(path) as container:
                stream = container.streams.video[0]
                stream.thread_count = 2
                stream.thread_type = "AUTO"
                width = min(stream.width, 640, max(160, int(11000 / count**.5)))
                for frame in container.decode(stream):
                    if self.stop.is_set():
                        return
                    if frame.pts is None:
                        continue
                    seconds = float((frame.pts - (stream.start_time or 0)) * stream.time_base)
                    index = round(seconds * rate)
                    if not 0 <= index < count or abs(seconds - index / rate) > .0005:
                        continue
                    buf = QBuffer()
                    buf.open(QIODevice.WriteOnly)
                    if not _image(frame, width).save(buf, "JPEG", 82):
                        return
                    data = bytes(buf.data())
                    if self.stop.is_set() or self.size + len(data) > self.LIMIT:
                        return
                    self.images[index] = data
                    self.size += len(data)
        except (OSError, ValueError, RuntimeError, IndexError):
            # Previews are optional. The foreground request still verifies the original PTS.
            return


class Decoder:
    def __init__(self, clip):
        self.container = av.open(clip["path"])
        try:
            self.stream = self.container.streams.video[0]
            self.intra = self.stream.codec_context.name in ("mjpeg", "png", "rawvideo")
            self.stream.thread_count = 1 if self.intra else 4
            if not self.intra:
                self.stream.thread_type = "AUTO"
            self.frames = clip["frames"]
            self.inferred = bool(self.frames and self.frames[0].get("basis") == "gcode")
            self.rate = RATE if self.frames and not self.inferred else float(self.stream.average_rate or 25)
            self.rate = max(.1, min(120, self.rate))
            self.duration = float(self.stream.duration * self.stream.time_base
                                  if self.stream.duration else (self.container.duration or 0) / av.time_base)
            self.count = len(self.frames) or max(1, round(self.duration * self.rate))
            if self.frames and (self.stream.frames != self.count or
                                abs(self.duration - self.count / self.rate) > .001):
                raise ValueError("录像帧数或时长与层号索引不符")
            self.last = -2
            self.iterator = None
        except Exception:
            self.close()
            raise

    def close(self):
        self.container.close()

    def read(self, index, cancelled=None):
        target = index / self.rate
        step = index - self.last
        if self.iterator is None or not 1 <= step <= (1 if self.intra else 12):
            offset = int(target / float(self.stream.time_base) + .00001)
            self.container.seek(offset + (self.stream.start_time or 0), stream=self.stream)
            self.iterator = self.container.decode(self.stream)
        for frame in self.iterator:
            if cancelled is not None and cancelled.is_set():
                self.iterator = None
                return None
            stamp = (float((frame.pts - (self.stream.start_time or 0)) * self.stream.time_base)
                     if frame.pts is not None else None)
            if stamp is not None and stamp + .0005 < target:
                continue
            if self.frames and (stamp is None or abs(stamp - target) > .0005):
                raise ValueError("解码时间与层号索引不一致，已停止定位")
            self.last = index
            return _image(frame), stamp if stamp is not None else target
        raise ValueError("该时刻没有可解码画面")


class Reader:
    """A single owner serializes FFmpeg seeks. Superseded requests never queue up."""

    def __init__(self, clip, decoder):
        self.decoder = decoder
        self.cache = clip.get("_cache")
        if self.cache is None or self.cache.stop.is_set():
            self.cache = clip["_cache"] = PreviewCache()
        self.cache.acquire(clip, decoder)
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="replay-seek")
        self.job = self.cancel = None
        self.closed = False

    def discard(self):
        if self.cancel is not None:
            self.cancel.set()
            self.job.cancel()

    def request(self, index):
        self.discard()
        self.cancel = threading.Event()
        self.job = self.pool.submit(self.decoder.read, index, self.cancel)
        return self.job

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.discard()
        self.cache.release()
        try:
            self.pool.submit(self.decoder.close)
        except RuntimeError:
            # Interpreter shutdown has joined the executor before Qt destroyed the window.
            self.decoder.close()
        self.pool.shutdown(wait=False)


class Replay(QWidget):
    shown = Signal(object, int)
    locating = Signal(bool)
    missing_layer = Signal(int)

    def __init__(self):
        super().__init__()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.PreciseTimer)
        self.timer.timeout.connect(self.tick)
        self.decoder = self.clip = self.index = self.layer = None
        self.reader = self.future = self.wanted = None
        self.first, self.by_layer, self.ordinals = {}, {}, []
        self.cursor_layer = None
        self.pending = False
        self.play_step = False
        self.poll = QTimer(self)
        self.poll.setInterval(8)
        self.poll.timeout.connect(self.complete)
        self.preview = QTimer(self)
        self.preview.setSingleShot(True)
        self.preview.setInterval(25)
        self.preview.timeout.connect(self.scrub)
        self.settle = QTimer(self)
        self.settle.setSingleShot(True)
        self.settle.setInterval(65)
        self.settle.timeout.connect(self.fetch)
        box = layout(self, gap=4)
        info = layout(horizontal=True, gap=6)
        box.addLayout(info)
        self.info = label(info, "", "accent", True, 1)
        self.clock = label(info, "", "muted")
        self.position = QSlider(Qt.Horizontal)
        self.position.setAccessibleName("录像进度，左右键逐帧查看")
        box.addWidget(self.position)
        self.position.valueChanged.connect(self.drag)
        self.position.sliderPressed.connect(self.pause)
        self.position.sliderReleased.connect(self.fetch)
        self.local_bar = QWidget()
        local = layout(self.local_bar, horizontal=True, gap=8)
        box.addWidget(self.local_bar)
        self.local_count = label(local, "", "accent")
        self.local_count.setMinimumWidth(self.local_count.fontMetrics().horizontalAdvance("本层画面  999 / 999"))
        self.local_pos = QSlider(Qt.Horizontal)
        self.local_pos.setAccessibleName("本层画面，左右键在本层内逐帧查看")
        self.local_pos.setToolTip("仅切换这一层保留的画面，不会跳到相邻层")
        self.local_pos.setPageStep(1)
        self.local_pos.sliderPressed.connect(self.pause)
        self.local_pos.valueChanged.connect(self.drag_local)
        self.local_pos.sliderReleased.connect(self.fetch)
        local.addWidget(self.local_pos, 1)
        tools = layout(horizontal=True, gap=5)
        box.addLayout(tools)
        self.play = button(tools, "播放", self.toggle, "primary")
        self.prev = button(tools, "上一帧", lambda: self.seek(self.wanted - 1))
        self.next = button(tools, "下一帧", lambda: self.seek(self.wanted + 1))
        tools.addStretch()
        self.jump_label = label(tools, "跳至", "muted")
        self.target = QSpinBox()
        self.target.setSuffix(" 层")
        self.target.setKeyboardTracking(False)
        self.target.setMinimumWidth(86)
        self.target.setAccessibleName("要跳转的打印层号")
        self.target.setToolTip("输入层号后回车，或用上下箭头直接跳转")
        self.target.lineEdit().textEdited.connect(self.pause)
        self.target.valueChanged.connect(self.jump_to_layer)
        tools.addWidget(self.target)
        self.hint = label(box, "", "muted", True)
        for b in (self.play, self.prev, self.next):
            b.setAutoDefault(False)
            b.setStyleSheet("padding:5px 9px;")
        self.hide()

    def reset(self):
        self.pause()
        self.cancel_request()
        if self.reader:
            self.destroyed.disconnect(self.reader.close)
            self.reader.close()
        self.reader = self.wanted = None
        self.decoder = self.clip = self.index = self.layer = None
        self.first, self.by_layer, self.ordinals = {}, {}, []
        self.cursor_layer = None
        self.hide()

    def load(self, clip, index=0):
        self.reset()
        decoder = Decoder(clip)
        self.decoder, self.clip = decoder, clip
        self.gaps = {}
        self.coverage = ""
        last = None
        total = 0
        for i, frame in enumerate(decoder.frames):
            layer = number(frame.get("layer"))
            total = max(total, number(frame.get("total")) or 0, layer or 0)
            if layer:
                self.first.setdefault(layer, i)
                bucket = self.by_layer.setdefault(layer, [])
                bucket.append(i)
                if last and layer > last + 1:
                    self.gaps[i] = (last + 1, layer - 1)
                last = layer
            self.ordinals.append(len(self.by_layer.get(layer, ())))
        if decoder.frames and decoder.frames[-1].get("basis") == "ipcam":
            direct = next((r for r in reversed(decoder.frames) if r.get("basis") != "ipcam"), None)
            if direct and direct.get("layer"):
                self.coverage = f"直连只到第 {direct['layer']} 层，后有 SD 补录"
        elif clip.get("completed") and last and total > last and not decoder.inferred:
            self.coverage = f"末段缺帧 · 录像只到第 {last}/{total} 层"
        self.local_bar.setVisible(bool(self.first))
        with QSignalBlocker(self.target):
            self.target.setRange(1, total or 50000)
        self.target.setVisible(bool(self.first))
        self.jump_label.setVisible(bool(self.first))
        self.position.blockSignals(True)
        self.position.setRange(0, decoder.count - 1)
        self.position.blockSignals(False)
        self.timer.setInterval(max(1, round(1000 / decoder.rate)))
        self.reader = Reader(clip, decoder)
        self.destroyed.connect(self.reader.close)
        self.info.setText("正在打开画面…")
        self.hint.clear()
        self.show()
        self.seek(max(0, min(index, decoder.count - 1)))

    def jump_to_layer(self, layer):
        self.pause()
        if layer not in self.first:
            self.cancel_request()
            self.missing(layer)
            self.missing_layer.emit(layer)
            self.hint.setText(f"第 {layer} 层没有留存画面，当前画面未切换。标注时只记录所选层号。")
            return
        self.seek(self.first[layer])

    def toggle(self):
        if self.timer.isActive():
            self.pause()
        else:
            if self.wanted == self.decoder.count - 1:
                self.seek(0)
            if self.decoder and self.wanted < self.decoder.count - 1:
                self.timer.start()
                self.play.setText("暂停")

    def pause(self):
        self.timer.stop()
        self.play.setText("播放")
        # A click to draw or tag during playback must freeze the frame actually shown.
        if self.pending and self.play_step:
            self.cancel_request()
            self.set_position(self.index)

    def hideEvent(self, event):
        self.pause()
        super().hideEvent(event)

    def tick(self):
        if self.pending:
            return
        if self.index is None or self.index + 1 >= self.decoder.count:
            self.pause()
        else:
            self.request(self.index + 1)

    def seek(self, index):
        self.pause()
        if self.decoder and 0 <= index < self.decoder.count:
            self.request(index)

    def cancel_request(self):
        self.poll.stop()
        self.preview.stop()
        self.settle.stop()
        if self.reader:
            self.reader.discard()
        self.future = None
        self.pending = False
        self.play_step = False

    def set_position(self, index):
        self.wanted = index
        self.position.blockSignals(True)
        self.position.setValue(index)
        self.position.blockSignals(False)
        self.prev.setEnabled(index > 0)
        self.next.setEnabled(index + 1 < self.decoder.count)
        self.play.setEnabled(self.decoder.count > 1)
        if self.decoder.frames:
            layer = number(self.decoder.frames[index].get("layer"))
            self.local_cursor(layer, self.ordinals[index])

    def local_cursor(self, layer, ordinal):
        self.cursor_layer = layer
        count = len(self.by_layer.get(layer, ()))
        self.local_pos.blockSignals(True)
        self.local_pos.setRange(1, max(1, count))
        self.local_pos.setValue(max(1, ordinal))
        self.local_pos.blockSignals(False)
        self.local_pos.setEnabled(count > 1)
        self.local_count.setText(
            f"本层画面  {ordinal} / {count}" if count else
            f"第 {layer} 层无画面" if layer else "当前画面无层号"
        )

    def missing(self, layer):
        if self.index is not None:
            self.set_position(self.index)
        with QSignalBlocker(self.target):
            self.target.setValue(layer)
        self.local_cursor(layer, 0)
        self.locating.emit(True)

    def drag_local(self, ordinal):
        indices = self.by_layer.get(self.cursor_layer, ())
        if 1 <= ordinal <= len(indices):
            self.drag(indices[ordinal - 1])

    def select_thumbnail(self, pct):
        self.pause()
        self.cancel_request()
        if self.decoder:
            self.index = round(pct / 100 * (self.decoder.count - 1))
            self.set_position(self.index)
            self.clock.setText(display_time(self.index / self.decoder.rate))
            self.info.setText(f"普通录像 · {pct}% 采样画面")
            self.locating.emit(False)

    def drag(self, index):
        self.pause()
        if self.decoder:
            self.request(index, dragging=True)

    def request(self, index, dragging=False):
        self.reader.discard()
        self.poll.stop()
        self.future = None
        self.set_position(index)
        self.play_step = self.timer.isActive()
        if not self.pending:
            self.pending = True
            if not self.play_step:
                self.locating.emit(True)
        if not self.timer.isActive():
            if not self.preview.isActive():
                self.preview.start()
        if dragging:
            self.settle.start()
        else:
            self.fetch()

    def scrub(self):
        if not self.pending:
            return
        index = self.wanted
        jpeg = self.reader.cache.images.get(index)
        if jpeg is not None:
            pix = QPixmap()
            if pix.loadFromData(jpeg, "JPEG"):
                self.present(index, pix, index / self.decoder.rate)
                self.hint.setText("快速预览 · 正在定位原帧")
                return
        self.hint.setText(f"正在定位 {display_time(index / self.decoder.rate)} · 第 {index+1} 帧")
        if self.decoder.intra:
            self.fetch()

    def fetch(self):
        self.settle.stop()
        if self.pending and self.future is None:
            self.future = self.reader.request(self.wanted)
            self.poll.start()

    def complete(self):
        job = self.future
        if job is None or not job.done():
            return
        self.poll.stop()
        self.preview.stop()
        self.future = None
        self.pending = False
        self.play_step = False
        try:
            image, pts = job.result()
        except (ValueError, OSError, RuntimeError, IndexError, TypeError):
            self.pause()
            self.layer = None
            self.hint.setText("原帧无法定位，请另选时刻。当前画面不可用于填报。")
            self.locating.emit(True)
            return
        self.present(self.wanted, QPixmap.fromImage(image), pts)
        self.locating.emit(False)

    def present(self, index, pix, pts):
        self.index = index
        self.clock.setText(f"{display_time(pts)} / {display_time(self.decoder.duration)}")
        self.layer = None
        if self.decoder.frames:
            frame = self.decoder.frames[index]
            self.layer = number(frame["layer"])
            if self.layer:
                with QSignalBlocker(self.target):
                    self.target.setValue(self.layer)
            name = f"第 {self.layer} 层" if self.layer else "层号未知"
            if frame.get("basis") == "ipcam":
                span = frame["time"][11:19]
                if frame.get("until"):
                    span += "–" + frame["until"][11:19]
                estimate = f"约第 {self.layer} 层" if self.layer else "层号未知"
                self.info.setText(f"SD 补录 · {estimate} · {span} · 第 {index+1} 帧")
                self.hint.setText("按监控片段和本机层号记录估计，画面不连续，填报前请核对。"
                                  if self.layer else "此段无法确认具体层号，画面仅供参考。")
                self.shown.emit(pix, index)
                return
            if self.decoder.inferred:
                phase = "收尾" if frame.get("tail") else "层内拍摄"
                self.info.setText(f"刀路推算 · {name} · {phase} · 第 {index+1} 帧")
                self.hint.setText(
                    "按切片拍摄指令顺序对齐 · 收尾画面归入末层，填报前请核对。"
                    if frame.get("tail") else
                    "按切片拍摄指令顺序对齐 · 层号表示当时的程序层，画面可能在该层挤出前拍摄。"
                )
                self.shown.emit(pix, index)
                return
            stamp = datetime.fromisoformat(frame["time"])
            speed = f" · {frame['speed_pct']}%" if frame.get("speed_pct") else ""
            self.info.setText(f"{name}{speed}  ·  {stamp:%H:%M:%S}.{stamp.microsecond//1000:03d}  ·  第 {index+1} 帧")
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
                if index:
                    prior = datetime.fromisoformat(self.decoder.frames[index - 1]["time"])
                    interval = (stamp - prior).total_seconds()
                    if interval > 0:
                        text = f"跟拍恢复 · 距上一帧 {interval:.1f} 秒，期间可能缺帧"
            elif self.gaps and not self.coverage:
                text += " · 本盘有缺层"
            if self.coverage:
                text += " · " + self.coverage
            self.hint.setText(text)
        else:
            self.info.setText("普通录像 · 层号未知")
            self.hint.setText("没有同步层号记录，请根据实物手动填写。")
        self.shown.emit(pix, index)
