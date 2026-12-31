"""Local 3D evidence and backwards-compatible video annotation validation."""

import math
import re
from collections import Counter

ISSUES = {
    "spaghetti": "炒面",
    "nozzle_blob": "裹头",
    "detached": "脱板",
    "warp": "翘边",
    "support": "支撑倒塌",
    "overhang": "悬空底面质量差",
    "bridge": "桥接下垂",
    "first_layer": "首层异常",
    "shift": "错层",
    "delamination": "层间开裂",
    "stringing": "拉丝",
    "extrusion": "挤出异常",
    "underextrusion": "欠挤出",
    "clog": "堵头",
    "surface": "表面粗糙",
    "other": "其他或不确定",
}
FRAME_PCT = (12, 35, 60, 82, 95)
CUSTOM_ISSUE_LIMIT = 80
MAX_ENTRIES = 128
MAX_STROKES = 64
MAX_POINTS = 2048
MAX_MARKS = 128
MAX_DABS = 8192
SCALE = 10000


def custom_issue(value):
    """Free text belongs to local evidence, never to the public issue vocabulary."""
    if not isinstance(value, str):
        raise ValueError("请填写问题类型")
    text = value.strip()
    if not text or len(text) > CUSTOM_ISSUE_LIMIT or not text.isprintable():
        raise ValueError(f"手动输入的问题类型限 1 至 {CUSTOM_ISSUE_LIMIT} 个可显示字符")
    return text


def validate_model(value):
    def require(condition):
        if not condition:
            raise ValueError("三维标注无效，请检查模型、层号和笔迹")

    require(isinstance(value, dict) and set(value) == {"ref", "strokes"})
    ref = value["ref"]
    require(isinstance(ref, dict) and set(ref) == {"blob", "plate", "kind"})
    require(isinstance(ref["blob"], str) and re.fullmatch(r"[a-f0-9]{64}", ref["blob"]))
    require(ref["kind"] in ("stl", "3mf", "gcode"))
    require(type(ref["plate"]) is int and 1 <= ref["plate"] <= 50000)
    marks = value["strokes"]
    require(isinstance(marks, list) and len(marks) <= MAX_MARKS)
    count = 0
    for s in marks:
        require(isinstance(s, dict) and set(s) == {"layer", "diameter", "points"})
        layer = s["layer"]
        require(
            layer is None
            if ref["kind"] == "stl"
            else type(layer) is int and 1 <= layer <= 50000
        )
        require(type(s["diameter"]) in (float, int) and 0.1 <= s["diameter"] <= 20)
        require(isinstance(s["points"], list) and len(s["points"]) > 0)
        count += len(s["points"])
        require(count <= MAX_DABS)
        for p in s["points"]:
            require(
                isinstance(p, list)
                and len(p) == 3
                and all(
                    type(v) in (int, float) and abs(v) <= 1e5 and math.isfinite(v)
                    for v in p
                )
            )
    return value


def stroke_key(stroke):
    if "frame_index" in stroke:
        return ("frame", stroke["frame_index"])
    return stroke["frame_pct"]


def validate_annotation(value, layers, has_video, *, frame_count=0):
    def require(ok):
        if not ok:
            raise ValueError("请检查问题类型、发生层数或画面涂绘范围")

    require(isinstance(value, dict) and set(value) == {"issues", "layer", "regions"})
    issues = value["issues"]
    require(isinstance(issues, list) and len(issues) <= len(ISSUES))
    require(all(isinstance(k, str) and k in ISSUES for k in issues))
    require(len(set(issues)) == len(issues))
    layer = value["layer"]
    require(
        layer is None
        or (type(layer) is int and 1 <= layer <= min(layers or 50000, 50000))
    )
    regions = value["regions"]
    require(isinstance(regions, list) and len(regions) <= MAX_STROKES)
    require(not regions or has_video)
    total = 0
    for stroke in regions:
        require(isinstance(stroke, dict))
        if "frame_index" in stroke:
            require(set(stroke) == {"frame_index", "width", "points"})
            require(
                type(stroke["frame_index"]) is int
                and 0 <= stroke["frame_index"] < frame_count
            )
        else:
            require(set(stroke) == {"frame_pct", "width", "points"})
            require(
                type(stroke["frame_pct"]) is int and stroke["frame_pct"] in FRAME_PCT
            )
        require(type(stroke["width"]) is int and 10 <= stroke["width"] <= 1500)
        points = stroke["points"]
        require(isinstance(points, list) and 0 < len(points) <= MAX_POINTS)
        total += len(points)
        require(total <= MAX_POINTS)
        for point in points:
            require(isinstance(point, list) and len(point) == 2)
            require(all(type(v) is int and 0 <= v <= SCALE for v in point))
    require(issues or layer or regions)
    return value


