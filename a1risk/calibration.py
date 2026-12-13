"""Local A1 calibration history, reconstructed without rewriting existing runs."""

import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

FILENAME = "auto_cali_for_user_param.gcode"


def recognized(state):
    """Only the built-in bare filename plus explicit zero layer counters qualify."""
    report = state.get("report")
    if not isinstance(report, dict) or state.get("package") or state.get("video"):
        return False
    names = [n for n in (state.get("confirmed_file"), report.get("gcode_file")) if n]
    return bool(names) and all(n == FILENAME for n in names) and all(
        type(report.get(k)) is int and report[k] == 0 for k in ("layer_num", "total_layer_num")
    )


def stamp(value):
    try:
        dt = datetime.fromisoformat(value)
        return int(dt.timestamp()) if dt.tzinfo else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _extract(state, source, run):
    if (not isinstance(state, dict) or state.get("source") != source
            or state.get("run") != run or not recognized(state)):
        return None
    report = state["report"]
    progress = report.get("mc_percent")
    return {
        "observed": stamp(state.get("observed_at")),
        "progress": progress if type(progress) is int and 0 <= progress <= 100 else None,
        "terminal": report.get("gcode_state") if report.get("gcode_state") in
                    ("FINISH", "FAILED", "IDLE", "PAUSE", "RUNNING") else None,
    }


@lru_cache(maxsize=1024)
def _archive(path, source, run, modified, size):
    # Cache only the few fields needed by the UI, never whole printer inventories.
    if size > 8 * 1024 * 1024 or path.is_symlink():
        return None
    return _extract(json.loads(path.read_text(encoding="utf-8")), source, run)


def identify(root, row, live=None):
    if (not row["source"].startswith("studio-") or type(row["run"]) is not int
            or row["video"] or row["toolpath"]
            or row["chosen_plate"] is not None or row["observation"] is not None):
        return None
    source, run = row["source"], row["run"]
    sample = _extract(live, source, run)
    if sample is None:
        path = Path(root) / f"实打_{run}.json"
        try:
            stat = path.stat()
            sample = _archive(path, source, run, stat.st_mtime_ns, stat.st_size)
        except (OSError, ValueError, RecursionError):
            return None
    if sample is None:
        return None
    start, end = stamp(row["started"]), stamp(row["ended"])
    observed = start or sample["observed"]
    if row["state"] == "printing":
        status = "校准中"
    elif row["state"] == "failed" or sample["terminal"] == "FAILED":
        status = "设备报错"
    elif row["state"] == "completed" and sample["terminal"] == "FINISH":
        status = "设备报完成"
    elif sample["terminal"] == "IDLE":
        status = "已回到空闲"
    else:
        status = "终态待核对"
    return {
        "source": source, "start": observed, "end": end, "partial": start is None,
        "progress": sample["progress"], "status": status,
        "finished": bool(end and status == "设备报完成"),
    }


def threshold(value):
    try:
        return max(0, min(9999, int(value)))
    except (ValueError, TypeError, OverflowError):
        return 0


def summary(events, rows, records, live, prefs, *, now=None):
    """Count only this device's finished jobs. Never infer success from 100% alone."""
    events.sort(key=lambda e: e["end"] or e["start"] or 0, reverse=True)
    source = live.get("source") or (events[0]["source"] if events else None)
    events = [e for e in events if e["source"] == source]
    last = next((e["end"] for e in events if e["finished"]), None)
    now = now if now is not None else int(datetime.now(timezone.utc).timestamp())
    days = max(0, (now - last) // 86400) if last else None
    jobs = []
    if last:
        for row, record in zip(rows, records):
            end = stamp(row["ended"])
            if (row["source"] == source and end and last < end <= now
                    and row["state"] in ("completed", "failed", "aborted", "cancelled")):
                jobs.append((end, record))
    jobs.sort(key=lambda item: item[0])
    reviewed = [r for _, r in jobs if r["origin"] == "human"
                and r["label"] in ("visible_failure", "visibly_complete")]
    limits = [threshold(prefs.get(key)) for key in ("calibration_days", "calibration_jobs")]
    due = bool(last and any(limit and count >= limit for count, limit in zip((days, len(jobs)), limits)))
    return {
        "history": [{k: v for k, v in e.items() if k != "source"} for e in events],
        "last": last, "days": days, "jobs": len(jobs), "limits": limits, "due": due,
        "first": jobs[0][1]["id"] if jobs else None,
        "reviewed": len(reviewed), "failures": sum(r["label"] == "visible_failure" for r in reviewed),
    }
