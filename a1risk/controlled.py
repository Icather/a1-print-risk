"""Maintainer-only, offline ingestion. No GitHub credentials or remote calls."""
import argparse
import json
import re
import secrets
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from . import aggregate, contributions as c, originals as o, training as t
from .restore_originals import _decrypt, receiver_key, restore

SCHEMA = """
CREATE TABLE IF NOT EXISTS people(alias TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS devices(author TEXT PRIMARY KEY, owner TEXT NOT NULL, id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS samples(
    token TEXT PRIMARY KEY, sample TEXT UNIQUE NOT NULL, device TEXT NOT NULL,
    batch TEXT NOT NULL, family TEXT, payload BLOB);
CREATE TABLE IF NOT EXISTS batches(batch TEXT PRIMARY KEY, author TEXT NOT NULL);
"""


def private_path(path):
    path = Path(path).resolve()
    if any((d / ".git").exists() for d in (path, *path.parents)):
        raise ValueError("私有接收库和训练导出必须放在 Git 工作树之外")
    return path


def _read_training(folder, key, directory):
    path = directory / "table.zip"
    manifest = _decrypt(folder, path, key, kind=o.TRAINING)
    with zipfile.ZipFile(path) as z:
        if z.namelist() != ["训练表.json"]:
            raise ValueError("训练包夹带未知文件")
        entry = z.infolist()[0]
        if entry.compress_type != zipfile.ZIP_STORED or entry.file_size > t.MAX_TABLE:
            raise ValueError("训练包超限或格式错误")
        return t.decode(z.read(entry), manifest["author"]), 0


def _read_originals(folder, key, directory):
    path = directory / "originals.zip"
    restore(folder, path, key)
    rows, skipped, cache = [], 0, {}
    with zipfile.ZipFile(path) as z:
        index = json.loads(z.read("打印记录.json"))
        files = {digest: digest + "." + kind for digest, kind, size in index["files"]}
        for item in index["records"]:
            raw, evidence = item.get("features"), item.get("evidence") or {}
            if (item.get("training_eligible", True) is not True or item["origin"] != "human" or item["review_current"] is not True
                    or item["label"] not in ("visible_failure", "visibly_complete")
                    or item["state"] not in c.FINISHED or not item.get("package")
                    or not item.get("toolpath") or not item.get("plate") or not raw
                    or raw.get("printer_model") != "Bambu Lab A1"):
                skipped += 1
                continue
            f = c.features(raw)
            if not {"layer_count", "estimated_grams", "max_z_mm"} <= f.keys():
                skipped += 1
                continue
            group = item["toolpath"]
            source = item["package"], item["plate"], group
            if source not in cache:
                blob = directory / "slice"
                with z.open(files[item["package"]]) as src, blob.open("wb") as out:
                    shutil.copyfileobj(src, out)
                cache[source] = t.metrics(blob, item["plate"], group)
            failed = int(item["label"] == "visible_failure")
            reason = evidence.get("reason")
            rows.append(t.make_row(index["author"], item["id"], group, f, failed,
                                   reason if failed and reason in c.REASONS else None,
                                   evidence, cache[source]))
    return rows, skipped


def ingest(db, folder, key, owner, *, originals=False, replace=False):
    # owner is a private, manually verified alias shared by all devices of one person.
    if not re.fullmatch("[a-z0-9_-]{1,48}", owner):
        raise ValueError("使用已核对的贡献者代号，仅允许小写字母、数字、连字符及下划线")
    kind = o.FORMAT if originals else o.TRAINING
    with (folder / "manifest.json").open("rb") as src:
        m = o.verify_manifest(src.read(128*1024+1), kind=kind)
    batch, author = m["batch"], m["author"]
    db.executescript(SCHEMA)
    if db.execute("SELECT 1 FROM batches WHERE batch=?", (batch,)).fetchone():
        if not db.execute("SELECT 1 FROM devices WHERE author=? AND owner=?", (author, owner)).fetchone():
            raise ValueError("同一批次不能改绑贡献者")
        return dict(added=0, repeated_batch=True)
    with tempfile.TemporaryDirectory() as tmp:
        read = _read_originals if originals else _read_training
        rows, skipped = read(folder, key, Path(tmp))
        with (folder / "manifest.json").open("rb") as src:
            if m != o.verify_manifest(src.read(128*1024+1), kind=kind):
                raise ValueError("清单已变更")
    if len({r["sample"] for r in rows}) != len(rows):
        raise ValueError("同一批存在重复实打")
    added = corrected = held = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO people VALUES(?,?)", (owner, secrets.token_hex(16)))
        db.execute("INSERT OR IGNORE INTO devices VALUES(?,?,?)", (author, owner, secrets.token_hex(16)))
        bound, device = db.execute("SELECT owner,id FROM devices WHERE author=?", (author,)).fetchone()
        if bound != owner:
            raise ValueError("一个签名库不能计作多位贡献者")
        db.execute("INSERT INTO batches VALUES(?,?)", (batch, author))
        for row in rows:
            token = row["sample"]
            content = c.canonical(t.normalized_row(row))
            old = db.execute("SELECT device,payload FROM samples WHERE token=?", (token,)).fetchone()
            if old is None:
                db.execute("INSERT INTO samples VALUES(?,?,?,?,NULL,?)",
                           (token, secrets.token_hex(16), device, batch, content))
                added += 1
            elif old[0] != device:
                raise ValueError("样本归属冲突")
            elif (old[1] is None or old[1] == content
                  or c.canonical(t.normalized_row(json.loads(old[1]))) == content):
                held += 1
            elif replace:
                db.execute("UPDATE samples SET payload=?,batch=? WHERE token=?", (content,batch,token))
                corrected += 1
            else:
                raise ValueError("同一盘有不同记录。请先核对修订顺序，再显式指定 --replace")
    return dict(added=added, corrected=corrected, duplicate_or_withdrawn=held, skipped=skipped)