def annotation_entries(row):
    """Read old single-layer reviews as one entry, without inventing stroke owners."""
    note = row.get("annotation") or {}
    if note.get("entries"):
        return note["entries"]
    reason = row.get("reason")
    return [{
        "issues": note.get("issues", [reason] if reason else []),
        "layer": note.get("layer"),
        "regions": note.get("regions", []),
        "custom_issue": row.get("custom_issue"),
        "onset_frame": row.get("onset_frame"),
        "model_strokes": row.get("model_strokes", 0),
        **({"onset_basis": row["onset_basis"]} if row.get("onset_basis") else {}),
    }]


def issue_entries(evidence, failed):
    """Keep all human labels, including completed prints. Never copy text, frames or ink."""
    if not isinstance(evidence, dict):
        return []
    if not evidence.get("annotation"):
        reason = evidence.get("reason")
        if failed and isinstance(reason, str) and reason in ISSUES:
            return [{"issues": [reason], "layer": None}]
        return []
    entries = []
    for item in annotation_entries(evidence):
        if item["issues"] or item["layer"] is not None:
            # Never forward arbitrary text or metadata from an imported evidence object.
            label = {"issues": item["issues"], "layer": item["layer"]}
            validate_annotation({**label, "regions": []}, None, False)
            entries.append(label)
    return entries


def issue_counts(entries):
    """Each selected type counts once per annotation, even when layers coincide."""
    return Counter(key for entry in entries for key in entry["issues"])


def single_reason(entries):
    keys = issue_counts(entries)
    return next(iter(keys)) if len(keys) == 1 else None


def common_layer(entries):
    layers = {entry["layer"] for entry in entries}
    return next(iter(layers)) if len(layers) == 1 else None


def validate_issue_labels(row, layers):
    """Check the label-only representation shared by training and statistics."""
    entries = row["issue_entries"]
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError("问题明细条数无效")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"issues", "layer"}:
            raise ValueError("问题明细只能包含类型和层号")
        validate_annotation({**entry, "regions": []}, layers, False)
    failed = row["target"]
    if (row["reason"] != (single_reason(entries) if failed else None)
            or row.get("failure_layer") != (common_layer(entries) if failed else None)):
        raise ValueError("问题明细与结果字段不一致")


def annotation_summary(entries):
    """The summary has no preferred entry. Keep every layer association in entries."""
    keys = issue_counts(entries)
    return {
        "issues": list(keys) if len(entries) == 1 else [key for key in ISSUES if key in keys],
        "layer": common_layer(entries),
        "regions": [stroke for entry in entries for stroke in entry["regions"]],
    }


def _validated_entry(entry, layers, has_video, frames, frame_count, released_entry):
    fields = {"issues", "layer", "regions", "custom_issue", "onset_frame",
              "onset_basis", "model_strokes", "source_index"}
    if not isinstance(entry, dict) or not {"issues", "layer"} <= entry.keys() <= fields:
        raise ValueError("请检查分层标注的字段")
    part = validate_annotation(
        {"issues": entry["issues"], "layer": entry["layer"], "regions": entry.get("regions", [])},
        layers, has_video, frame_count=frame_count,
    )
    count = entry.get("model_strokes", 0)
    if type(count) is not int or not 0 <= count <= MAX_MARKS:
        raise ValueError("三维笔迹数量无效")
    text = entry.get("custom_issue")
    if text is not None:
        text = custom_issue(text)
        if "other" not in part["issues"]:
            raise ValueError("手动输入的问题类型应归入其他")
    frame = entry.get("onset_frame")
    if frame is not None:
        layer = part["layer"]
        if type(frame) is not int or frame < 0 or not layer:
            raise ValueError("首次出现画面与层号不一致，请重新定位。")
        if released_entry is not None:
            if (layer, frame) != (released_entry.get("layer"), released_entry.get("onset_frame")):
                raise ValueError("录像已清理，不能新增或更改原画面关联")
            basis = released_entry.get("onset_basis")
        elif frame < len(frames) and frames[frame]["layer"] == layer:
            basis = frames[frame].get("basis")
        else:
            raise ValueError("首次出现画面与层号不一致，请重新定位。")
        if basis in ("ipcam", "gcode"):
            part["onset_basis"] = basis
    return dict(part, custom_issue=text, onset_frame=frame, model_strokes=count)


