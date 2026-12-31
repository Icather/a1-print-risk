"""Explicit, per-batch GitHub backup. The public dataset and its receipts stay separate."""
import hashlib
import json
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import contributions as c
from .annotations import validate_model
from .dashboard import rid
from .originals_recipient import PUBLIC_DER

FORMAT = "a1-originals/1"
RECIPIENT = hashlib.sha256(PUBLIC_DER).hexdigest()
CHUNK = 8 * 1024**2
MAX_PARTS = 200
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
MEDIA = {".avi", ".mp4", ".mov", ".mkv", ".webm", ".wmv", ".mpg", ".mpeg", ".m4v",
         ".mjpg", ".mjpeg", ".h264", ".h265", ".ts", ".3gp", ".wav", ".mp3", ".aac", ".flac", ".ogg"}


@dataclass(frozen=True)
class Plan:
    summary: str
    batch: str
    index: bytes
    files: tuple


def _kind(path, hint):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = [n.lower() for n in z.namelist()]
            if any(Path(n).suffix in MEDIA for n in names):
                raise ValueError("工程内含音视频，请另行提供去除媒体后的切片")
            if any(n.endswith((".gcode", ".model")) for n in names):
                return "3mf"
    elif hint == "stl":
        with path.open("rb") as f:
            head = f.read(84)
        if head.lstrip().lower().startswith(b"solid") or (
            len(head) == 84 and 84 + 50 * int.from_bytes(head[80:], "little") == path.stat().st_size
        ):
            return "stl"
    else:
        with path.open("rb") as f:
            head = f.read(4096)
        if b"\x00" not in head and head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(
            (b";", b"G", b"M", b"T", b"N", b"(", b"%")
        ):
            return "gcode"
    raise ValueError("无法确认原件为 3MF、G-code 或 STL，未上传")


def preview(store, selected=None):
    records, files, lines = [], {}, []
    signer = c.key(store)
    # Never enumerate objects or the profile folder. Resolve only these explicit references.
    video_ids = {r[0] for r in store.db.execute("SELECT video FROM runs WHERE video IS NOT NULL")}

    def attachment(digest, hint=None):
        if not digest:
            return None
        if not c.HEX.fullmatch(digest) or digest in video_ids:
            raise ValueError("附件引用无效或指向录像，未上传")
        if digest not in files:
            path = store.object_path(digest)
            if not path.is_file():
                raise ValueError(f"已关联原件 {digest[:12]} 缺失，请恢复附件或单独选择其他盘")
            kind = _kind(path, hint)
            files[digest] = (digest, kind, path.stat().st_size)
        return files[digest]

    for row in c.local_rows(store):
        if row["state"] not in c.FINISHED or row["excluded"] or (
            selected is not None and rid(row) != selected
        ):
            continue
        ident = row["source"], row["run"]
        package = store.db.execute(
            "SELECT a.package FROM runs r JOIN archives a USING(source,archive) "
            "WHERE r.source=? AND r.run=?", ident
        ).fetchone()
        sliced = attachment(package[0]) if package else None
        events = [dict(event) for event in store.db.execute(
            "SELECT received_ms,layer,state,speed_pct,speed_level,nozzle_c,nozzle_target_c,"
            "bed_c,bed_target_c,progress_pct,remaining_min FROM layer_events "
            "WHERE source=? AND run=? ORDER BY id", ident
        )]
        evidence = {}
        if row["origin"] == "human":
            raw = json.loads(row["evidence"] or "null") or {}
            if isinstance(raw, dict):
                evidence = {k: raw[k] for k in (
                    "reason", "annotation", "custom_issue", "onset_frame", "onset_basis",
                    "model_marks", "confirmed_without_video"
                ) if k in raw}
        model = None
        if evidence.get("model_marks"):
            ref = validate_model(evidence["model_marks"])["ref"]
            model = attachment(ref["blob"], ref["kind"])
        timeline = store.db.execute(
            "SELECT frames FROM camera_timelines WHERE source=? AND run=? AND video=?",
            (*ident, row["video"])
        ).fetchone()
        timing = [{k: f[k] for k in ("layer", "total", "time", "speed_pct", "gap") if k in f}
                  for f in json.loads(timeline[0])] if timeline else []
        item = {k: row[k] for k in ("started", "ended", "state", "plate", "toolpath", "origin", "label")}
        item.update(id=rid(row),
                    training_eligible=c.review_group(row, c.candidate(row)[0]) == "ready",
                    package=sliced and sliced[0], model=model and model[0],
                    features=json.loads(row["features"] or "null"), layer_events=events,
                    frame_timing=timing, evidence=evidence,
                    review_current=not row["reviewed_video"] or row["reviewed_video"] == row["video"])
        records.append(item)
        names = [f"{d[:12]}.{ext} ({size:,} B)" for d, ext, size in dict.fromkeys(
            f for f in (sliced, model) if f)]
        lines.append(f"{row['ended'] or row['started'] or '时间未知'} · 盘 {row['plate'] or '?'}"
                     f" · {row['label'] or '未标注'} · 逐层 {len(events)} 条 · 帧时间 {len(timing)} 条\n"
                     + ("、".join(names) or "无关联文件") + (" · 缺切片" if not sliced else "")
                     + (" · 含手填原文" if evidence.get("custom_issue") else "")
                     + (" · 含三维标注" if model else ""))
    if not records:
        raise ValueError("范围内没有已结束且未排除的打印记录")
    index = json.dumps({"format": FORMAT, "author": c.author(store), "records": records,
                        "files": list(files.values())}, sort_keys=True, ensure_ascii=False,
                       separators=(",", ":"), allow_nan=False).encode()
    if len(index) > 256 * 1024**2:
        raise ValueError("记录索引超过 256 MiB，请按单盘上传")
    size = len(index) + sum(f[2] for f in files.values())
    if size + (len(files)+1)*512 + 128 > CHUNK * MAX_PARTS:
        raise ValueError("单批原件超过 1600 MiB，请按单盘上传")
    batch = hashlib.sha256(signer.sign(b"a1-originals/1:" + PUBLIC_DER + hashlib.sha256(index).digest())).hexdigest()
    summary = (f"仅本设备 · {len(records)} 盘 · {len(files)} 个去重原件及记录共 {size:,} 字节\n"
               f"接收公钥 SHA-256  {RECIPIENT}\n批次  {batch}\n"
               "含打印时间、参数、结果、手填问题原文、标注笔迹和已有层及帧时间数据。"
               "3MF 整包可能含其他盘、模型、缩略图、路径和个人信息。"
               "不收集录像、相机画面、账号配置、数据库或密钥。\n\n" + "\n\n".join(lines))
    return Plan(summary, batch, index, tuple(files.values()))


