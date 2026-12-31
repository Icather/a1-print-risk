"""Local-only cleanup. Preserve the evidence identity used by reviews and exports."""
import hashlib
import json
import re
import sqlite3
import stat
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from . import desktop
from .contributions import FINISHED, receipt_index, rid
from .store import open_store


@dataclass(frozen=True)
class Video:
    root: Path
    source: str
    run: int
    digest: str
    path: Path
    size: int
    stamp: tuple
    device: str
    date: str
    verdict: str
    state: str
    review: int
    description: str
    # Contribution receipts affect selection only, not archive identity.
    contributed: bool = field(default=False, compare=False)


def _locations(root):
    old = root / "objects"
    config = root / "附件存储位置.txt"
    extra = Path(config.read_text(encoding="utf-8-sig").strip()) if config.exists() else old
    if not extra.is_absolute():
        raise ValueError("请先核对附件存储位置，需要绝对路径")
    return {old.resolve(), extra.resolve()}


def _blob(base, digest):
    path = base / digest[:2] / digest
    if path.resolve() != path or path.is_symlink():
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0:
        return None
    return path, info.st_size, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def scan(root):
    """Read all sibling libraries, including their older in-place object directories."""
    owners = defaultdict(set)
    protected = set()
    candidates = []
    for library in desktop.profiles(Path(root).resolve()):
        index = library / "index.sqlite3"
        if not index.is_file():
            continue
        bases = _locations(library)
        live = desktop.state(library)
        device = desktop.profile_alias(library) or desktop.profile_host(library) or "主库"
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            receipts = receipt_index(db)
            for row in db.execute("""SELECT source,run,video FROM runs WHERE video IS NOT NULL
                    UNION SELECT source,run,video FROM camera_timelines
                    UNION SELECT source,run,video FROM observations WHERE video IS NOT NULL"""):
                for base in bases:
                    owners[base, row["video"]].add((library, row["source"], row["run"]))
            for row in db.execute("""SELECT package FROM archives UNION SELECT package FROM plates
                    UNION SELECT package FROM studio_packages"""):
                protected.add(row[0])
            for row in db.execute("SELECT evidence FROM observations WHERE evidence LIKE '%model_marks%'"):
                marks = json.loads(row[0]).get("model_marks")
                if marks:
                    protected.add(marks["ref"]["blob"])
            for row in db.execute("""SELECT r.*,o.id AS revision,o.label,o.video AS evidence_video,o.evidence,
                    (SELECT file FROM studio_packages WHERE package=a.package LIMIT 1) AS filename,
                    (SELECT features FROM plates WHERE package=a.package AND
                     plate=coalesce(r.chosen_plate,1)) AS features
                    FROM runs r LEFT JOIN archives a USING(source,archive)
                    LEFT JOIN observations o ON o.id=(SELECT max(id) FROM observations
                      WHERE source=r.source AND run=r.run AND origin='human')
                    WHERE r.video IS NOT NULL"""):
                key = row["video"]
                if row["state"] not in FINISHED or not re.fullmatch("[0-9a-f]{64}", key):
                    continue
                if live.get("stage") in ("printing", "collecting") and str(live.get("run")) == str(row["run"]):
                    continue
                files = [_blob(base, key) for base in bases]
                found = [v for v in files if v]
                if len(found) != 1:
                    continue
                file, size, stamp = found[0]
                label = row["label"] if row["evidence_video"] in (None, key) else None
                if label == "visibly_complete" and (json.loads(row["evidence"] or "null") or {}).get("annotation"):
                    label = "defect"
                features = json.loads(row["features"] or "{}")
                grams = features.get("estimated_grams")
                title = Path(row["filename"]).name if row["filename"] else ""
                desc = " · ".join(x for x in (title, f"{grams} g" if grams else "", str(row["run"])) if x)
                candidates.append(Video(library, row["source"], row["run"], key, file, size, stamp,
                                        device, row["ended"] or row["started"] or "", label or "",
                                        row["state"], row["revision"] or 0, desc,
                                        contributed=rid(row) in receipts))
    return sorted((v for v in candidates if v.digest not in protected and
                   len(owners[v.path.parent.parent, v.digest]) == 1),
                  key=lambda v: (v.date, v.run), reverse=True)


def release(root, selected):
    """Only use paths freshly derived from the index. Never hold a DB lock while hashing."""
    removed, skipped = [], []
    for item in dict.fromkeys(selected):
        try:
            if item not in scan(root):
                raise ValueError("记录已变化或附件被共用")
            with item.path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != item.digest:
                    raise ValueError("文件内容与归档摘要不符")
            with open_store(item.root) as store, store.db as db:
                db.execute("BEGIN IMMEDIATE")
                if item not in scan(root) or store.object_path(item.digest).resolve() != item.path:
                    raise ValueError("文件或复核结果已变化")
                db.execute("""INSERT OR REPLACE INTO released_videos(source,run,video,bytes)
                              VALUES(?,?,?,?)""", (item.source, item.run, item.digest, item.size))
                item.path.unlink()
            removed.append(item)
        except (OSError, ValueError, sqlite3.Error) as exc:
            skipped.append((item, str(exc)))
    return removed, skipped
