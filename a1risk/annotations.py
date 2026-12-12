"""Structured visual evidence. A video position is never interpreted as a print layer."""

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
MAX_STROKES = 64
MAX_POINTS = 2048
SCALE = 10000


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
    require(layer is None or (type(layer) is int and 1 <= layer <= min(layers or 50000, 50000)))
    regions = value["regions"]
    require(isinstance(regions, list) and len(regions) <= MAX_STROKES)
    require(not regions or has_video)
    total = 0
    for stroke in regions:
        require(isinstance(stroke, dict))
        if "frame_index" in stroke:
            require(set(stroke) == {"frame_index", "width", "points"})
            require(type(stroke["frame_index"]) is int and 0 <= stroke["frame_index"] < frame_count)
        else:
            require(set(stroke) == {"frame_pct", "width", "points"})
            require(type(stroke["frame_pct"]) is int and stroke["frame_pct"] in FRAME_PCT)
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
