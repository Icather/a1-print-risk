"""Versioned, signed, reversible exchange of pre-print features and outcomes."""

import hashlib
import json
import math
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from . import calibration
from .annotations import ISSUES, validate_annotation

FORMAT = "a1risk/1"
ANNOTATED = "a1risk/2"
CONFIRMED = "a1risk/3"
LIMIT = 500
MAX_BYTES = 2 * 1024 * 1024
HEX = re.compile("[0-9a-f]{64}")
FINISHED = ("completed", "failed", "aborted", "cancelled")
LEGACY_REASONS = ("spaghetti", "detached", "warp", "support", "extrusion", "other")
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
SCHEMA = """
CREATE TABLE IF NOT EXISTS identity_key (id INTEGER PRIMARY KEY CHECK(id=1), seed BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS exchange (
 source TEXT NOT NULL, run INTEGER NOT NULL, sample TEXT NOT NULL UNIQUE, rev INTEGER NOT NULL,
 payload TEXT, excluded INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(source,run)
);
CREATE TABLE IF NOT EXISTS deliveries (
 endpoint TEXT NOT NULL, sample TEXT NOT NULL, rev INTEGER NOT NULL, sent_at TEXT NOT NULL,
 PRIMARY KEY(endpoint,sample)
);
CREATE TABLE IF NOT EXISTS inbox (
 author TEXT NOT NULL, sample TEXT NOT NULL, rev INTEGER NOT NULL, payload TEXT, received TEXT NOT NULL,
 PRIMARY KEY(author,sample)
);
CREATE TABLE IF NOT EXISTS allowed_authors (author TEXT PRIMARY KEY);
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


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
    release_flag = "0"
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='released_videos'").fetchone():
        release_flag = """EXISTS(SELECT 1 FROM released_videos v
                          WHERE (v.source,v.run,v.video)=(r.source,r.run,r.video))"""
    rows = store.db.execute(f"""
        SELECT r.source,r.run,r.state,r.started,r.ended,r.video,r.chosen_plate,
               {release_flag} AS released,
               p.plate,p.toolpath,p.features,o.id AS observation,o.origin,o.label,o.evidence,
               o.video AS reviewed_video,x.excluded,x.sample,x.rev
        FROM runs r LEFT JOIN archives a USING(source,archive)
        LEFT JOIN plates p ON p.package=a.package AND a.parse_error IS NULL
          AND p.plate=COALESCE(r.chosen_plate,
              (SELECT MIN(plate) FROM plates WHERE package=a.package HAVING COUNT(*)=1))
        LEFT JOIN observations o ON o.id=(SELECT id FROM observations
            WHERE source=r.source AND run=r.run AND (origin='human' OR
            (video=r.video AND substr(method,-length(r.state)-1)='/' || lower(r.state)))
            ORDER BY (origin='human') DESC,id DESC LIMIT 1)
        LEFT JOIN exchange x ON (r.source,r.run)=(x.source,x.run)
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
    reason = evidence.get("reason") if isinstance(evidence, dict) else None
    failure = row["label"] == "visible_failure"
    result = {
        "features": safe,
        "toolpath": row["toolpath"],
        "origin": row["origin"],
        "target": int(failure),
        "reason": reason if failure and reason in REASONS else None,
        "recording": hashlib.sha256(("a1risk/1:" + row["video"]).encode()).hexdigest()
        if row["video"]
        else None,
    }
    if not row["video"]:
        result["confirmed_without_video"] = True
    if (
        isinstance(evidence, dict)
        and evidence.get("share_annotation") is True
        and row["origin"] == "human"
    ):
        note = evidence["annotation"]
        # Exact local frame offsets have no equivalent in the public percentage schema.
        if isinstance(note, dict) and isinstance(note.get("regions"), list):
            note = {**note, "regions": [s for s in note["regions"]
                                         if not isinstance(s, dict) or "frame_index" not in s]}
        if not isinstance(note, dict) or any(note.values()):
            result["annotation"] = validate_annotation(note, safe["layer_count"], bool(row["video"]))
    return result, "已复核" if row["origin"] == "human" else "视觉候选"


def review_group(row, payload):
    """Use one set of review queues for desktop, web and fleet summaries."""
    if row["excluded"] or row["state"] not in FINISHED:
        return None
    return "ready" if row["origin"] == "human" and payload else "pending"