def active(db):
    for sample, contributor, device, batch, family, payload in db.execute("""
        SELECT s.sample,p.id,d.id,s.batch,s.family,s.payload FROM samples s
        JOIN devices d ON d.id=s.device JOIN people p ON p.alias=d.owner
        WHERE payload IS NOT NULL ORDER BY s.sample"""):
        record = t.normalized_row(json.loads(payload))
        yield dict(record, sample=sample, contributor=contributor, device=device,
                   batch=t.token("batch", batch), family=family or record["group"])


def export(db, folder):
    folder = private_path(folder)
    folder.mkdir(parents=True, exist_ok=False)
    with (folder/"特征.jsonl").open("xb") as features, (folder/"标签.jsonl").open("xb") as labels, (
        folder/"分组.jsonl").open("xb") as groups:
        for row in active(db):
            for dest, keys in [(features, ("sample","features")),
                               (labels, ("sample","target","reason","failure_layer","issue_entries")),
                               (groups, ("sample","group","family","device","contributor","batch"))]:
                dest.write(c.canonical({k:row[k] for k in keys}) + b"\n")


def publish(db, ledger, root):
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)/"rows.jsonl"
        with source.open("xb") as stream:
            for row in active(db):
                stream.write(c.canonical(row) + b"\n")
        return aggregate.publish(source, private_path(ledger), root)


def main():
    parser = argparse.ArgumentParser(description="三层数据维护工具，受控库仅限离线使用")
    parser.add_argument("--db", required=True, type=Path)
    commands = parser.add_subparsers(dest="cmd", required=True)
    ingest_cmd = commands.add_parser("ingest")
    ingest_cmd.add_argument("folder", type=Path)
    ingest_cmd.add_argument("--owner", required=True, help="已核验的人员代号，同一人的多台设备使用相同代号")
    ingest_cmd.add_argument("--key", type=Path)
    ingest_cmd.add_argument("--originals", action="store_true", help="已核验授权的原件包，按人工结论抽取")
    ingest_cmd.add_argument("--replace", action="store_true")
    commands.add_parser("export").add_argument("output", type=Path)
    commands.add_parser("withdraw").add_argument("sample")
    family = commands.add_parser("family")
    family.add_argument("code")
    family.add_argument("samples", nargs="+")
    stat = commands.add_parser("statistics")
    stat.add_argument("--ledger", required=True, type=Path)
    stat.add_argument("--root", default=Path.cwd(), type=Path)
    commands.add_parser("status")
    args = parser.parse_args()
    path = private_path(args.db)
    if args.cmd != "ingest" and not path.is_file():
        parser.error("指定的私有库不存在")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        if args.cmd == "ingest":
            print(ingest(db, args.folder, receiver_key(args.key), args.owner,
                         originals=args.originals, replace=args.replace))
        elif args.cmd == "export":
            export(db, args.output)
        elif args.cmd == "statistics":
            print(publish(db, args.ledger, args.root) or "无新分组满足公开阈值，未发布")
        elif args.cmd in ("withdraw", "family"):
            with db:
                for sample in ([args.sample] if args.cmd == "withdraw" else args.samples):
                    change = ("payload=NULL", ()) if args.cmd == "withdraw" else (
                        "family=?", (t.token("family", args.code),))
                    if db.execute("UPDATE samples SET " + change[0] +
                                  " WHERE sample=? AND payload IS NOT NULL", (*change[1], sample)).rowcount != 1:
                        raise ValueError("无此有效样本")
        else:
            rows = list(active(db))
            print(dict(samples=len(rows), failures=sum(r["target"] for r in rows),
                       contributors=len({r["contributor"] for r in rows}), devices=len({r["device"] for r in rows})))


if __name__ == "__main__":
    main()
