"""Append explicitly verified, same-printer SD samples without altering the original evidence."""
import bisect
import hashlib
import io
import json
from datetime import datetime
from fractions import Fraction
from tempfile import TemporaryFile

from . import privacy
from .recording import RATE, number, timeline
from .timelapse import sd_appendix


def estimate_layer(events, start, end):
    """Only bracketed times on one layer are eligible. Never interpolate through a gap."""
    a = round(1000 * start.timestamp())
    b = round(1000 * end.timestamp())
    left = bisect.bisect_right(events, (a, 50001)) - 1
    right = bisect.bisect_left(events, (b, 0))
    if left < 0 or right >= len(events) or right < left or a > b:
        return None
    layer = number(events[left][1])
    for i in range(left + 1, right + 1):
        if events[i][1] != layer or events[i][0] - events[i-1][0] > 30000:
            return None
    return layer


def append_samples(store, source, run, original, samples):
    """Local repair only. Caller verifies identity, card and times before supplying JPEGs."""
    import av
    from PIL import Image

    privacy.guard(store.root)
    row = store.db.execute(
        "SELECT * FROM runs WHERE source=? AND run=? AND video=? AND video_ref='passive-v1' "
        "AND state='completed' AND ended IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM observations WHERE source=runs.source AND run=runs.run)",
        (source, run, original)
    ).fetchone()
    if not row or not (frames := timeline(store, row)):
        raise ValueError("只能补录未标注且有原始直连索引的已完成任务")
    events = [tuple(r) for r in store.db.execute(
        "SELECT received_ms,layer FROM layer_events WHERE source=? AND run=? ORDER BY received_ms,layer",
        (source, run)
    )]
    cutoff = datetime.fromisoformat(frames[-1]["time"])
    last, stop = cutoff, datetime.fromisoformat(row["ended"])
    path = store.object_path(original)
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != original:
            raise ValueError("原录像摘要不符")
    extra = []
    with TemporaryFile(dir=store.root, suffix=".avi") as tmp:
        with av.open(str(path)) as src, av.open(tmp, "w", format="avi") as out:
            video = src.streams.video[0]
            if video.codec_context.name != "mjpeg" or video.frames != len(frames):
                raise ValueError("原录像与逐帧索引不符")
            stream = out.add_stream("mjpeg", rate=RATE)
            stream.width, stream.height = video.width, video.height
            stream.pix_fmt = "yuvj420p"

            def write(data, index):
                privacy.guard(store.root)
                packet = av.Packet(data)
                packet.stream = stream
                packet.pts = packet.dts = index
                packet.time_base = Fraction(1, RATE)
                packet.duration = 1
                packet.is_keyframe = True
                out.mux(packet)

            count = 0
            for pkt in src.demux(video):
                if pkt.size:
                    write(bytes(pkt), count)
                    count += 1
            if count != len(frames):
                raise ValueError("原录像不完整")
            for start, end, data in samples:
                if not (last <= start <= end <= stop) or start <= cutoff:
                    raise ValueError("补录时间越界或顺序错误")
                with Image.open(io.BytesIO(data), formats=("JPEG",)) as photo:
                    if photo.size != (video.width, video.height):
                        raise ValueError("补录分辨率与原录像不一致")
                    photo.load()
                layer = estimate_layer(events, start, end)
                item = {"basis": "ipcam", "time": start.isoformat(), "layer": layer,
                        "total": frames[-1].get("total")}
                if end != start:
                    item["until"] = end.isoformat()
                write(data, count + len(extra))
                extra.append(item)
                last = start
        if not extra:
            raise ValueError("缺少补录画面")
        tmp.seek(0)
        with av.open(tmp) as check:
            if check.streams.video[0].frames != len(frames) + len(extra):
                raise ValueError("补录索引与视频不一致")
        tmp.seek(0)
        digest = store.put(tmp, recording=True)

    meta = dict(source=source, run=run, video=digest, original=original,
                original_count=len(frames), frames=extra)
    ref = "ipcam-append-v1:" + store.put(io.BytesIO(json.dumps(meta).encode()), recording=True)
    if len(sd_appendix(store, meta, ref)) != len(frames) + len(extra):
        raise ValueError("补录索引无法回读")
    privacy.guard(store.root)
    with store.db:
        result = store.db.execute(
            "UPDATE runs SET video=?,video_ref=? WHERE source=? AND run=? AND video=? "
            "AND state='completed' AND video_ref='passive-v1' AND NOT EXISTS "
            "(SELECT 1 FROM observations WHERE source=runs.source AND run=runs.run)",
            (digest, ref, source, run, original)
        )
        if result.rowcount != 1:
            raise ValueError("任务或标注已变化，保留原录像")
    return digest
