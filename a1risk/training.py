"""Consent-bound, encrypted, pre-print features only. Never bind a model to outcome evidence."""
import hashlib
import json
import math
import re
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from collections import OrderedDict
from threading import Lock

from . import contributions as c, originals as o, toolpath_stats as stats
from .annotations import common_layer, issue_entries, single_reason, validate_issue_labels
from .dashboard import rid

ID = re.compile("[0-9a-f]{32}")
MAX_TABLE = 16 * 1024**2
MAX_CODE = 1024**3


def token(*items):
    return hashlib.sha256(c.canonical(["a1-training/1", *items])).hexdigest()[:32]


def validate_row(row):
    """One strict schema at both the contributor and the receiving boundary."""
    c.check(isinstance(row, dict) and set(row) - {"issue_entries"} == {
        "sample", "group", "features", "target", "reason", "failure_layer"
    })
    for field in ("sample", "group"):
        c.check(isinstance(row[field], str) and ID.fullmatch(row[field]))
    features = row["features"]
    c.check(isinstance(features, dict))
    safe = {k: v for k, v in features.items() if k not in stats.KEYS}
    c.validate_features(safe)
    c.check("materials" in safe)
    c.check(type(row["target"]) is int and row["target"] in (0, 1))
    c.check(row["reason"] is None or (row["target"] and row["reason"] in c.REASONS))
    c.check({"toolpath_layer_count", "model_extrusion_length_mm"} <= features.keys())
    for k in stats.KEYS & features.keys():
        v = features[k]
        minimum = -1e6 if k == "min_object_centroid_support_margin" else 0
        maximum = 1 if "_fraction" in k else 1e12
        c.check(type(v) in (int, float) and minimum <= v <= maximum and math.isfinite(v))
    c.check(type(features["toolpath_layer_count"]) is int and 1 <= features["toolpath_layer_count"] <= 50000)
    c.check(features["model_extrusion_length_mm"] > 0)
    layer = row["failure_layer"]
    c.check(layer is None or (row["target"] and type(layer) is int and 1 <= layer <= safe["layer_count"]))
    if "issue_entries" in row:
        validate_issue_labels(row, safe["layer_count"])


def normalized_row(row):
    """Read old six-field rows and ignore presentation order when comparing labels."""
    validate_row(row)
    if "issue_entries" in row:
        entries = [{"issues": sorted(e["issues"]), "layer": e["layer"]} for e in row["issue_entries"]]
        entries.sort(key=lambda e: (e["layer"] or 0, e["issues"]))
    else:
        reason, layer = row["reason"], row["failure_layer"]
        entries = [{"issues": [reason] if reason else [], "layer": layer}] if reason or layer else []
    return {**row, "issue_entries": entries}


def decode(index, author):
    c.check(len(index) <= MAX_TABLE)
    data = json.loads(index)
    c.check(isinstance(data, dict) and set(data) == {"format", "author", "records"}
            and data["author"] == author and data["format"] == o.TRAINING)
    rows = data["records"]
    c.check(isinstance(rows, list) and 0 < len(rows) <= 10000)
    for row in rows:
        validate_row(row)
    c.check(len({r["sample"] for r in rows}) == len(rows))
    c.check(index == c.canonical(data))
    return rows


def _code(stream, expected, cancelled):
    # The digest covers the exact bytes passed to the extractor, including the footer.
    digest = hashlib.sha256()
    def lines():
        size = 0
        n = 0
        while line := stream.readline(1024**2 + 1):
            n += 1
            if cancelled and n % 1024 == 1 and cancelled():
                raise ValueError("已取消训练表预览")
            size += len(line)
            if size > MAX_CODE or len(line) > 1024**2:
                raise ValueError("单盘刀路或行长超限")
            digest.update(line)
            yield line
    source = lines()
    result = stats.extract(source)
    for _ in source:
        pass
    if digest.hexdigest() != expected or not result or not result.keys() <= stats.KEYS:
        raise ValueError("刀路摘要不匹配或未识别到可用挤出路径")
    return result


_cache = OrderedDict()
_cache_lock = Lock()


def metrics(path, plate, expected, cancelled=None, *, reuse=False):
    # Verify the toolpath on extraction and the package on upload. Memory cache only.
    if not reuse:
        return _metrics(path, plate, expected, cancelled)
    cache_key = (path, plate, expected, path.stat().st_mtime_ns, path.stat().st_size)
    with _cache_lock:
        if cache_key in _cache:
            _cache.move_to_end(cache_key)
            return _cache[cache_key].copy()
    result = _metrics(path, plate, expected, cancelled)
    with _cache_lock:
        _cache[cache_key] = result.copy()
        if len(_cache) > 256:
            _cache.popitem(last=False)
    return result