def review_counts(root):
    """Count one private library without running setup, creating keys or opening footage."""
    index = root.absolute() / "index.sqlite3"
    try:
        try:
            index.stat()
        except FileNotFoundError:
            return 0, 0
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            db.row_factory = sqlite3.Row
            counts = {"pending": 0, "ready": 0}
            for row in local_rows(SimpleNamespace(root=root, db=db)):
                group = review_group(row, candidate(row)[0])
                if group:
                    counts[group] += 1
            return counts["pending"], counts["ready"]
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None  # A busy or incompatible library must not look like an empty one.


def exclude(store, source, run, value):
    with store.db:
        store.db.execute(
            """INSERT INTO exchange(source,run,sample,rev,excluded) VALUES (?,?,?,0,?)
            ON CONFLICT(source,run) DO UPDATE SET excluded=excluded.excluded""",
            (source, run, secrets.token_hex(16), int(value)),
        )


def prepare(store, include_vision=False, endpoint=None, only=None, *, public=False):
    """Keep revisions stable across retries. Tombstones prevent stale files reviving withdrawals."""
    records = []
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        previous = {(r["source"], r["run"]): r for r in store.db.execute("SELECT * FROM exchange")}
        delivered = dict(
            store.db.execute("SELECT sample,rev FROM deliveries WHERE endpoint=?", (endpoint,))
        )
        size = 512
        for row in local_rows(store):
            local = row["source"], row["run"]
            if only is not None and local not in only:
                continue
            old = previous.get(local)
            payload, _ = candidate(row)
            if row["excluded"]:
                payload = None
            if payload and payload["origin"] == "vision" and not include_vision:
                if not old or not old["payload"] or json.loads(old["payload"])["origin"] == "vision":
                    continue
                payload = None
            if not payload and (not old or not old["rev"]):
                continue
            if public and not payload and old["sample"] not in delivered:
                continue  # No disclosure of IDs from purely private exports.
            encoded = canonical(payload).decode() if payload else None
            sample = row["sample"] or secrets.token_hex(16)
            rev = row["rev"] or 0
            if not old or encoded != old["payload"]:
                rev += 1
                store.db.execute(
                    """INSERT INTO exchange(source,run,sample,rev,payload) VALUES(?,?,?,?,?)
                    ON CONFLICT(source,run) DO UPDATE SET rev=excluded.rev,payload=excluded.payload""",
                    (*local, sample, rev, encoded),
                )
            if endpoint and delivered.get(sample, 0) >= rev:
                continue
            item = {"sample": sample, "rev": rev, "data": payload}
            size += len(canonical(item)) + 1
            if size > MAX_BYTES:
                if endpoint and records:
                    break
                raise ValueError("所选记录超过 2 MiB，请缩小贡献范围或按单导出")
            records.append(item)
            if endpoint and len(records) == LIMIT:
                break
    if not records:
        return None
    if len(records) > LIMIT:
        raise ValueError("一次最多导出 500 条，请分批选择")
    detailed = any(
        r["data"] and ("annotation" in r["data"] or r["data"]["reason"] not in (None, *LEGACY_REASONS))
        for r in records
    )
    offline = any(r["data"] and not r["data"]["recording"] for r in records)
    body = {
        "format": CONFIRMED if offline else ANNOTATED if detailed else FORMAT,
        "author": author(store),
        "records": records,
    }
    body["signature"] = key(store).sign(canonical(body)).hex()
    validate(body)
    return body


def check(condition):
    if not condition:
        raise ValueError("贡献包格式、字段或签名不符合要求")


def validate_data(data, version=FORMAT):
    fields = {"features", "toolpath", "origin", "target", "reason", "recording"}
    check(isinstance(data, dict))
    if version == CONFIRMED and data.get("recording") is None:
        fields.add("confirmed_without_video")
        check(data.get("confirmed_without_video") is True and data.get("origin") == "human")
    if version in (ANNOTATED, CONFIRMED) and "annotation" in data:
        fields.add("annotation")
    check(set(data) == fields)
    check(type(data["target"]) is int and data["target"] in (0, 1))
    check(data["origin"] in ("human", "vision"))
    check(data["reason"] is None or (data["target"] == 1 and data["reason"] in REASONS))
    check(version in (ANNOTATED, CONFIRMED) or data["reason"] in (None, *LEGACY_REASONS))
    check(isinstance(data["toolpath"], str) and HEX.fullmatch(data["toolpath"]))
    recording = data["recording"]
    check(
        (recording is None and data["origin"] == "human")
        or (isinstance(recording, str) and HEX.fullmatch(recording))
    )
    f = data["features"]
    validate_features(f)
    if "annotation" in data:
        check(data["origin"] == "human")
        note = validate_annotation(data["annotation"], f["layer_count"], bool(recording))
        if data["target"]:
            check(data["reason"] == (note["issues"] or ["other"])[0])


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