def review_annotation(data, layers, has_video, frames, prior, stroke_count, released=False):
    """Validate a whole edit before writing a single observation, including old clients."""
    value = data["annotation"]
    if not isinstance(value, dict):
        raise ValueError("请检查标注内容")
    previous = annotation_entries(prior)
    grouped = "entries" in value
    if grouped:
        raw = value["entries"]
        if set(value) not in ({"entries"}, {"entries", "issues", "layer", "regions"}):
            raise ValueError("请检查分层标注的字段")
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRIES:
            raise ValueError(f"每盘可保存 1 至 {MAX_ENTRIES} 条标注")
    else:
        if len(previous) > 1:
            raise ValueError("本盘有多条标注，请使用分层标注编辑，避免覆盖其他层")
        if set(value) != {"issues", "layer", "regions"}:
            raise ValueError("请检查问题类型、发生层数或画面涂绘范围")
        raw = [dict(value, custom_issue=data.get("custom_issue"),
                    onset_frame=data.get("onset_frame"), model_strokes=stroke_count)]
    frame_count = len(frames)
    if released:
        # An inferred frame map may no longer exist. Only identical old ink and
        # the exact old frame on the same entry can survive a released video.
        frame_count = 1 + max((s.get("frame_index", -1) for e in previous for s in e["regions"]), default=-1)
    entries = []
    sources = []
    for index, item in enumerate(raw):
        try:
            if not isinstance(item, dict):
                raise ValueError("请检查分层标注的字段")
            # source_index refers to the version-checked observation only. Never
            # persist it. Plain edits default to the same slot, new rows to null.
            source = item.get("source_index", index if index < len(previous) else None)
            if source is not None and (
                type(source) is not int or not 0 <= source < len(previous) or source in sources
            ):
                raise ValueError("原标注序号无效或重复，请刷新后重试")
            sources.append(source)
            old = previous[source] if source is not None else {}
            entries.append(_validated_entry(item, layers, has_video, frames, frame_count,
                                            old if released else None))
        except ValueError as exc:
            if not grouped:
                raise
            raise ValueError(f"第 {index + 1} 条标注 · {exc}") from exc
    if sum(e["model_strokes"] for e in entries) != stroke_count:
        raise ValueError("各条标注的笔数与三维笔迹总数不符")
    if "model_marks" not in data and stroke_count:
        # The web editor can insert text-only entries, but cannot reassign 3D ink.
        def owners(indices, items):
            return [(i, e["model_strokes"]) for i, e in zip(indices, items) if e["model_strokes"]]
        if owners(sources, entries) != owners(range(len(previous)), previous):
            raise ValueError("请在桌面版修改三维笔迹的归属")
    if released and ({i: e["regions"] for i, e in zip(sources, entries) if e["regions"]}
                     != {i: e["regions"] for i, e in enumerate(previous) if e["regions"]}):
        raise ValueError("录像已清理，不能修改原画面笔迹")
    note = annotation_summary(entries)
    if len(entries) > 1 and note["regions"]:
        # Different layer-only entries can have an empty flat summary. Validate
        # the total ink budget only when there is actually video ink to check.
        validate_annotation(note, layers, has_video, frame_count=frame_count)
    if grouped:
        # v0.17.0 clients may echo a flat copy of the first entry. Accept an
        # exact mirror for compatibility, never use it to pick a label or layer.
        legacy = {**note, "issues": entries[0]["issues"], "layer": entries[0]["layer"]}
        if (not any(all(value[k] == expected[k] for k in value if k != "entries")
                    for expected in (note, legacy))
                or any(data.get(k) is not None and data[k] != entries[0][k]
                       for k in ("custom_issue", "onset_frame"))):
            raise ValueError("标注摘要与分层明细不一致，请刷新后重试")
    if len(entries) > 1:
        note["entries"] = entries
        return {"annotation": note}
    (entry,) = entries
    return {"annotation": note, **{k: entry[k] for k in ("custom_issue", "onset_frame", "onset_basis")
                                  if entry.get(k) is not None}}
