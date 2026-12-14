"""One-job A1 camera sampler. No desktop capture, cloud login, G-code or motion commands."""

import argparse
import hashlib
import io
import json
import socket
import struct
import time
from datetime import datetime
from pathlib import Path

from PIL import Image

from . import desktop, privacy
from .bambu_cloud import source
from .local_printer import credentials


def read_frame(stream, received=None):
    header = stream.read(16)
    if len(header) != 16:
        raise EOFError("视频连接已关闭，未收到帧头")
    size = struct.unpack_from("<I", header)[0]
    if not 64 <= size <= 2 * 1024 * 1024:
        raise ValueError("摄像机帧长度异常")
    data = stream.read(size)
    if len(data) != size or not data.startswith(b"\xff\xd8"):
        raise ValueError("未收到完整 JPEG")
    if received is not None:
        received()
    with Image.open(io.BytesIO(data), formats=("JPEG",)) as photo:
        if not 0 < photo.width <= 4096 or not 0 < photo.height <= 2160:
            raise ValueError("视频分辨率异常")
        photo.load()
        return data, photo.size


def pictures(host, ctx, code, received=None, *, on_stream=None):
    if not (len(code) == 8 and code.isascii() and code.isalnum()):
        raise ValueError("需要 8 位局域网访问码")
    if not ctx.check_hostname and not getattr(ctx, "serial", None):
        raise ValueError("请先验证设备证书")
    with (
        socket.create_connection((host, 6000), timeout=7) as conn,
        ctx.wrap_socket(conn, server_hostname=host) as tls,
    ):
        tls.settimeout(10)
        if on_stream is not None and not on_stream(tls):
            return
        tls.sendall(struct.pack("<4I32s32s", 64, 12288, 0, 0, b"bblp", code.encode("ascii")))
        with tls.makefile("rb") as stream:
            while True:
                yield read_frame(stream, received)


def current(root):
    privacy.guard(root)
    if (root / "停止设备采集").exists() or (root / "停止本盘跟拍").exists():
        raise InterruptedError("已停止跟拍")
    path = root / "连续采集.json"
    if not path.exists() or time.time() - path.stat().st_mtime > 15:
        raise InterruptedError("设备状态已过期")
    row = desktop.state(root)
    if row.get("stage") != "printing" or not row.get("run") or row.get("last_error"):
        raise InterruptedError("此盘已结束或状态不可用")
    if row.get("video_enabled") is False:
        raise InterruptedError("本设备已关闭视频")
    return row


class Sampler:
    def __init__(self, folder, *, existing=False):
        self.folder = folder
        self.folder.mkdir(exist_ok=existing, parents=True)
        self.first = None
        self.last_time = None
        self.seen = 0
        self.count = 0
        self.changes = 0
        self.layer = None
        self.digest = None
        self.saved_digest = None
        self.pending = None

    def accept(self, data, size, report, clock, *, timing=None):
        if self.first is None:
            self.first = clock
        self.seen += 1
        digest = hashlib.sha256(data).digest()
        changed = digest != self.digest
        if self.digest is not None and changed:
            self.changes += 1
        self.digest = digest
        layer = report.get("layer_num")
        if type(layer) is not int or layer < 0:
            layer = None
        due = self.last_time is None or clock - self.last_time >= 10
        fresh_layer = layer is not None and layer != self.layer
        if timing and timing.get("gap"):
            self.pending = None
            due = True
        if fresh_layer and self.pending:
            old_data, old_digest, old_clock, old_item = self.pending
            if old_digest != digest and old_digest != self.saved_digest:
                old_item["trigger"] = "before_change"
                self.write(old_data, old_digest, old_clock, old_item)
        self.pending = None
        if digest == self.saved_digest:
            return False
        item = {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "layer": layer,
            "total": report.get("total_layer_num"),
            "progress": report.get("mc_percent"),
            "size": size,
            "trigger": "layer" if fresh_layer else "interval",
            "seen": self.seen,
            "changes": self.changes,
            "elapsed": round(clock - self.first, 2),
        }
        if timing:
            item.update(timing)
        if not (due or fresh_layer):
            if timing:
                # Hold just the last unsaved JPEG and its original receipt timestamp.
                self.pending = data, digest, clock, item
            return False
        self.write(data, digest, clock, item)
        return True

    def write(self, data, digest, clock, item):
        layer = item["layer"]
        name = f"{self.count+1:05d}_层{layer if layer is not None else '未知'}.jpg"
        item["frame"] = name
        # One writer per library. Never leave a failed append blocking the next frame.
        entry = (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        path = self.folder / name
        with (self.folder / "帧索引.jsonl").open("ab", buffering=0) as index:
            offset = index.tell()
            frame = path.open("xb")
            try:
                with frame:
                    frame.write(data)
                if index.write(entry) != len(entry):
                    raise OSError("帧索引写入不完整")
            except OSError:
                index.truncate(offset)
                path.unlink(missing_ok=True)
                raise
        self.count += 1
        self.layer, self.last_time, self.saved_digest = layer, clock, digest


def capture(root, seconds):
    initial = current(root)
    host = desktop.address(initial["host"])
    serial, code, ctx = credentials(host, desktop.discover(root)["ca"])
    if source(serial) != initial["source"]:
        raise ValueError("打印机身份与记录不一致")
    start = time.monotonic()
    sampler = Sampler(root / "被动抽帧" / datetime.now().strftime("%Y%m%d_%H%M%S_相机直连"))
    frames = pictures(host, ctx, code)
    result = "达到本次时限"
    try:
        for data, size in frames:
            live = current(root)
            if (live["source"], live["run"], live["host"]) != (initial["source"], initial["run"], host):
                result = "设备或任务改变"
                break
            if sampler.accept(data, size, live["report"], time.monotonic()):
                print(f"保存 {sampler.count} 帧，收到 {sampler.seen} 帧，分辨率 {size}", flush=True)
            if time.monotonic() - start >= seconds:
                break
    except InterruptedError:
        result = "本盘结束、状态中断或已关闭记录"
    except (OSError, EOFError, ValueError):
        result = "摄像机未返回有效帧，连接已关闭"
        raise
    finally:
        frames.close()
        (sampler.folder / "结束.txt").write_text(result, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="运行数据", type=Path)
    parser.add_argument("--seconds", type=int, default=90)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 14400:
        parser.error("测试时长范围为 1 到 14400 秒")
    try:
        capture(args.data.resolve(), args.seconds)
    except (OSError, EOFError, KeyError, ValueError) as exc:
        raise SystemExit(
            f"直连跟拍未完成，请检查设备授权、任务状态和视频通道。{type(exc).__name__}"
        ) from None


if __name__ == "__main__":
    main()
