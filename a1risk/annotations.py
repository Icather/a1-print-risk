"""Local 3D evidence and backwards-compatible video annotation validation."""

import math
import re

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
