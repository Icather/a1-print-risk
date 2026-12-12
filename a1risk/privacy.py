"""Per-library recording policy shared by the tray, dashboard and background workers."""

import json
from pathlib import Path

PAUSE = "记录已关闭"
STOP = "停止设备采集"
SPOOL = "停止切片监听"


def paused(root):
    return (Path(root) / PAUSE).exists()


def pause(root):
    for name in (PAUSE, STOP, SPOOL):
        (root / name).touch()


def resume(store):
    # Never bridge a privacy gap using the old run, file list or status report.
    root = store.root
    if paused(root):
        path = root / "连续采集.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("stage") == "printing" and "source" in data and "run" in data:
                with store.db:
                    store.db.execute(
                        "UPDATE runs SET state='interrupted' WHERE source=? AND run=? AND state='printing'",
                        (data["source"], data["run"]),
                    )
            keep = {
                key: data[key]
                for key in ("host", "source", "folder", "studio_watch", "video_enabled", "cloud_label")
                if key in data
            }
            keep.update(stage="pairing", report={})
            temp = path.with_suffix(".resume")
            temp.write_text(json.dumps(keep), encoding="utf-8")
            temp.replace(path)
    for name in (STOP, SPOOL, PAUSE):
        (root / name).unlink(missing_ok=True)


def guard(root):
    if paused(root):
        raise InterruptedError("已关闭记录")
