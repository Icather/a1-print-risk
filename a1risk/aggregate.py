"""Publish mutually exclusive material statistics from controlled training rows.

The local ledger must follow the publication history across versions. Its sample
IDs are private, stable identifiers supplied by the maintainer's merged dataset.
"""

import argparse
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from .annotations import ISSUES, issue_counts, validate_issue_labels

FORMAT = "a1risk/statistics/1"
MATERIALS = ("PLA", "PETG", "ABS_ASA", "TPU", "OTHER")
MATERIAL_CLASS = {
    "PLA": "PLA", "PLA-CF": "PLA",
    "PETG": "PETG", "PETG-CF": "PETG",
    "ABS": "ABS_ASA", "ASA": "ABS_ASA",
    "TPU": "TPU",
}
PUBLIC_COLUMNS = {
    "material", "plates", "failed", "contributors",
    "max_contributor_share_percent", "classified_failures",
}
IDENTIFIER = re.compile(r"[0-9a-f]{32}")
RELEASE_FILE = re.compile(r"[0-9]{6}\.json")
SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    number INTEGER PRIMARY KEY CHECK(number BETWEEN 1 AND 999999),
    data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS published_samples (
    sample TEXT PRIMARY KEY,
    release INTEGER NOT NULL REFERENCES releases(number)
);
"""


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_public(obj):
    """Enforce the complete public schema and all verifiable cell thresholds."""
    _require(type(obj) is dict and obj.keys() == {"format", "rows"}, "无效公开统计字段")
    _require(obj["format"] == FORMAT, "无效公开统计格式")
    rows = obj["rows"]
    _require(type(rows) is list and 1 <= len(rows) <= len(MATERIALS), "无效公开统计表")
    previous = -1
    for row in rows:
        _require(type(row) is dict and row.keys() == PUBLIC_COLUMNS, "无效公开统计行字段")
        material = row["material"]
        _require(type(material) is str and material in MATERIALS, "无效材料大类")
        index = MATERIALS.index(material)
        _require(index > previous, "材料大类重复或顺序无效")
        previous = index
        plates, failed, contributors, share = (
            row[key] for key in ("plates", "failed", "contributors", "max_contributor_share_percent")
        )
        _require(all(type(n) is int for n in (plates, failed, contributors, share)), "统计必须为整数")
        _require(plates >= 20 and 3 <= failed <= plates - 3 and 5 <= contributors <= plates,
                 "统计行未达到公开阈值")
        _require(share in (10, 20, 30), "单人盘数占比超过30%或档位无效")
        # Check whether the published rounded share is attainable with the counts.
        least_max = max((plates + contributors - 1) // contributors,
                        (share - 10) * plates // 100 + 1)
        greatest_max = min(plates - contributors + 1, share * plates // 100)
        _require(least_max <= greatest_max, "贡献人数与占比档位矛盾")
        classified = row["classified_failures"]
        _require(classified is None or (type(classified) is int and 3 <= classified <= failed - 3),
                 "具体原因标注覆盖度不足以公开")
    return obj


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "JSON含重复字段")
        result[key] = value
    return result


def _encode(obj):
    validate_public(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def decode_public(raw):
    """Require canonical bytes as well as a strict schema for public files."""
    obj = json.loads(raw, object_pairs_hook=_unique_object)
    _require(raw == _encode(obj), "公开统计必须保持工具生成的规范字节")
    return obj


def _validate_row(row):
    _require(type(row) is dict, "训练行必须为JSON对象")
    for name in ("sample", "contributor", "device"):
        value = row.get(name)
        _require(type(value) is str and IDENTIFIER.fullmatch(value), "训练行编号无效")
    features = row.get("features")
    _require(type(features) is dict and type(features.get("materials")) is list,
             "训练行缺少材料列表")
    _require(all(type(m) is str for m in features["materials"]), "训练行的材料必须为字符串")
    target = row.get("target")
    _require(type(target) is int and target in (0, 1), "训练行结果必须为0或1")
    _require("reason" in row, "训练行缺少结果原因字段")
    reason = row["reason"]
    _require(reason is None or (target == 1 and type(reason) is str and reason in ISSUES),
             "训练行结果原因无效")
    if "issue_entries" in row:
        layers = features.get("layer_count", 50000)
        _require(type(layers) is int and 1 <= layers <= 50000, "训练行层数无效")
        validate_issue_labels(row, layers)


def read_rows(path):
    rows = []
    samples = set()
    with Path(path).open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, object_pairs_hook=_unique_object)
                _validate_row(row)
                _require(row["sample"] not in samples, "训练表中样本编号重复")
            except ValueError as exc:
                # Do not print the input line or its identifiers.
                raise ValueError(f"训练表第{line_number}行无效") from exc
            samples.add(row["sample"])
            rows.append(row)
    return rows


def material_class(materials):
    classes = {MATERIAL_CLASS.get(material.upper(), "OTHER") for material in materials}
    return next(iter(classes)) if len(classes) == 1 else "OTHER"


def _aggregate(rows, published):
    groups = defaultdict(list)
    for row in rows:
        if row["sample"] not in published:
            groups[material_class(row["features"]["materials"])].append(row)
    table = []
    samples = set()
    for material in MATERIALS:
        group = groups[material]
        plates = len(group)
        counts = Counter(row["contributor"] for row in group)
        failed = sum(row["target"] for row in group)
        if plates < 20 or len(counts) < 5 or min(failed, plates - failed) < 3:
            continue
        most = max(counts.values())
        if most * 100 > plates * 30:
            continue
        classified = sum(
            1 for row in group if row["target"] and (
                row["reason"] not in (None, "other")
                or any(key != "other" for key in issue_counts(row.get("issue_entries", [])))
            )
        )
        table.append({
            "material": material,
            "plates": plates,
            "failed": failed,
            "contributors": len(counts),
            "max_contributor_share_percent": 10 * ((10 * most + plates - 1) // plates),
            "classified_failures": classified if min(classified, failed - classified) >= 3 else None,
        })
        samples.update(row["sample"] for row in group)
    if not table:
        return None, set()
    return validate_public({"format": FORMAT, "rows": table}), samples


def _release_path(directory, number):
    return directory / f"{number:06d}.json"


def _write_release(path, data):
    """Atomically create an immutable public file, with no overwrite."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".statistics-", dir=path.parent.parent) as temp:
        temporary = Path(temp) / "publication.json"
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)


