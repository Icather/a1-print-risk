"""Conservative replay-only alignment for original, bound SD-card timelapses."""

import hashlib
import json
import re
import zipfile
from functools import lru_cache
from pathlib import PurePosixPath

from .recording import number, timeline

LAYER = re.compile(rb";\s*layer num/total_layer_count:\s*(\d+)\s*/\s*(\d+)", re.I)
FLAG = b"M1002 judge_flag timelapse_record_flag"


def trigger_layers(stream, total, count, toolpath):
    """Map a verified plate's ordered camera commands, never video percentages."""
    digest = hashlib.sha256()
    current = reported = notified = 0
    armed = capturing = ended = False
    events = []
    last_block = 0
    for line in stream:
        digest.update(line)
        raw = line.lstrip()
        if not raw.startswith((b";", b"M")):
            continue
        match = LAYER.match(raw)
        if match:
            layer, declared = map(int, match.groups())
            if (declared != total or layer != current + 1 or layer > total or ended
                    or capturing or (current and (not events or events[-1] != current))):
                return ()
            current = layer
            continue
        cmd = raw.partition(b";")[0].strip()
        if cmd.startswith(b"M73 L"):
            if cmd != f"M73 L{current}".encode():
                return ()
            reported = current
        elif cmd.startswith(b"M991 "):
            if cmd == b"M991 S0 P-1":
                if not capturing or current != total or ended:
                    return ()
                ended = True
            elif cmd == f"M991 S0 P{current - 1}".encode() and current:
                notified = current
            else:
                return ()
        elif cmd == FLAG:
            armed = True
        elif armed and cmd:
            if cmd != b"M622 J1" or capturing:
                return ()
            armed, capturing = False, True
            last_block = len(events)
        elif cmd == b"M623":
            capturing = False
        elif cmd.startswith(b"M971"):
            if (not capturing or ended or not current or current != reported or current != notified
                    or cmd != b"M971 S11 C11 O0" or len(events) >= count):
                return ()
            events.append(current)
    if (not ended or current != total or len(events) != count or digest.hexdigest() != toolpath
            or not events or events[-1] != total or capturing):
        return ()
    # The final block contains exposures after the last layer. Check it is separate.
    tail = last_block if last_block and events[last_block - 1] == total else len(events)
    return tuple((layer, i >= tail) for i, layer in enumerate(events))


@lru_cache(maxsize=8)
def _index(package, plate, toolpath, total, video, fingerprint):
    import av
    from .geometry import code_stream

    with av.open(str(video)) as container:
        stream = container.streams.video[0]
        if (container.format.name != "avi" or stream.codec_context.name != "mjpeg"
                or not stream.average_rate or not stream.duration
                or not total <= stream.frames <= 200000
                or abs(float(stream.duration * stream.time_base * stream.average_rate) - stream.frames) > .01):
            return ()
        count = stream.frames
    ref = {"kind": "3mf" if zipfile.is_zipfile(package) else "gcode", "plate": plate}
    with code_stream(package, ref) as data:
        return trigger_layers(data, total, count, toolpath)


def playback_map(store, row):
    """The original telemetry table always wins. Estimates never go into it."""
    actual = timeline(store, row)
    if actual or row["state"] != "completed" or not row["toolpath"] or not row["plate"]:
        return actual, None
    binding = store.db.execute(
        "SELECT r.video_ref, a.package FROM runs r JOIN archives a USING(source,archive) "
        "WHERE r.source=? AND r.run=? AND r.video=? AND a.parse_error IS NULL",
        (row["source"], row["run"], row["video"]),
    ).fetchone()
    if not binding:
        return [], None
    ref = PurePosixPath(binding[0] or "")
    if str(ref.parent).lower() not in ("/timelapse", "/sdcard/timelapse") or ref.suffix.lower() != ".avi":
        return [], None
    try:
        total = number(json.loads(row["features"] or "{}").get("layer_count"))
        if not total:
            return [], None
        package, video = store.object_path(binding[1]), store.object_path(row["video"])
        fingerprint = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in (package, video))
        events = _index(package, row["plate"], row["toolpath"], total, video, fingerprint)
        if events:
            return [
                {"layer": n, "total": total, "basis": "gcode", "tail": tail}
                for n, tail in events
            ], (binding[1], row["plate"])
    except (OSError, ValueError, IndexError, RuntimeError, zipfile.BadZipFile, ImportError):
        pass  # An incompatible slice must not prevent ordinary video replay.
    return [], None
