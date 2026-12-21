"""One local camera per LAN recorder. The MQTT callback, not file polling,
synchronizes JPEG arrival to a particular run. No printer commands are sent.
"""
import hashlib
import json
import queue
import shutil
import socket
import ssl
import threading
import time
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryFile

from . import layer_stats, privacy

RATE = 10
STALE = 15
REFRESH_AFTER = 8
STREAM_TIMEOUT = 30
FROZEN_AFTER = 90
ACTIVE = {"PREPARE", "SLICING", "RUNNING", "PAUSE"}


def number(value):
    return value if type(value) is int and 1 <= value <= 50000 else None


def changed_task(old, new):
    def different(key):
        a, b = old.get(key), new.get(key)
        return a not in (None, "", "0", 0) and b not in (None, "", "0", 0) and a != b

    return (old.get("gcode_state") in ("RUNNING", "PAUSE")
            and new.get("gcode_state", old.get("gcode_state")) in ACTIVE
            and (different("task_id") or different("subtask_id") or different("gcode_file")
                 or (number(old.get("layer_num")) and number(new.get("layer_num"))
                     and new["layer_num"] < old["layer_num"])))


class Reports(queue.Queue):
    """Capture the most recent device delta even if FTPS blocks the main worker."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.epoch = self.consumed = 0
        self.segment = 0
        self.awaiting_state = False
        self.state_time = None
        self.current = {}
        self.last = self.layer_time = self.transition = None
        self.refresh = None
        self.next_refresh = 0

    def put(self, event):
        with self.lock:
            now = time.monotonic()
            previous = self.current.get("gcode_state")
            if event.get("_metrics_reset"):
                self.segment += 1
                self.awaiting_state = True
                self.current.pop("spd_mag", None)
                self.current.pop("spd_lvl", None)
                # Keep the old layer only for detecting a new job. It cannot stamp a frame.
                self.last = self.layer_time = self.transition = None
                super().put((self.epoch, event))
                return
            status = event.get("gcode_state", previous)
            if "gcode_state" in event:
                self.state_time = now
                self.awaiting_state = False
            if ("connection" in event or (previous in ACTIVE) != (status in ACTIVE)
                    or changed_task(self.current, event)):
                self.epoch += 1
                self.current = {"gcode_state": status} if "connection" not in event else {}
                self.layer_time = self.transition = None
            elif previous != status and status in ACTIVE:
                # A pause is a break in the stream, not an end of the job.
                self.segment += 1
                self.layer_time = self.transition = None
                self.next_refresh = 0
            if "layer_num" in event:
                if self.transition is None or self.current.get("layer_num") != event["layer_num"]:
                    self.transition = now
                self.layer_time = now
            layer_stats.merge_speed(self.current, event)
            self.current.update(event)
            self.last = now
            super().put((self.epoch, event))

    def get(self, *args, **kwargs):
        self.consumed, event = super().get(*args, **kwargs)
        return event

    def snapshot(self, epoch, segment=None):
        refresh = None
        sample = None
        with self.lock:
            clock = time.monotonic()
            if epoch != self.epoch or (segment is not None and segment != self.segment):
                return None
            running = self.current.get("gcode_state") == "RUNNING" and not self.awaiting_state
            stale_layer = self.layer_time is None or clock - self.layer_time >= REFRESH_AFTER
            stale_state = self.state_time is None or clock - self.state_time >= 30
            # A long layer can produce only progress deltas. Never mark a request as a reply.
            if (self.refresh and clock >= self.next_refresh
                    and (self.awaiting_state or (stale_layer if running else stale_state))):
                self.next_refresh = clock + REFRESH_AFTER
                refresh = self.refresh
            if (running and self.last is not None and clock - self.last <= STALE
                    and self.layer_time is not None and number(self.current.get("layer_num"))):
                timing = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                          "report_age_ms": round(1000 * (clock - self.last)),
                          "layer_age_ms": round(1000 * (clock - self.layer_time)),
                          "since_change_ms": round(1000 * (clock - self.transition))}
                if self.current.get("spd_mag"):
                    timing["speed_pct"] = self.current["spd_mag"]
                sample = clock, self.current.copy(), timing
        # Keep MQTT outside the lock and never retroactively relabel the JPEG already received.
        if refresh:
            try:
                refresh()
            except (OSError, RuntimeError, ValueError):
                pass  # Resume only when an actual report arrives.
        return sample


def timeline(store, row):
    result = store.db.execute(
        "SELECT frames FROM camera_timelines WHERE source=? AND run=? AND video=?",
        (row["source"], row["run"], row["video"]),
    ).fetchone()
    if not result:
        return []
    return json.loads(result[0])


def attach(store, state, digest, frames):
    """A timeline belongs to one exact video and run, even across multiple A1s."""
    if not frames:
        raise ValueError("没有可用的相机帧")
    keys = ("time", "layer", "total", "report_age_ms", "layer_age_ms", "since_change_ms", "gap", "trigger")
    clean = []
    for frame in frames:
        datetime.fromisoformat(frame["time"])
        item = {k: frame[k] for k in keys if k in frame}
        speed = frame.get("speed_pct")
        if type(speed) is int and 1 <= speed <= 1000:
            item["speed_pct"] = speed
        item["layer"] = number(item.get("layer"))
        item["total"] = number(item.get("total"))
        if item["total"] and (item["layer"] or 0) > item["total"]:
            item["layer"] = None
        clean.append(item)
    identity = state["source"], state["run"]
    with store.db:
        updated = store.db.execute(
            "UPDATE runs SET video=?,video_ref='passive-v1' WHERE source=? AND run=? AND video IS NULL",
            (digest, *identity),
        )
        if updated.rowcount != 1:
            raise ValueError("该盘已有录像或任务已变化")
        store.db.execute("INSERT INTO camera_timelines VALUES(?,?,?,?)",
                         (*identity, digest, json.dumps(clean, separators=(",", ":"))))
    state.update(video=digest, video_seconds=len(frames) / RATE, camera_frames=len(frames))


def staging(root, state):
    key = hashlib.sha256(f"{state['source']}/{state['run']}".encode()).hexdigest()
    return Path(root) / "相机暂存" / key


def latest_preview(root, state, *, pixels=False):
    """Read only the last committed line. The recorder writes the JPEG before its index."""
    folder = staging(root, state)
    index = folder / "帧索引.jsonl"
    try:
        if not index.is_file() or index.resolve() != index.absolute():
            return None
        with index.open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - 8192))
            tail = f.read(8192).rpartition(b"\n")[0].rstrip()
        if not tail:
            return None
        entry = json.loads(tail.rsplit(b"\n", 1)[-1])
        layer = number(entry["layer"])
        name = entry["frame"]
        seq = int(name.split("_", 1)[0])
        if not layer or seq < 1 or name != f"{seq:05d}_层{layer}.jpg":
            return None
        stamp = datetime.fromisoformat(entry["time"]).astimezone()
        path = folder / name
        if path.is_symlink() or not path.is_file():
            return None
        result = {"count": seq, "layer": layer, "time": stamp.isoformat()}
        if pixels:
            with path.open("rb") as image:
                data = image.read(8 * 1024 * 1024 + 1)
            if len(data) <= 8 * 1024 * 1024 and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
                result["jpeg"] = data
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # A partial index, a disappearing file during archival or a damaged row is not fatal.
        return None


def archive(store, state):
    """Remux the original JPEGs without re-encoding, interpolation or B frames."""
    folder = staging(store.root, state)
    index = folder / "帧索引.jsonl"
    if not index.is_file() or state.get("video") or store.released(state["source"], state["run"]):
        return False
    import av

    frames = [json.loads(s) for s in index.read_text(encoding="utf-8").splitlines() if s]
    if not frames:
        return False
    with TemporaryFile(dir=store.root, suffix=".avi") as tmp:
        with av.open(tmp, "w", format="avi") as output:
            stream = output.add_stream("mjpeg", rate=RATE)
            stream.width, stream.height = frames[0]["size"]
            stream.pix_fmt = "yuvj420p"
            for i, item in enumerate(frames):
                privacy.guard(store.root)
                name = item["frame"]
                if (name != f"{i+1:05d}_层{item['layer']}.jpg" or item["size"] != frames[0]["size"]
                        or (folder / name).is_symlink()):
                    raise ValueError("相机帧索引不一致")
                packet = av.Packet((folder / name).read_bytes())
                packet.stream = stream
                packet.pts = packet.dts = i
                packet.duration = 1
                packet.time_base = Fraction(1, RATE)
                packet.is_keyframe = True
                output.mux(packet)
        tmp.seek(0)
        with av.open(tmp) as check:
            if check.streams.video[0].frames != len(frames) or next(check.decode(video=0), None) is None:
                raise ValueError("录像与帧索引不一致")
        tmp.seek(0)
        digest = store.put(tmp, recording=True)
    privacy.guard(store.root)
    attach(store, state, digest, frames)
    last = frames[-1]["layer"]
    report = state.get("report", {})
    end = number(report.get("layer_num"))
    if report.get("gcode_state") == "FINISH":
        end = number(report.get("total_layer_num")) or end
    state["camera_last_layer"] = last
    state["camera_status"] = (f"录像只到第 {last} 层 · 设备结束于第 {end} 层"
                              if end and last < end else "已保存直连录像")
    for item in frames:
        (folder / item["frame"]).unlink(missing_ok=True)
    index.unlink()
    if not any(folder.iterdir()):
        folder.rmdir()
    return True


def resume(folder):
    from .passive import Sampler

    if not folder.exists():
        return Sampler(folder)
    index = folder / "帧索引.jsonl"
    items = ([json.loads(s) for s in index.read_text(encoding="utf-8").splitlines() if s]
             if index.is_file() else [])
    sampler = Sampler(folder, existing=True)
    if items:
        item = items[-1]
        sampler.count = len(items)
        sampler.seen = item["seen"]
        sampler.layer = item["layer"]
        sampler.changes = item["changes"]
    return sampler


class Camera:
    def __init__(self, root, reports, host, ctx, code):
        self.root = root
        self.reports = reports
        self.connection = (host, ctx, code)
        self.stop = threading.Event()
        self.writer = threading.Lock()
        self.status = "等待打印"
        self.job = None
        self.thread = None
        self.count = 0
        self.stream_lock = threading.Lock()
        self.stream = None
        self.last_received = None
        self.last_issue = None
        self.restarts = 0
        self.last_layer = None

    def interrupt(self, message):
        self.status = message
        self.last_issue = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
                           "status": message, "frames": self.count}

    def update(self, state):
        state.update(camera_status=self.status, camera_frames=self.count)
        if self.last_issue:
            state["camera_last_issue"] = self.last_issue
        if self.restarts:
            state["camera_restarts"] = self.restarts
        if self.last_layer:
            state["camera_last_layer"] = self.last_layer

    def disconnect(self, *, force=False):
        """Wake a blocked TLS read on pause, loss of telemetry, shutdown or a hung stream."""
        with self.stream_lock:
            if not self.stream:
                return
            sock, segment = self.stream
            if (not force and segment == self.reports.segment
                    and time.monotonic() - self.last_received < STREAM_TIMEOUT):
                return
            self.stream = None
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass

    def allowed(self):
        return not (self.stop.is_set() or privacy.paused(self.root)
                    or (self.root / "停止设备采集").exists()
                    or (self.root / "停止本盘跟拍").exists())

    def start(self, state):
        if not self.allowed() or state.get("video"):
            self.disconnect(force=True)
            return
        identity = state["source"], state["run"]
        if self.job is not None and self.job != identity:
            return
        if self.thread and self.thread.is_alive():
            self.disconnect()
            return
        epoch = self.reports.consumed
        if epoch != self.reports.epoch:
            return
        if self.job is None:
            self.job = identity
            self.restarts = state.get("camera_restarts", 0)
        else:
            self.restarts += 1
        self.thread = threading.Thread(target=self.worker, args=(staging(self.root, state), epoch),
                                       daemon=True, name="A1 camera")
        self.thread.start()

    def worker(self, folder, epoch):
        # Retry even if preparing the local index or decoding a JPEG failed outside the stream.
        while self.allowed() and epoch == self.reports.epoch:
            try:
                self.record(folder, epoch)
                break
            except Exception as exc:
                self.interrupt(f"跟拍异常 · {type(exc).__name__} · 等待重试")
                self.stop.wait(10)
                self.restarts += 1

    def record(self, folder, epoch):
        from .passive import pictures

        sampler = resume(folder)
        self.count = sampler.count
        self.last_layer = sampler.layer
        stamp = None

        def bind(sock):
            with self.stream_lock:
                if not self.allowed() or epoch != self.reports.epoch or segment != self.reports.segment:
                    return False
                self.stream = sock, segment
                self.last_received = time.monotonic()
                return True

        def received():
            nonlocal stamp
            self.last_received = time.monotonic()
            stamp = self.reports.snapshot(epoch, segment) if self.allowed() else None

        first = True
        backoff = 1
        while self.allowed() and epoch == self.reports.epoch:
            segment = self.reports.segment
            if not self.reports.snapshot(epoch, segment):
                if self.reports.awaiting_state:
                    self.status = "状态连接中断 · 等待重连"
                elif self.reports.current.get("gcode_state") == "PAUSE":
                    self.status = "打印已暂停 · 恢复后自动续录"
                else:
                    self.status = "等待本盘新鲜层号"
                self.stop.wait(.25)
                continue
            self.status = "正在连接相机"
            stamp = None
            stream = pictures(*self.connection, received=received, on_stream=bind)
            opened = time.monotonic()
            retry = None
            try:
                for data, size in stream:
                    if (not self.allowed() or stamp is None or epoch != self.reports.epoch
                            or segment != self.reports.segment):
                        break
                    clock, report, timing = stamp
                    layer = report["layer_num"]
                    if sampler.layer and layer < sampler.layer:
                        retry = "层号回退，等待核对本盘层号"
                        break
                    if first and sampler.count:
                        timing["gap"] = True
                    # The same lock seals the index at job end, including an in-flight JPEG.
                    with self.writer:
                        if not self.allowed() or epoch != self.reports.epoch:
                            return
                        if segment != self.reports.segment:
                            break
                        if shutil.disk_usage(self.root).free < 1024**3:
                            retry = "剩余空间不足，等待恢复"
                            backoff = 30
                            break
                        if sampler.accept(data, size, report, clock, timing=timing):
                            first = False
                            self.count = sampler.count
                            self.last_layer = sampler.layer
                            backoff = 1
                        elif clock - max(opened, sampler.last_time or opened) >= FROZEN_AFTER:
                            retry = "画面长时间未更新，等待重连"
                            break
                    self.status = "直连抽帧中"
                else:
                    retry = "相机流已关闭，等待重连"
            except ssl.SSLCertVerificationError:
                retry = "相机证书验证失败，等待重新验证"
                backoff = 30
            except (OSError, EOFError, ValueError) as exc:
                retry = f"相机流中断 · {type(exc).__name__} · 等待重连"
            finally:
                with self.stream_lock:
                    self.stream = None
                stream.close()
            if not self.allowed() or epoch != self.reports.epoch:
                return
            if retry and segment == self.reports.segment:
                self.interrupt(retry)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 30)
            self.restarts += 1
            first = True

    def close(self):
        self.stop.set()
        self.disconnect(force=True)
        with self.writer:
            pass

    def finish(self, store, state):
        self.close()
        if not self.job or (state["source"], state["run"]) != self.job:
            return
        self.update(state)
        try:
            if not archive(store, state):
                state["camera_status"] = self.status
        except Exception as exc:
            state["camera_status"] = "直连录像未归档 · " + type(exc).__name__
