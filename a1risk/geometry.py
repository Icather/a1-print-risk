"""Local, file-backed STL and extrusion geometry. Positions are millimetres."""

import hashlib
import json
import math
import os
import re
import struct
import time
import zipfile
from array import array
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

MAX_BYTES = 1024**3
MAX_SEGMENTS = 12_000_000
MAX_FACES = 2_000_000
LOD = 220_000
FIELDS = re.compile(rb"([XYZERIJ])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
LAYER = re.compile(
    rb";\s*(?:layer num/total_layer_count|layer number)\s*:\s*(\d+)", re.IGNORECASE
)
CURA = re.compile(rb";\s*LAYER:\s*(\d+)", re.IGNORECASE)
HEIGHT = re.compile(rb";\s*(?:Z_HEIGHT|Z):\s*([+\-0-9.]+)", re.IGNORECASE)
VERTEX = re.compile(rb"\bvertex\s+(\S+)\s+(\S+)\s+(\S+)", re.IGNORECASE)


@dataclass
class Geometry:
    ref: dict
    data: np.ndarray
    offsets: list
    heights: list
    bounds: np.ndarray
    cached: bool

    @property
    def layers(self):
        return len(self.heights)

    def layer_of(self, index):
        return bisect_right(self.offsets, index) if self.layers else None

    def span(self, layer):
        if not self.layers:
            return 0, len(self.data)
        if not 1 <= layer <= self.layers:
            raise ValueError("该层不在刀路范围内")
        return self.offsets[layer - 1], self.offsets[layer]


def _check(stop):
    if stop and stop.is_set():
        raise InterruptedError("已切换模型")


def _bounds(data, stop):
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    for start in range(0, len(data), 65536):
        _check(stop)
        block = data[start : start + 65536].reshape(-1, 3)
        lo = np.minimum(lo, block.min(0))
        hi = np.maximum(hi, block.max(0))
    if (
        not np.isfinite([lo, hi]).all()
        or np.abs([lo, hi]).max() > 1e5
        or np.max(hi - lo) < 1e-6
    ):
        raise ValueError("几何范围无效，请检查单位和文件内容")
    return np.array([lo, hi], dtype="f4")


def _stl(path, out, stop):
    size = path.stat().st_size
    with path.open("rb") as f:
        head = f.read(84)
        count = struct.unpack_from("<I", head, 80)[0] if len(head) == 84 else 0
        if count and size == 84 + count * 50:
            if count > MAX_FACES:
                raise ValueError("STL 超过 200 万个三角面，请先简化")
            dt = np.dtype([("normal", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")])
            while count:
                _check(stop)
                n = min(65536, count)
                np.frombuffer(f.read(n * 50), dtype=dt)["v"].copy().tofile(out)
                count -= n
        else:
            f.seek(0)
            points = array("f")
            total = 0
            for i, line in enumerate(f):
                if i % 2048 == 0:
                    _check(stop)
                if len(line) > 65536:
                    raise ValueError("STL 行长度异常")
                for row in VERTEX.finditer(line):
                    points.extend(float(v) for v in row.groups())
                    total += 1
                if len(points) >= 65536:
                    points.tofile(out)
                    points = array("f")
                if total > MAX_FACES * 3:
                    raise ValueError("STL 超过 200 万个三角面，请先简化")
            if not total or total % 3:
                raise ValueError("无法识别三角网格，请使用二进制或 ASCII STL")
            points.tofile(out)
    return [], []


def _arc(x, y, nx, ny, args, cw):
    """Approximate XY arcs to a sagitta of ~0.035 mm, with exact endpoints."""
    if b"I" in args or b"J" in args:
        cx, cy = x + args.get(b"I", 0), y + args.get(b"J", 0)
    else:
        radius = args.get(b"R", 0)
        d = math.hypot(nx - x, ny - y)
        if not d or abs(radius) < d / 2:
            yield nx, ny
            return
        scale = math.sqrt(max(0, radius * radius - d * d / 4)) / d
        if cw != (radius < 0):
            scale = -scale
        cx, cy = (x + nx) / 2 - (ny - y) * scale, (y + ny) / 2 + (nx - x) * scale
    radius = math.hypot(x - cx, y - cy)
    a = math.atan2(y - cy, x - cx)
    span = (math.atan2(ny - cy, nx - cx) - a) % math.tau
    if cw:
        span -= math.tau
    elif not span:
        span = math.tau
    count = max(1, min(512, math.ceil(abs(span) * math.sqrt(radius / 0.28))))
    for i in range(1, count):
        angle = a + span * i / count
        yield cx + radius * math.cos(angle), cy + radius * math.sin(angle)
    yield nx, ny


def _paths(stream, out, stop, progress):
    x = y = z = e = 0.0
    relative = extruder = custom = False
    layer = 0
    fallback_z = explicit = None
    heights, offsets = [], [0]
    coords = array("f")
    count = 0
    used = 0
    # Ignore calibration moves in front of the first actual slice marker.
    for line_no, raw in enumerate(stream):
        used += len(raw)
        if used > MAX_BYTES or len(raw) > 1024 * 1024:
            raise ValueError("刀路超过 1 GiB 或含异常长行，请先简化")
        if line_no % 4096 == 0:
            _check(stop)
            if progress:
                progress(used, layer)
            time.sleep(0)
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith(b";"):
            if raw.startswith((b"; FEATURE:", b";TYPE:")):
                custom = b"custom" in raw.lower()
                continue
            if raw.lower().startswith(
                (b"; filament end gcode", b"; machine end gcode", b"; end gcode")
            ):
                break
            m = HEIGHT.match(raw)
            if m:
                explicit = float(m[1])
                continue
            if fallback_z is not None and (
                LAYER.match(raw)
                or CURA.match(raw)
                or raw.upper()
                in (b"; CHANGE_LAYER", b";LAYER_CHANGE", b"; LAYER_CHANGE")
            ):
                # Startup extrusions seen before the slicer's first real layer.
                layer, count, coords = 0, 0, array("f")
                fallback_z = explicit = None
                heights, offsets = [], [0]
                out.seek(0)
                out.truncate()
            m, zero = LAYER.match(raw), CURA.match(raw)
            if m or zero:
                new = int(m[1]) if m else int(zero[1]) + 1
            elif raw.upper() in (
                b"; CHANGE_LAYER",
                b";LAYER_CHANGE",
                b"; LAYER_CHANGE",
            ):
                new = layer + 1
                explicit = None
            else:
                continue
            if new < layer or not 1 <= new <= 50000:
                raise ValueError("层号回退或超限，请按单盘逐层切片")
            while layer < new:
                if layer:
                    offsets.append(count)
                heights.append(None)
                layer += 1
            custom = False
            continue
        line = raw.split(b";", 1)[0].strip().upper()
        if not line.startswith((b"G", b"M8")):
            continue
        cmd = line.split(None, 1)[0]
        if cmd in (b"G90", b"G91"):
            relative = cmd == b"G91"
            continue
        if cmd in (b"M82", b"M83"):
            extruder = cmd == b"M83"
            continue
        if cmd not in (
            b"G0",
            b"G00",
            b"G1",
            b"G01",
            b"G2",
            b"G02",
            b"G3",
            b"G03",
            b"G92",
        ):
            continue
        args = {k: float(v) for k, v in FIELDS.findall(line)}
        if cmd == b"G92":
            x, y, z, e = (
                args.get(k, v) for k, v in zip((b"X", b"Y", b"Z", b"E"), (x, y, z, e))
            )
            continue
        nx = args.get(b"X", 0.0) + x if relative else args.get(b"X", x)
        ny = args.get(b"Y", 0.0) + y if relative else args.get(b"Y", y)
        z = args.get(b"Z", 0.0) + z if relative else args.get(b"Z", z)
        ne = args.get(b"E", 0.0) + e if extruder else args.get(b"E", e)
        de, e = ne - e, ne
        arc = cmd in (b"G2", b"G02", b"G3", b"G03")
        if de > 1e-7 and not custom and (arc or x != nx or y != ny):
            # On an unmarked file infer planar levels from positive-extrusion Z.
            if (
                (not layer or fallback_z is not None)
                and z > 0
                and (fallback_z is None or z > fallback_z + 0.001)
            ):
                if layer:
                    offsets.append(count)
                fallback_z = z
                heights.append(z)
                layer += 1
                if layer > 50000:
                    raise ValueError("层数超限")
            if layer:
                h = explicit if explicit is not None else z
                if heights[-1] is None:
                    heights[-1] = h
                if arc:
                    for tx, ty in _arc(x, y, nx, ny, args, cmd in (b"G2", b"G02")):
                        coords.extend((x, y, h, tx, ty, h))
                        count += 1
                        x, y = tx, ty
                else:
                    coords.extend((x, y, h, nx, ny, h))
                    count += 1
                if count > MAX_SEGMENTS:
                    raise ValueError("刀路超过 1200 万条线段，请拆分盘或简化")
                if len(coords) >= 196608:
                    coords.tofile(out)
                    coords = array("f")
        x, y = nx, ny
    coords.tofile(out)
    offsets.append(count)
    if not count:
        raise ValueError("没有可显示的挤出路径，请核对切片")
    return offsets, heights


@contextmanager
def code_stream(path, ref):
    if ref["kind"] == "3mf":
        with zipfile.ZipFile(path) as package:
            names = [
                f
                for f in package.infolist()
                if f.filename == f"Metadata/plate_{ref['plate']}.gcode"
            ]
            if len(names) != 1 or names[0].file_size > MAX_BYTES:
                raise ValueError("找不到唯一的切片盘或刀路超限")
            with package.open(names[0]) as stream:
                yield stream
    else:
        with path.open("rb") as stream:
            yield stream


def load(root, path, ref, stop=None, progress=None):
    path = Path(path)
    folder = Path(root) / "三维标注缓存"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(ref, sort_keys=True).encode()).hexdigest()
    cache = folder / ("v1_" + key + ".bin")
    meta = cache.with_suffix(".json")
    dims = 3 if ref["kind"] == "stl" else 2

    def mapped(info, cached):
        count = info["count"]
        if not 0 < count <= MAX_SEGMENTS or cache.stat().st_size != count * 12 * dims:
            raise ValueError("三维缓存长度异常")
        data = np.memmap(cache, mode="r", dtype="<f4", shape=(count, dims, 3))
        return Geometry(
            ref,
            data,
            info["offsets"],
            info["heights"],
            np.asarray(info["bounds"], dtype="f4"),
            cached,
        )

    if meta.is_file() and cache.is_file():
        try:
            return mapped(json.loads(meta.read_text(encoding="utf-8")), True)
        except (ValueError, OSError, KeyError, TypeError):
            pass
    with NamedTemporaryFile(dir=folder, delete=False) as out:
        tmp = Path(out.name)
    try:
        with tmp.open("wb") as out:
            if dims == 3:
                offsets, heights = _stl(path, out, stop)
            else:
                with code_stream(path, ref) as stream:
                    offsets, heights = _paths(stream, out, stop, progress)
        data = np.memmap(tmp, mode="r", dtype="<f4").reshape(-1, dims, 3)
        try:
            bounds = _bounds(data, stop)
            info = {
                "count": len(data),
                "bounds": bounds.tolist(),
                "offsets": offsets,
                "heights": heights,
            }
        finally:
            del data
        _check(stop)
        os.replace(tmp, cache)
        tmp.write_text(json.dumps(info, allow_nan=False), encoding="utf-8")
        os.replace(tmp, meta)
        return mapped(info, False)
    finally:
        tmp.unlink(missing_ok=True)


def plate_numbers(path):
    from .slices import PLATE

    with zipfile.ZipFile(path) as z:
        options = sorted(int(m[1]) for n in z.namelist() if (m := PLATE.fullmatch(n)))
    if not options:
        raise ValueError("需要含刀路的 .gcode.3mf，或选择 STL")
    return options


def resolve(root, row, total, stop, progress, manual=None):
    """Choose a saved reference, the bound plate, or one clearly labelled candidate."""
    from .annotations import validate_model
    from .dashboard import local_rows, public_row, rid
    from .store import open_store

    candidate, strokes = False, []
    with open_store(root) as store:
        if manual:
            path, plate = manual
            kind = path.suffix.lower()[1:]
            if kind not in ("stl", "3mf", "gcode") or path.stat().st_size > MAX_BYTES:
                raise ValueError("请选择不超过 1 GiB 的 STL、G-code 或已切片 3MF")
            with path.open("rb") as stream:
                key = store.put(stream, path.stat().st_size)
            ref = {"blob": key, "kind": kind, "plate": plate}
            title = "手动选择"
        else:
            record = next(
                (r for r in local_rows(store) if rid(r) == row.get("id")), None
            )
            if not record or public_row(record)["version"] != row["version"]:
                raise ValueError("记录已变更，请关闭后重新选择")
            if row.get("model_strokes"):
                saved = validate_model(json.loads(record["evidence"])["model_marks"])
                ref, strokes = saved["ref"], saved["strokes"]
                title = "已保存的标注模型"
            else:
                src = store.db.execute(
                    "SELECT a.package FROM runs r JOIN archives a USING(source,archive) "
                    "WHERE r.source=? AND r.run=?",
                    (record["source"], record["run"]),
                ).fetchone()
                if src and src[0] and record["plate"] and record["toolpath"]:
                    key, plate = src[0], record["plate"]
                    title = "本盘刀路"
                elif total and record["ended"]:
                    end = datetime.fromisoformat(record["ended"]).timestamp()
                    rows = store.db.execute(
                        "SELECT p.package,p.plate,p.toolpath FROM studio_packages s JOIN plates p "
                        "ON p.package=s.package WHERE json_extract(p.features,'$.layer_count')=? "
                        "AND s.captured BETWEEN ? AND ? ORDER BY s.captured DESC",
                        (total, end - 86400, end),
                    ).fetchall()
                    if not rows or len({r["toolpath"] for r in rows}) != 1:
                        return None
                    key, plate = rows[0]["package"], rows[0]["plate"]
                    candidate, title = True, "本机候选刀路 · 待核对"
                else:
                    return None
                kind = "3mf" if zipfile.is_zipfile(store.object_path(key)) else "gcode"
                ref = {"blob": key, "kind": kind, "plate": plate}
        validate_model({"ref": ref, "strokes": strokes})
        path = store.object_path(ref["blob"])
        if not path.is_file():
            raise ValueError("本地模型文件缺失，请重新选择")
    _check(stop)
    geo = load(root, path, ref, stop, progress)
    return geo, title, strokes, candidate