def _sync_releases(db, directory):
    """Reconcile the public directory against this ledger, including crash recovery."""
    releases = dict(db.execute("SELECT number, data FROM releases ORDER BY number"))
    _require(list(releases) == list(range(1, len(releases) + 1)), "私有账本版号不连续")
    _require(directory.resolve() == directory, "公开统计目录不得重定向")
    if directory.exists():
        for path in directory.iterdir():
            _require(path.is_file() and not path.is_symlink() and RELEASE_FILE.fullmatch(path.name),
                     "公开统计目录含不允许的条目")
            number = int(path.stem)
            _require(number in releases and path.read_bytes() == releases[number],
                     "公开统计与私有账本不一致")
    for number, data in releases.items():
        decode_public(data)
        path = _release_path(directory, number)
        if not path.exists():
            # A crash after the ledger commit can leave its immutable output absent.
            _write_release(path, data)
    return len(releases)


def publish(source, ledger, root=Path.cwd()):
    """Publish a new disjoint batch, or return None if no cell is eligible."""
    root = Path(root).resolve()
    directory = root / "dataset" / "statistics"
    ledger = Path(ledger).resolve()
    _require(not ledger.is_relative_to(root), "私有账本必须放在仓库外")
    rows = read_rows(source)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(ledger, timeout=30)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            number = _sync_releases(db, directory) + 1
            published = {sample for (sample,) in db.execute("SELECT sample FROM published_samples")}
            obj, samples = _aggregate(rows, published)
            if obj is None:
                return None
            _require(number <= 999999, "公开统计版号用尽")
            db.execute("INSERT INTO releases(number, data) VALUES (?, ?)", (number, _encode(obj)))
            db.executemany("INSERT INTO published_samples(sample, release) VALUES (?, ?)",
                           ((sample, number) for sample in sorted(samples)))
        # Reserve the sample IDs durably before publishing, so concurrent runs or
        # retries cannot leak overlapping counts. The next run repairs missing output.
        with db:
            db.execute("BEGIN IMMEDIATE")
            _sync_releases(db, directory)
        return _release_path(directory, number)


def main(argv=None):
    parser = argparse.ArgumentParser(description="维护者公开材料大类统计（互斥样本批次）")
    commands = parser.add_subparsers(dest="command", required=True)
    release = commands.add_parser("publish", help="生成新一期固定格式公开统计")
    release.add_argument("source", type=Path, help="受控合并训练JSONL")
    release.add_argument("--ledger", required=True, type=Path, help="仓库外私有SQLite账本，跨版本保留")
    release.add_argument("--root", type=Path, default=Path.cwd(), help="公开统计所在仓库根目录")
    check = commands.add_parser("check", help="校验规范公开统计文件")
    check.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        decode_public(args.file.read_bytes())
        print("公开统计格式校验通过")
        return
    result = publish(args.source, args.ledger, args.root)
    if result is None:
        print("没有新的材料大类达到发布阈值（至少5位独立贡献者、20盘、单人不超过30%、失败及完成各至少3盘），本次不新增统计。")
    else:
        print(result.relative_to(args.root.resolve()).as_posix())


if __name__ == "__main__":
    main()
