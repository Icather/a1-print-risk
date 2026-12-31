"""Local print review, normalized features and signing identity for encrypted contributions."""

import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import calibration, github
from .annotations import ISSUES, issue_entries, single_reason

HEX = re.compile("[0-9a-f]{64}")
FINISHED = ("completed", "failed", "aborted", "cancelled")
REASONS = tuple(ISSUES)
NUMBERS = {
    "layer_count": (1, 50000),
    "layer_height": (0.01, 2),
    "initial_layer_print_height": (0.01, 2),
    "max_z_mm": (0.01, 300),
    "estimated_grams": (0.001, 50000),
    "estimated_seconds": (1, 5000000),
    "wall_loops": (0, 500),
    "sparse_infill_density": (0, 100),
    "nozzle_diameter": (0.1, 2),
    "nozzle_temperature": (0, 350),
    "nozzle_temperature_initial_layer": (0, 350),
    "initial_layer_speed": (0, 1500),
    "outer_wall_speed": (0, 1500),
    "travel_speed": (0, 2000),
    "brim_width": (0, 256),
}
MATERIALS = {"ABS", "ASA", "PETG", "PETG-CF", "PLA", "PLA-CF", "TPU", "PVA", "PA", "PC", "OTHER"}
RECEIPTS = """
CREATE TABLE IF NOT EXISTS contribution_receipts (
    record TEXT NOT NULL, channel TEXT NOT NULL, batch TEXT NOT NULL, pr INTEGER NOT NULL,
    PRIMARY KEY (record,channel,batch)
);
"""
SCHEMA = RECEIPTS + """
CREATE TABLE IF NOT EXISTS identity_key (id INTEGER PRIMARY KEY CHECK(id=1), seed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def init(store):
    store.db.executescript(SCHEMA)
    with store.db:
        store.db.execute("INSERT OR IGNORE INTO identity_key VALUES(1,?)", (secrets.token_bytes(32),))


def key(store):
    return Ed25519PrivateKey.from_private_bytes(
        store.db.execute("SELECT seed FROM identity_key").fetchone()[0]
    )


def author(store):
    return key(store).public_key().public_bytes_raw().hex()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def features(raw):
    """Free text, custom preset names and arbitrary fields never leave the machine."""
    result = {"printer_model": "Bambu Lab A1", "feature_version": 1}
    for name, (low, high) in NUMBERS.items():
        value = raw.get(name)
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else None
        if name == "sparse_infill_density" and isinstance(value, str):
            value = value.removesuffix("%")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number) and low <= number <= high:
            number = round(number, 4)
            result[name] = int(number) if number.is_integer() else number
    materials = raw.get("plate_filaments") or raw.get("filament_type") or []
    if isinstance(materials, str):
        materials = [materials]
    if isinstance(materials, list):
        result["materials"] = sorted(
            {m if isinstance(m, str) and m in MATERIALS else "OTHER" for m in materials}
        )
    support = raw.get("support_used")
    if support in ("true", "false"):
        result["support_used"] = support == "true"
    return result


def local_rows(store, *, calibrations=None, live=None):
    # Identical evidence and a unique selected plate are required when linking labels.
    # The fleet summary also opens databases from older clients in read-only mode.
    # Fleet summaries may open a pre-upgrade database read-only.
    tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    exclusions = "review_exclusions" if "review_exclusions" in tables else "exchange"
    exclusion_flag = "0"
    if exclusions in tables:
        exclusion_flag = f"""EXISTS(SELECT 1 FROM {exclusions} x
            WHERE (x.source,x.run)=(r.source,r.run) AND x.excluded=1)"""
    release_flag = "0"
    if "released_videos" in tables:
        release_flag = """EXISTS(SELECT 1 FROM released_videos v
                          WHERE (v.source,v.run,v.video)=(r.source,r.run,r.video))"""
    rows = store.db.execute(f"""
        SELECT r.source,r.run,r.state,r.started,r.ended,r.video,r.chosen_plate,
               {release_flag} AS released,
               p.plate,p.toolpath,p.features,o.id AS observation,o.origin,o.label,o.evidence,
               o.video AS reviewed_video,{exclusion_flag} AS excluded
        FROM runs r LEFT JOIN archives a USING(source,archive)
        LEFT JOIN plates p ON p.package=a.package AND a.parse_error IS NULL
          AND p.plate=COALESCE(r.chosen_plate,
              (SELECT MIN(plate) FROM plates WHERE package=a.package HAVING COUNT(*)=1))
        LEFT JOIN observations o ON o.id=(SELECT id FROM observations
            WHERE source=r.source AND run=r.run AND (origin='human' OR
            (video=r.video AND substr(method,-length(r.state)-1)='/' || lower(r.state)))
            ORDER BY (origin='human') DESC,id DESC LIMIT 1)
        ORDER BY COALESCE(r.ended,r.started,'9999') DESC,r.run DESC
    """).fetchall()
    prints = []
    for row in rows:
        event = calibration.identify(store.root, row, live)
        if event is None:
            prints.append(row)
        elif calibrations is not None:
            calibrations.append(event)
    return prints


def candidate(row):
    if row["state"] == "interrupted":
        return None, "终态缺失"
    if row["state"] not in FINISHED:
        return None, "进行中"
    evidence = json.loads(row["evidence"] or "null")
    if (
        not row["video"]
        and row["label"] != "unknown"
        and not (
            row["origin"] == "human"
            and isinstance(evidence, dict)
            and evidence.get("confirmed_without_video") is True
        )
    ):
        return None, "无录像 · 待本人确认"
    if not row["features"]:
        return None, "缺切片或盘号待确认"
    raw = json.loads(row["features"])
    if raw.get("printer_model") != "Bambu Lab A1":
        return None, "机型待确认"
    if row["reviewed_video"] and row["reviewed_video"] != row["video"]:
        return None, "录像已变更，需复核"
    if row["label"] not in ("visible_failure", "visibly_complete"):
        return None, "待复核" if not row["label"] else "无法判断"
    safe = features(raw)
    if not {"layer_count", "max_z_mm", "estimated_grams"} <= safe.keys():
        return None, "缺少必要切片参数"
    failure = row["label"] == "visible_failure"
    entries = issue_entries(evidence, failure) if row["origin"] == "human" else []
    result = {
        "features": safe,
        "target": int(failure),
        "reason": single_reason(entries) if failure else None,
        "issue_entries": entries,
    }
    return result, "已复核" if row["origin"] == "human" else "视觉候选"


def review_group(row, payload):
    """Use one set of review queues for desktop, web and fleet summaries."""
    if row["excluded"] or row["state"] not in FINISHED:
        return None
    return "ready" if row["origin"] == "human" and payload else "pending"


def rid(row):
    return hashlib.sha256(canonical([row["source"], row["run"]])).hexdigest()[:24]


def save_receipts(store, records, channel, batch, link):
    """Only called after submit validated the PR, never at preview or blob upload."""
    match = re.fullmatch(re.escape(github.WEB) + r"/pull/([1-9][0-9]{0,15})", link)
    if not match or channel not in ("training", "originals") or not HEX.fullmatch(batch):
        raise ValueError("无法核对贡献回执")
    number = int(match[1])
    try:
        with store.db:
            store.db.execute(RECEIPTS)
            store.db.executemany(
                "INSERT OR IGNORE INTO contribution_receipts VALUES(?,?,?,?)",
                [(record, channel, batch, number) for record in records],
            )
    except sqlite3.Error as exc:
        raise ValueError(f"GitHub 已确认 PR #{number}，本机未能保存回执。请检查磁盘后重试同一批。") from exc


def receipt_index(db):
    """One entry per physical run, including legacy public GitHub deliveries."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {}
    if "contribution_receipts" in tables:
        for record, channel, pr in db.execute(
            "SELECT record, channel, MAX(pr) FROM contribution_receipts GROUP BY record,channel"
        ):
            if channel in ("training", "originals") and type(pr) is int and pr > 0:
                result.setdefault(record, {})[channel] = pr
    if {"exchange", "deliveries"} <= tables:
        for row in db.execute(
            "SELECT x.source,x.run FROM exchange x JOIN deliveries d USING(sample) "
            "WHERE d.endpoint=? AND d.rev>0", ("github://" + github.REPO,)
        ):
            result.setdefault(rid(row), {})["public"] = None
    return result


