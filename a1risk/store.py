"""Immutable local blobs and a run-oriented SQLite index."""
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .annotations import issue_entries
from .slices import inspect_slice

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_exclusions (
    source TEXT NOT NULL, run INTEGER NOT NULL, excluded INTEGER NOT NULL,
    PRIMARY KEY (source, run)
);
CREATE TABLE IF NOT EXISTS plates (
    package TEXT NOT NULL, plate INTEGER NOT NULL, toolpath TEXT NOT NULL, features TEXT NOT NULL,
    PRIMARY KEY (package, plate)
);
CREATE TABLE IF NOT EXISTS archives (
    source TEXT NOT NULL, archive INTEGER NOT NULL, package TEXT NOT NULL, parse_error TEXT,
    PRIMARY KEY (source, archive)
);
CREATE TABLE IF NOT EXISTS runs (
    source TEXT NOT NULL, run INTEGER NOT NULL, printer INTEGER, archive INTEGER,
    chosen_plate INTEGER, state TEXT NOT NULL, started TEXT, ended TEXT,
    upstream_verdict TEXT, failure_reason TEXT, video TEXT, video_ref TEXT,
    PRIMARY KEY (source, run)
);
CREATE TABLE IF NOT EXISTS released_videos (
    source TEXT NOT NULL, run INTEGER NOT NULL, video TEXT NOT NULL, bytes INTEGER NOT NULL,
    released_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(source,run,video)
);
CREATE TABLE IF NOT EXISTS camera_timelines (
    source TEXT NOT NULL, run INTEGER NOT NULL, video TEXT NOT NULL, frames TEXT NOT NULL,
    PRIMARY KEY(source,run,video),
    FOREIGN KEY(source,run) REFERENCES runs(source,run) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS layer_events (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, run INTEGER NOT NULL,
    received_ms INTEGER NOT NULL, layer INTEGER NOT NULL, state TEXT NOT NULL,
    speed_pct INTEGER, speed_level INTEGER,
    nozzle_c REAL, nozzle_target_c REAL, bed_c REAL, bed_target_c REAL,
    progress_pct INTEGER, remaining_min INTEGER,
    FOREIGN KEY(source,run) REFERENCES runs(source,run) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS layer_events_run ON layer_events(source,run,id);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, run INTEGER NOT NULL,
    origin TEXT NOT NULL, method TEXT NOT NULL, label TEXT NOT NULL, video TEXT, evidence TEXT,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    FOREIGN KEY (source, run) REFERENCES runs(source, run)
);
CREATE INDEX IF NOT EXISTS observation_run ON observations(source,run,id);
CREATE UNIQUE INDEX IF NOT EXISTS one_vision_pass ON observations(source,run,method,video)
    WHERE origin='vision';
CREATE TABLE IF NOT EXISTS sources (name TEXT PRIMARY KEY, server TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS studio_packages(
    file TEXT, modified INTEGER, size INTEGER, package TEXT, folder TEXT, captured REAL,
    PRIMARY KEY(file,modified,size));
"""
LABELS = ("visible_failure", "visibly_complete", "unknown")


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.original_objects = self.objects
        location = self.root / "附件存储位置.txt"
        if location.exists():
            self.objects = Path(location.read_text(encoding="utf-8-sig").strip())
        self.objects.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "index.sqlite3", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.db.close()
            raise ValueError(f"不支持的数据库版本 {version}")
        # Migrate only the local exclusion flag, once, atomically with table creation.
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        migrate = ""
        if "exchange" in tables and "review_exclusions" not in tables:
            migrate = """
                INSERT OR IGNORE INTO review_exclusions(source,run,excluded)
                SELECT source,run,1 FROM exchange WHERE excluded=1;
            """
        self.db.executescript("BEGIN;\n" + SCHEMA + migrate + "\nPRAGMA user_version=1; COMMIT;")

    def object_path(self, digest):
        old = self.original_objects / digest[:2] / digest
        if old.is_file():
            return old
        return self.objects / digest[:2] / digest

    def released(self, source, run):
        return bool(self.db.execute("""SELECT 1 FROM runs JOIN released_videos USING(source,run,video)
            WHERE source=? AND run=?""", (source, run)).fetchone())

    def put(self, stream, expected_length=None, *, recording=False):
        digest = hashlib.sha256()
        size = 0
        with NamedTemporaryFile(dir=self.objects, delete=False) as handle:
            temp = Path(handle.name)
            try:
                while data := stream.read(1024 * 1024):
                    if recording:
                        from .privacy import guard
                        guard(self.root)
                    handle.write(data)
                    digest.update(data)
                    size += len(data)
            except BaseException:
                handle.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            if size == 0 or (expected_length is not None and size != expected_length):
                raise ValueError("附件为空或传输不完整")
            key = digest.hexdigest()
            path = self.object_path(key)
            path.parent.mkdir(exist_ok=True)
            if not path.exists():
                os.replace(temp, path)
            return key
        finally:
            temp.unlink(missing_ok=True)

    def index_package(self, key):
        plates = inspect_slice(self.object_path(key))
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO plates VALUES (?,?,?,?)",
                [(key, number, p["gcode_sha256"], json.dumps(p["features"], ensure_ascii=False))
                 for number, p in plates.items()],
            )
        return plates

    def record_run(self, source, row):
        with self.db:
            self.db.execute("""
                INSERT INTO runs(source,run,printer,archive,chosen_plate,state,started,ended,
                                 upstream_verdict,failure_reason)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source,run) DO UPDATE SET
                  printer=excluded.printer, archive=excluded.archive, chosen_plate=excluded.chosen_plate,
                  state=excluded.state, started=excluded.started, ended=excluded.ended,
                  upstream_verdict=excluded.upstream_verdict, failure_reason=excluded.failure_reason
            """, (source, row["id"], row.get("printer_id"), row.get("archive_id"), row.get("plate_id"),
                  row["status"], row.get("started_at"), row.get("completed_at"),
                  row.get("user_verdict"), row.get("failure_reason")))

    def observe(self, source, run, origin, method, label, video=None, evidence=None):
        if label not in LABELS or origin not in ("human", "vision") or not method.strip():
            raise ValueError("结果、来源或方法无效")
        with self.db:
            row = self.db.execute("SELECT video FROM runs WHERE source=? AND run=?", (source, run)).fetchone()
            if row is None:
                raise ValueError("未找到这一次打印记录")
            if origin == "vision" and not video:
                raise ValueError("视觉判断需要提供运行录像的 SHA-256")
            if (not row["video"] or self.released(source, run)) and label != "unknown" and not (
                origin == "human" and isinstance(evidence, dict)
                and evidence.get("confirmed_without_video") is True
            ):
                raise ValueError("此单没有录像，请亲自核对并确认反馈准确")
            if video and video != row["video"]:
                raise ValueError("证据与本次运行的录像不匹配")
            self.db.execute(
                """INSERT INTO observations(source,run,origin,method,label,video,evidence) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT DO NOTHING""",
                (source, run, origin, method, label, video, json.dumps(evidence, ensure_ascii=False)),
            )

    def dataset(self, include_vision=False):
        query = """
            SELECT r.source,r.run,p.package,p.plate,p.toolpath,p.features,o.label,o.origin,o.method,o.evidence
            FROM runs r JOIN archives a ON (a.source,a.archive)=(r.source,r.archive)
            JOIN plates p ON p.package=a.package AND p.plate=COALESCE(r.chosen_plate,
                (SELECT MIN(plate) FROM plates WHERE package=a.package HAVING COUNT(*)=1))
            JOIN observations o ON o.id=(SELECT id FROM observations
                WHERE source=r.source AND run=r.run AND (origin='human' OR
                    (? AND video=r.video AND substr(method,-length(r.state)-1)='/' || lower(r.state)))
                ORDER BY (origin='human') DESC,id DESC LIMIT 1)
            WHERE a.parse_error IS NULL AND o.label IN ('visible_failure','visibly_complete')
                AND r.state IN ('completed','failed','cancelled','aborted')
                AND (o.video IS NULL OR o.video=r.video)
                AND (r.video IS NOT NULL OR (o.origin='human' AND
                     json_type(o.evidence,'$.confirmed_without_video')='true'))
                AND NOT EXISTS (SELECT 1 FROM review_exclusions x
                                WHERE x.source=r.source AND x.run=r.run AND x.excluded=1)
        """
        rows = self.db.execute(query + " ORDER BY r.source,r.run", (int(include_vision),))
        for row in rows:
            features = json.loads(row["features"])
            if features.get("printer_model") != "Bambu Lab A1":
                continue
            failed = row["label"] == "visible_failure"
            entries = (issue_entries(json.loads(row["evidence"] or "null"), failed)
                       if row["origin"] == "human" else [])
            yield {
                "id": [row["source"], row["run"]], "package_sha256": row["package"],
                "plate": row["plate"], "group_gcode_sha256": row["toolpath"],
                "features": features, "target": int(failed), "issue_entries": entries,
                "label_origin": row["origin"], "label_method": row["method"],
            }

    def stats(self):
        counts = {}
        for name, query in {
            "indexed_packages": "SELECT COUNT(DISTINCT package) FROM plates",
            "indexed_plates": "SELECT COUNT(*) FROM plates",
            "runs": "SELECT COUNT(*) FROM runs",
            "runs_with_video": "SELECT COUNT(*) FROM runs r WHERE video IS NOT NULL AND NOT EXISTS (SELECT 1 FROM released_videos v WHERE (v.source,v.run,v.video)=(r.source,r.run,r.video))",
            "runs_with_indexed_package": """SELECT COUNT(*) FROM runs JOIN archives USING (source,archive)
                                             WHERE parse_error IS NULL""",
            "unreadable_archives": "SELECT COUNT(*) FROM archives WHERE parse_error IS NOT NULL",
            "vision_observations": "SELECT COUNT(*) FROM observations WHERE origin='vision'",
        }.items():
            counts[name] = self.db.execute(query).fetchone()[0]
        counts["eligible_reviewed_runs"] = sum(1 for _ in self.dataset())
        return counts


@contextmanager
def open_store(root):
    store = Store(root)
    try:
        yield store
    finally:
        store.db.close()
