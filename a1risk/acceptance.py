"""Follow one Studio job from an idle printer to a verified slice and timelapse."""
import argparse
import ftplib
import hashlib
import json
import os
import posixpath
import queue
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .local_printer import Storage, credentials, telemetry
from .store import open_store

ACTIVE = {"PREPARE", "RUNNING", "PAUSE", "SLICING"}
TERMINAL = {"FINISH": "completed", "FAILED": "failed"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save(path, state):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def packages(ftp):
    result = {}
    for directory in ("/", "/cache", "/sdcard/cache"):
        try:
            files = ftp.listing(directory)
        except ftplib.error_perm as e:
            if not str(e).startswith("550"):
                raise
            continue
        for name, size in files.items():
            if name.lower().endswith(".3mf") and size:
                result[posixpath.join(directory, name)] = size
    return result


def stem(value):
    return re.sub(r"(?i)(\.gcode)?\.3mf$|\.gcode$", "", posixpath.basename(value)).casefold()


def match_package(store, ftp, state, folder):
    since = datetime.fromisoformat(state["ready_at"]).timestamp() if state.get("ready_at") else float("inf")
    rows = store.db.execute("""SELECT DISTINCT s.package,p.plate,p.toolpath FROM studio_packages s
        JOIN plates p ON p.package=s.package WHERE folder=? OR (s.captured>=? AND s.modified>=?)""",
        (folder,since,since * 1e9)).fetchall()
    if not rows and not state.get("allow_device_file"):
        return
    report = state["report"]
    names = {stem(report[k]) for k in ("subtask_name", "gcode_file") if report.get(k)}
    inventory = packages(ftp)
    named = [p for p in inventory if stem(p) in names]
    fresh = [p for p, size in inventory.items() if state["before_packages"].get(p) != size]
    candidates = named or (fresh if len(fresh) == 1 else [])
    matched = set()
    for path in candidates:
        if inventory[path] <= 0:
            continue
        identity = [path, inventory[path]]
        if identity not in state.get("checked", []):
            key = ftp.blob(store, path, inventory[path])
            plates = store.index_package(key)
            state.setdefault("remote", {})[path] = {str(n): p["gcode_sha256"] for n,p in plates.items()}
            state.setdefault("remote_packages", {})[path] = key
            state.setdefault("checked", []).append(identity)
        remote = state["remote"][path]
        if (state.get("allow_device_file") and len(named)==1 and path==named[0]
                and posixpath.basename(path)==posixpath.basename(report.get("gcode_file",""))
                and len(remote)==1 and path in state.get("remote_packages",{})):
            n, toolpath = next(iter(remote.items()))
            matched.add((state["remote_packages"][path], int(n), toolpath))
            state["package_origin"] = "printer_reported_file"
            continue
        for row in rows:
            plate = str(row["plate"])
            reported = re.search(r"plate_(\d+)\.gcode$", str(report.get("gcode_file", "")), re.I)
            if reported and reported[1] != plate:
                continue
            if len(remote) > 1 and not reported:
                continue
            if remote.get(plate) == row["toolpath"]:
                matched.add((row["package"], row["plate"], row["toolpath"]))
    if len(matched) == 1:
        state["package"], state["plate"], state["toolpath"] = matched.pop()
        with store.db:
            store.db.execute("INSERT OR REPLACE INTO archives VALUES(?,?,?,NULL)",
                             (state["source"],state["run"],state["package"]))


def video_duration(path):
    proc = subprocess.run(["ffprobe","-v","error","-select_streams","v:0","-show_entries",
                           "stream=width:format=duration","-of","json",str(path)],
                          capture_output=True,timeout=60,check=True)
    info = json.loads(proc.stdout)
    if not info.get("streams") or float(info["format"]["duration"]) <= 0:
        raise ValueError("录像无法解码")
    return float(info["format"]["duration"])


def match_video(store, ftp, state):
    current = ftp.timelapses()
    fresh = {p:s for p,s in current.items() if p not in state["before_video"] and s > 0}
    if len(fresh) != 1 or fresh != state.get("pending_video"):
        state["pending_video"] = fresh
        return
    path, size = next(iter(fresh.items()))
    digest = ftp.blob(store, path, size)
    if ftp.timelapses().get(path) != size:
        return
    duration = video_duration(store.object_path(digest))
    with store.db:
        store.db.execute("UPDATE runs SET video=?,video_ref=? WHERE source=? AND run=?",
                         (digest,path,state["source"],state["run"]))
    state.update(video=digest, video_seconds=duration)


def record(store, s):
    store.record_run(s["source"], {"id":s["run"], "archive_id":s["run"] if s.get("package") else None,
        "plate_id":s.get("plate"), "status":s.get("outcome","printing"),
        "started_at":s["started"], "completed_at":s.get("ended")})


def monitor(args):
    folder = str(args.metadata.resolve())
    with open_store(args.data) as store:
        path = store.root / ("连续采集.json" if args.live else "首单验收.json")
        s = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "stage":"pairing", "created":now(), "report":{}, "folder":folder,"host":args.host}
        if s["folder"] != folder or s["host"] != args.host:
            raise ValueError("验收记录属于另一任务，请使用独立的数据目录")
        save(path,s)
        import pywintypes
        while True:
            try:
                serial, code, ctx = credentials(args.host,args.ca)
                break
            except pywintypes.error as exc:
                if exc.winerror != 1168:
                    raise
                time.sleep(2)
        source = "studio-" + hashlib.sha256(serial.encode()).hexdigest()[:12]
        if s.get("source",source) != source:
            raise ValueError("已配对设备发生变化")
        s["source"] = source
        q = queue.Queue()
        client = telemetry(args.host,serial,code,ctx,q)
        connected_since = time.monotonic()
        due = persist = 0
        try:
            while s["stage"] not in ("accepted","ambiguous"):
                try:
                    event = q.get(timeout=1)
                except queue.Empty:
                    event = {}
                if "connection" in event:
                    raise PermissionError("状态订阅失败，检查访问码和打印机的局域网权限")
                s["report"].update(event)
                machine = s["report"].get("gcode_state")
                if s["stage"] == "ready" and machine in ACTIVE:
                    s.update(stage="printing",run=time.time_ns()//1000000,started=now())
                    record(store,s)
                    due = 0
                if s["stage"] == "printing" and machine in TERMINAL:
                    s.update(stage="collecting",ended=now(),outcome=TERMINAL[machine])
                    record(store,s)
                    due = 0
                if s["stage"] == "collecting" and machine in ACTIVE:
                    s.update(stage="ambiguous",reason="前一单归档尚未完成，设备已开始另一单")
                if time.monotonic() >= due:
                    due = time.monotonic()+30
                    try:
                        if s["stage"] == "pairing" and machine in {"IDLE","FINISH","FAILED"}:
                            with Storage(args.host,code,ctx) as ftp:
                                videos = ftp.timelapses()
                                files = packages(ftp)
                            s.update(stage="ready",before_video=videos,before_packages=files,ready_at=now())
                        elif s["stage"] == "pairing" and machine in ACTIVE:
                            if not args.live:
                                raise ValueError("设备已有任务运行，无法取得本单开打前的录像清单")
                            with Storage(args.host,code,ctx) as ftp:
                                videos = ftp.timelapses()
                            s.update(stage="printing",run=time.time_ns()//1000000,started=None,
                                observed_at=now(),baseline_phase="during_print",before_video=videos,
                                before_packages={},allow_device_file=True)
                            record(store,s)
                            due = 0
                        elif s["stage"] == "pairing" and not machine and time.monotonic()-connected_since > 30:
                            raise TimeoutError("已订阅但尚未读到打印机状态，请检查局域网访问权限")
                        elif s["stage"] in ("printing","collecting") and (not s.get("package") or s["stage"]=="collecting"):
                            with Storage(args.host,code,ctx) as ftp:
                                if not s.get("package"):
                                    match_package(store,ftp,s,folder)
                                    record(store,s)
                                if s["stage"]=="collecting" and not s.get("video"):
                                    match_video(store,ftp,s)
                            if s.get("video") and s.get("package"):
                                s["stage"]="accepted"
                                if args.live:
                                    save(store.root / f"实打_{s['run']}.json",s)
                                    s = {"stage":"pairing","created":now(),"report":dict(s["report"]),
                                         "source":source,"folder":folder,"host":args.host,"allow_device_file":True}
                                    due = 0
                        s.pop("last_error",None)
                    except (OSError, ftplib.Error, ValueError, subprocess.SubprocessError) as exc:
                        s["last_error"] = str(exc)[:240]
                    persist = 0
                if time.monotonic() >= persist:
                    save(path,s)
                    persist=time.monotonic()+2
            save(path,s)
        finally:
            client.disconnect()
            client.loop_stop()


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--host",required=True)
    parser.add_argument("--ca",required=True,type=Path)
    parser.add_argument("--metadata",required=True,type=Path)
    parser.add_argument("--data",default="运行数据")
    parser.add_argument("--live",action="store_true",help="接手正在进行的打印，归档后继续采集")
    args = parser.parse_args()
    while True:
        try:
            monitor(args)
            break
        except (OSError, ftplib.Error) as exc:
            status = Path(args.data) / ("连续采集.json" if args.live else "首单验收.json")
            state = json.loads(status.read_text(encoding="utf-8"))
            state["last_error"] = str(exc)[:240]
            save(status,state)
            if isinstance(exc, PermissionError):
                # Only try a rejected login again once the owner changes the credential.
                import win32cred
                from .pair import target
                def revised():
                    return win32cred.CredRead(target(args.host),win32cred.CRED_TYPE_GENERIC)["LastWritten"]
                last_write = revised()
                while last_write == revised():
                    time.sleep(3)
            else:
                time.sleep(30)
