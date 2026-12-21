"""Read-only Bambuddy print-log importer. Each log row denotes one print attempt."""
import json
import sys
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

READ_ERRORS = (ValueError, OSError, URLError, HTTPException)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base, token=None):
        self.base = base.rstrip("/")
        parts = urlsplit(self.base)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("需要 Bambuddy 服务根地址")
        self.headers = {"X-API-Key": token} if token else {}
        self.opener = build_opener(NoRedirect())

    def get(self, path):
        request = Request(f"{self.base}/api/v1/{path}", headers=self.headers)
        return self.opener.open(request, timeout=45)

    def json(self, path):
        with self.get(path) as response:
            return json.load(response)

    def blob(self, store, path):
        with self.get(path) as response:
            length = response.headers.get("Content-Length")
            return store.put(response, int(length) if length else None)


def sync_archive(store, client, source, archive_id, refresh):
    existing = store.db.execute("SELECT package,parse_error FROM archives WHERE source=? AND archive=?",
                                (source, archive_id)).fetchone()
    if existing and not refresh and store.object_path(existing["package"]).is_file():
        if existing["parse_error"]:
            raise ValueError(existing["parse_error"])
        return
    key = client.blob(store, f"archives/{archive_id}/download")
    error = None
    try:
        store.index_package(key)
    except ValueError as exc:
        error = str(exc)
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO archives VALUES(?,?,?,?)", (source, archive_id, key, error))
    if error:
        raise ValueError(error)


def sync_video(store, client, source, row, refresh):
    run, archive = row["id"], row.get("archive_id")
    ref = row.get("timelapse_path")
    if archive is None or not ref or (not refresh and store.released(source, run)):
        return
    current = store.db.execute("SELECT video,video_ref FROM runs WHERE source=? AND run=?",
                               (source, run)).fetchone()
    if current["video"] and current["video_ref"] == ref and not refresh and store.object_path(current["video"]).is_file():
        return
    if current["video_ref"] != ref:
        with store.db:
            store.db.execute("UPDATE runs SET video=NULL,video_ref=? WHERE source=? AND run=?", (ref, source, run))
    video = client.blob(store, f"archives/{archive}/runs/{run}/timelapse")
    with store.db:
        store.db.execute("DELETE FROM released_videos WHERE source=? AND run=? AND video=?", (source, run, video))
        store.db.execute("UPDATE runs SET video=?,video_ref=? WHERE source=? AND run=?", (video, ref, source, run))


def sync(store, client, source, printer_id, refresh=False):
    model = client.json(f"printers/{printer_id}").get("model")
    if str(model).strip().casefold() not in {"a1", "bambu lab a1"}:
        raise ValueError(f"指定打印机的型号为 {model!r}，需要 A1")
    with store.db:
        store.db.execute("INSERT OR IGNORE INTO sources VALUES(?,?)", (source, client.base))
        server = store.db.execute("SELECT server FROM sources WHERE name=?", (source,)).fetchone()[0]
        if client.base != server:
            raise ValueError("该来源名称已绑定另一个 Bambuddy 服务")
    offset = errors = 0
    seen_archives = set()
    while True:
        query = urlencode({"printer_id": printer_id, "offset": offset, "limit": 100})
        page = client.json("print-log/?" + query)
        items = page["items"]
        for row in items:
            if row.get("printer_id") != printer_id:
                raise ValueError("服务返回了其他打印机的日志")
            store.record_run(source, row)
            archive = row.get("archive_id")
            if archive is not None and archive not in seen_archives:
                try:
                    sync_archive(store, client, source, archive, refresh)
                except READ_ERRORS as exc:
                    errors += 1
                    print(f"archive {archive}: {exc}", file=sys.stderr)
                seen_archives.add(archive)
            try:
                sync_video(store, client, source, row, refresh)
            except READ_ERRORS as exc:
                errors += 1
                print(f"run {row['id']} video: {exc}", file=sys.stderr)
        offset += len(items)
        if not items or offset >= page["total"]:
            break
    return {"processed": offset, "attachment_errors": errors}