def _metrics(path, plate, expected, cancelled):
    if type(plate) is not int or plate < 1 or not c.HEX.fullmatch(expected):
        raise ValueError("盘号或刀路摘要异常")
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            name = f"Metadata/plate_{plate}.gcode"
            if z.namelist().count(name) != 1 or z.getinfo(name).file_size > MAX_CODE:
                raise ValueError("找不到唯一且大小合适的盘内刀路")
            with z.open(name) as stream:
                return _code(stream, expected, cancelled)
    if plate != 1:
        raise ValueError("文本刀路仅允许单盘")
    with path.open("rb") as stream:
        return _code(stream, expected, cancelled)


def make_row(author, record, toolpath, features, target, reason, evidence, derived):
    entries = issue_entries({**evidence, "reason": reason}, target)
    features = {"materials": [], **features}
    row = dict(sample=token("run", author, record), group=token("path", toolpath),
               features={**features, **derived}, target=target, issue_entries=entries,
               reason=single_reason(entries) if target else None,
               failure_layer=common_layer(entries) if target else None)
    return normalized_row(row)


def _sources(store, selected, check=False):
    entries = []
    for row in c.local_rows(store):
        if selected is not None and rid(row) != selected:
            continue
        if row["excluded"] or row["origin"] != "human" or row["state"] not in c.FINISHED:
            continue
        payload, _ = c.candidate(row)
        if not payload:
            continue
        digest = store.db.execute(
            "SELECT a.package FROM runs r JOIN archives a USING(source,archive) "
            "WHERE r.source=? AND r.run=?", (row["source"], row["run"])).fetchone()[0]
        if not c.HEX.fullmatch(digest):
            raise ValueError("无效的切片引用")
        path = store.object_path(digest)
        if not path.is_file():
            raise ValueError("关联切片文件缺失，请重新关联或改为单盘")
        if check:
            with path.open("rb") as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                    raise ValueError("本地切片已变更，请重新关联")
        entries.append((row, payload, digest, path))
    if not entries:
        raise ValueError("没有可用的已复核记录，请核对结果、切片与盘号")
    snapshot = [[rid(r), r["observation"], r["plate"], r["ended"], x, digest]
                for r, x, digest, _ in entries]
    return entries, hashlib.sha256(c.canonical(snapshot)).digest()


@dataclass(frozen=True)
class Plan(o.Plan):
    snapshot: bytes


def _batch(store, snapshot, index):
    return hashlib.sha256(c.key(store).sign(
        b"training-v1:" + o.PUBLIC_DER + snapshot + hashlib.sha256(index).digest())).hexdigest()


def preview(store, selected=None, *, progress=None, cancelled=None):
    author = c.author(store)
    entries, snapshot = _sources(store, selected)
    rows, cache = [], {}
    for n, (row, payload, digest, path) in enumerate(entries, 1):
        if cancelled and cancelled():
            raise ValueError("已取消训练表预览")
        if progress:
            progress(n, len(entries))
        group = row["toolpath"]
        if group not in cache:
            cache[group] = metrics(path, row["plate"], group, cancelled, reuse=True)
        rows.append(make_row(author, rid(row), group, payload["features"], payload["target"],
                             payload["reason"], json.loads(row["evidence"] or "null") or {}, cache[group]))
    if cancelled and cancelled():
        raise ValueError("已取消训练表预览")
    index = c.canonical(dict(format=o.TRAINING, author=author, records=rows))
    decode(index, author)
    batch = _batch(store, snapshot, index)
    info = (f"本设备 · {len(rows)} 盘人工复核 · 失败 {sum(r['target'] for r in rows)} 盘"
            f" · 明文 {len(index):,} 字节\n批次 {batch}\n接收公钥 SHA-256 {o.RECIPIENT}\n"
            "以下为加密前完整数据。sample 用于去重，group 用于隔离相同刀路。"
            "同类记录可关联，详细参数可能使任务可辨认。只含打印前特征及单列的结果标签。\n")
    return Plan(info + json.dumps(json.loads(index), indent=2, ensure_ascii=False), batch, index, (), snapshot)


def publish(store, selected, plan, identity, *, consent=False, progress=None):
    from . import originals_github
    if consent is not True or not identity or type(plan) is not Plan or plan.files:
        raise ValueError("训练表需单独核对账号、预览并授权")
    decode(plan.index, c.author(store))
    entries, current = _sources(store, selected, check=True)
    if current != plan.snapshot or plan.batch != _batch(store, current, plan.index):
        raise ValueError("记录或预览已变更，请刷新后重新授权")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        o._seal(store, plan, dest, kind=o.TRAINING)
        link = originals_github.submit(dest, plan.batch, identity, training=True, progress=progress)
        c.save_receipts(store, [rid(row) for row, *_ in entries], "training", plan.batch, link)
        return link
