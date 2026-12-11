"""Read plate-specific slicer inputs without executing printer instructions."""
import hashlib
import json
import re
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

PLATE = re.compile(r"Metadata/plate_([1-9]\d*)\.gcode")
SETTINGS = (
    "printer_model", "printer_settings_id", "nozzle_diameter", "filament_type",
    "nozzle_temperature", "nozzle_temperature_initial_layer", "curr_bed_type",
    "layer_height", "initial_layer_print_height", "sparse_infill_density",
    "wall_loops", "enable_support", "support_type", "brim_type", "brim_width",
    "initial_layer_speed", "outer_wall_speed", "travel_speed",
)
FEATURE_VERSION = 1


def metadata(archive, name, limit=16 * 1024 * 1024):
    try:
        entry = archive.getinfo(name)
    except KeyError:
        return None
    if entry.file_size > limit:
        raise ValueError(f"元数据过大 {name}")
    return archive.read(entry)


def plate_info(archive):
    raw = metadata(archive, "Metadata/slice_info.config")
    if raw is None:
        return {}
    result = {}
    for plate in ElementTree.fromstring(raw).iter("plate"):
        values = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
        if values.get("index"):
            result[int(values["index"])] = {
                "estimated_seconds": int(float(values["prediction"])) if values.get("prediction") else None,
                "estimated_grams": float(values["weight"]) if values.get("weight") else None,
                "support_used": values.get("support_used"),
                "plate_filaments": [f.get("type") for f in plate.findall("filament")],
            }
    return result


def inspect_plate(archive, name, settings, info):
    checksum = hashlib.md5(usedforsecurity=False)
    digest = hashlib.sha256()
    header = bytearray()
    with archive.open(name) as stream:
        while block := stream.read(1024 * 1024):
            checksum.update(block)
            digest.update(block)
            if len(header) < 65536:
                header.extend(block[:65536 - len(header)])
    if not header:
        raise ValueError(f"空 G-code {name}")
    expected = metadata(archive, name + ".md5", limit=256)
    if expected is not None and expected.strip().lower() != checksum.hexdigest().encode():
        raise ValueError(f"盘内 G-code 校验失败 {name}")
    layers = re.search(rb"(?m)^;\s*total layer number:\s*(\d+)", header)
    height = re.search(rb"(?m)^;\s*max_z_height:\s*(\d+(?:\.\d+)?)", header)
    return {
        "gcode_sha256": digest.hexdigest(),
        "features": {
            "feature_version": FEATURE_VERSION,
            **{key: settings.get(key) for key in SETTINGS},
            "estimated_seconds": None, "estimated_grams": None,
            "support_used": None, "plate_filaments": None, **info,
            "layer_count": int(layers[1]) if layers else None,
            "max_z_mm": float(height[1]) if height else None,
        },
    }


def inspect_slice(path: Path):
    try:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError("切片包包含同名条目")
            settings = json.loads(metadata(archive, "Metadata/project_settings.config") or "{}")
            if not isinstance(settings, dict):
                raise ValueError("切片设置格式有误")
            info = plate_info(archive)
            plates = {
                int(match[1]): inspect_plate(archive, name, settings, info.get(int(match[1]), {}))
                for name in names if (match := PLATE.fullmatch(name))
            }
            if not plates:
                raise ValueError("包内没有已切片的 Metadata/plate_N.gcode")
            return plates
    except (BadZipFile, ElementTree.ParseError, UnicodeError, RuntimeError) as error:
        raise ValueError(f"切片包无法读取 {error}") from error