def validate(bundle):
    check(isinstance(bundle, dict) and set(bundle) == {"format", "author", "records", "signature"})
    check(
        bundle["format"] in (FORMAT, ANNOTATED, CONFIRMED)
        and isinstance(bundle["author"], str)
        and HEX.fullmatch(bundle["author"])
    )
    check(isinstance(bundle["signature"], str) and re.fullmatch("[0-9a-f]{128}", bundle["signature"]))
    check(isinstance(bundle["records"], list) and 0 < len(bundle["records"]) <= LIMIT)
    check(len(canonical(bundle)) <= MAX_BYTES)
    signed = {k: v for k, v in bundle.items() if k != "signature"}
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(bundle["author"])).verify(
            bytes.fromhex(bundle["signature"]), canonical(signed)
        )
    except InvalidSignature as exc:
        raise ValueError("签名无效，贡献包可能已损坏") from exc
    seen = set()
    for row in bundle["records"]:
        check(isinstance(row, dict) and set(row) == {"sample", "rev", "data"})
        check(isinstance(row["sample"], str) and re.fullmatch("[0-9a-f]{32}", row["sample"]))
        check(row["sample"] not in seen and type(row["rev"]) is int and 0 < row["rev"] < 2**53)
        seen.add(row["sample"])
        if row["data"] is not None:
            validate_data(row["data"], bundle["format"])


def receive(store, bundle, *, trusted_file=False):
    validate(bundle)
    owner = bundle["author"]
    result = {"added": 0, "updated": 0, "withdrawn": 0, "skipped": 0}
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        if (
            not trusted_file
            and not store.db.execute("SELECT 1 FROM allowed_authors WHERE author=?", (owner,)).fetchone()
        ):
            raise PermissionError("接收端尚未授权此贡献公钥")
        for item in bundle["records"]:
            identity = owner, item["sample"]
            old = store.db.execute(
                "SELECT rev,payload FROM inbox WHERE author=? AND sample=?", identity
            ).fetchone()
            encoded = canonical(item["data"]).decode() if item["data"] else None
            if old and old["rev"] >= item["rev"]:
                if old["rev"] == item["rev"] and old["payload"] != encoded:
                    raise ValueError("相同样本版本出现冲突，本批次已回滚")
                result["skipped"] += 1
                continue
            store.db.execute(
                "INSERT OR REPLACE INTO inbox VALUES(?,?,?,?,?)",
                (*identity, item["rev"], encoded, utc()),
            )
            if encoded is None:
                result["withdrawn"] += 1
            elif old:
                result["updated"] += 1
            else:
                result["added"] += 1
    return {**result, "receipt": hashlib.sha256(canonical(bundle)).hexdigest()}


def received_rows(store, include_vision=False, *, with_local=False):
    # Count each recorded print once, even when two collectors observed it.
    rows = store.db.execute("SELECT * FROM inbox WHERE payload IS NOT NULL ORDER BY author,sample")
    by_evidence = {}
    # A local record may already have been imported from our own signed export.
    own = author(store) if with_local else None

    def samples():
        local_ids = set()
        if with_local:
            for row in local_rows(store):
                if row["sample"]:
                    local_ids.add(row["sample"])
                if row["excluded"] or row["origin"] != "human":
                    continue
                data, _ = candidate(row)
                if data:
                    yield [own, row["sample"] or (row["source"], row["run"])], data
        for row in rows:
            if row["author"] == own and row["sample"] in local_ids:
                continue
            yield [row["author"], row["sample"]], json.loads(row["payload"])

    for identity, data in samples():
        if data["recording"] is None and data.get("confirmed_without_video") is not True:
            continue
        if data["origin"] == "vision" and not include_vision:
            continue
        group = data["recording"] or tuple(identity)
        by_evidence.setdefault(group, []).append(
            {
                "id": identity,
                "group_gcode_sha256": data["toolpath"],
                "features": data["features"],
                "target": data["target"],
                "label_origin": data["origin"],
                **({"confirmed_without_video": True} if data.get("confirmed_without_video") else {}),
                "reason": data["reason"],
                **({"annotation": data["annotation"]} if "annotation" in data else {}),
            }
        )
    for group in by_evidence.values():
        preferred = [r for r in group if r["label_origin"] == "human"] or group
        if len({(r["group_gcode_sha256"], r["target"]) for r in preferred}) == 1:
            yield preferred[0]