def review_counts(root, *, with_contributed=False):
    """Count one private library without running setup, creating keys or opening footage."""
    index = root.absolute() / "index.sqlite3"
    try:
        try:
            index.stat()
        except FileNotFoundError:
            return (0, 0, 0) if with_contributed else (0, 0)
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            db.row_factory = sqlite3.Row
            receipts = receipt_index(db)
            contributed = 0
            counts = {"pending": 0, "ready": 0}
            for row in local_rows(SimpleNamespace(root=root, db=db)):
                group = review_group(row, candidate(row)[0])
                if rid(row) in receipts:
                    contributed += 1
                    if group == "ready":
                        continue
                if group:
                    counts[group] += 1
            pair = counts["pending"], counts["ready"]
            return (*pair, contributed) if with_contributed else pair
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None  # A busy or incompatible library must not look like an empty one.


def exclude(store, source, run, value):
    with store.db:
        store.db.execute(
            """INSERT INTO review_exclusions(source,run,excluded) VALUES (?,?,?)
            ON CONFLICT(source,run) DO UPDATE SET excluded=excluded.excluded""",
            (source, run, int(value)),
        )


def reviewed_rows(store):
    """Only local human reviews count. Ignore conflicting labels for the same recording."""
    groups = {}
    for row in local_rows(store):
        if row["excluded"] or row["origin"] != "human":
            continue
        data, _ = candidate(row)
        if not data:
            continue
        group = row["video"] or (row["source"], row["run"])
        groups.setdefault(group, []).append({
            **data, "group_gcode_sha256": row["toolpath"], "label_origin": "human",
        })
    for rows in groups.values():
        if len({(r["group_gcode_sha256"], r["target"]) for r in rows}) == 1:
            yield rows[0]


def check(condition):
    if not condition:
        raise ValueError("训练数据格式或字段不符合要求")


def validate_features(f):
    check(
        isinstance(f, dict)
        and f.get("printer_model") == "Bambu Lab A1"
        and type(f.get("feature_version")) is int
        and f["feature_version"] == 1
        and {"layer_count", "max_z_mm", "estimated_grams"} <= f.keys()
    )
    check(
        f.keys() <= (NUMBERS.keys() | {"printer_model", "feature_version", "materials", "support_used"})
    )
    for k in NUMBERS.keys() & f.keys():
        low, high = NUMBERS[k]
        check(type(f[k]) in (int, float) and low <= f[k] <= high)
    check(int(f["layer_count"]) == f["layer_count"])
    check(type(f.get("support_used", False)) is bool)
    materials = f.get("materials", [])
    check(
        isinstance(materials, list)
        and len(materials) <= len(MATERIALS)
        and all(isinstance(m, str) and m in MATERIALS for m in materials)
    )