TRAINING = "a1-training/1"

def aad(batch, number, kind=FORMAT):
    return c.canonical([kind, RECIPIENT, batch, number])


class _Sink:
    """Write a non-seekable ZIP directly into authenticated chunks, never a plaintext temp file."""
    def __init__(self, dest, batch, secret, kind=FORMAT):
        self.kind = kind
        self.dest, self.batch, self.cipher = dest, batch, AESGCM(secret)
        self.buf, self.parts = bytearray(), []

    def write(self, data):
        self.buf.extend(data)
        while len(self.buf) >= CHUNK:
            self.emit()
        return len(data)

    def emit(self):
        number = len(self.parts) + 1
        if number > MAX_PARTS:
            raise ValueError("超过分块上限，请按单盘上传")
        name = f"{number:06}.bin"
        data = self.cipher.encrypt(number.to_bytes(12, "big"), bytes(self.buf[:CHUNK]),
                                   aad(self.batch, number, self.kind))
        del self.buf[:CHUNK]
        (self.dest / name).write_bytes(data)
        self.parts.append({"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})

    def flush(self):
        pass


def _seal(store, plan, dest, *, kind=FORMAT):
    if kind not in (FORMAT, TRAINING) or (kind == TRAINING and plan.files):
        raise ValueError("训练包禁止携带原件")
    secret = AESGCM.generate_key(bit_length=256)
    wrapped = serialization.load_der_public_key(PUBLIC_DER).encrypt(secret, OAEP)
    sink = _Sink(dest, plan.batch, secret, kind)
    with zipfile.ZipFile(sink, "w") as archive:
        archive.writestr("训练表.json" if kind == TRAINING else "打印记录.json", plan.index)
        for digest, ext, size in plan.files:
            checked = hashlib.sha256()
            with store.object_path(digest).open("rb") as src, archive.open(f"{digest}.{ext}", "w") as out:
                while data := src.read(1024**2):
                    checked.update(data)
                    out.write(data)
                if checked.hexdigest() != digest or src.tell() != size:
                    raise ValueError("原件内容已变更或损坏，请重新核对")
    if sink.buf:
        sink.emit()
    manifest = dict(format=kind, recipient=RECIPIENT, author=c.author(store), batch=plan.batch,
                    wrapped=wrapped.hex(), parts=sink.parts)
    manifest["signature"] = c.key(store).sign(c.canonical(manifest)).hex()
    (dest / "manifest.json").write_bytes(c.canonical(manifest))


def verify_manifest(raw, *, kind=FORMAT):
    if len(raw) > 128 * 1024:
        raise ValueError("清单过大")
    try:
        m = json.loads(raw)
        if (set(m) != {"format", "recipient", "author", "batch", "wrapped", "parts", "signature"}
                or m["format"] != kind or kind not in (FORMAT, TRAINING) or m["recipient"] != RECIPIENT or not c.HEX.fullmatch(m["batch"])
                or not c.HEX.fullmatch(m["author"]) or len(bytes.fromhex(m["wrapped"])) != 384
                or not isinstance(m["parts"], list) or not 0 < len(m["parts"]) <= MAX_PARTS):
            raise ValueError("清单格式或接收公钥错误")
        for n, p in enumerate(m["parts"], 1):
            if (set(p) != {"name", "size", "sha256"} or p["name"] != f"{n:06}.bin"
                    or type(p["size"]) is not int or not 16 < p["size"] <= CHUNK + 16
                    or not c.HEX.fullmatch(p["sha256"])):
                raise ValueError("分块格式无效")
        signature = bytes.fromhex(m["signature"])
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(m["author"])).verify(
            signature, c.canonical({k: v for k, v in m.items() if k != "signature"}))
        return m
    except (InvalidSignature, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("原件清单或签名无效") from exc


def publish(store, selected, plan, identity, *, consent=False, progress=None):
    from . import originals_github
    if consent is not True or not identity or not isinstance(plan, Plan):
        raise ValueError("请先核对账号和原件并单独授权")
    if preview(store, selected) != plan:
        raise ValueError("待上传原件已变化，请重新预览并授权")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        _seal(store, plan, dest)
        if preview(store, selected) != plan:
            raise ValueError("打包期间记录已变化，请重新确认")
        link = originals_github.submit(dest, plan.batch, identity, progress=progress)
        records = [item["id"] for item in json.loads(plan.index)["records"]]
        c.save_receipts(store, records, "originals", plan.batch, link)
        return link
