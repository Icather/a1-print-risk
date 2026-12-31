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

from .local_printer import Storage, credentials, request_status, telemetry
from . import calibration, layer_stats, privacy, recording, recorder_recovery
from .store import open_store

ACTIVE = {"PREPARE", "RUNNING", "PAUSE", "SLICING"}
TERMINAL = {"FINISH": "completed", "FAILED": "failed"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SubscriptionRejected(PermissionError):
    """Only an explicit MQTT rejection requires a changed device credential."""


def save(path, state):
    tmp = path.with_suffix(".new")
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    for n in range(7):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError:
            if n == 6:
                raise
            time.sleep(.02 * 2**n)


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
        (folder,since,since * 1e9)).fetchall() if folder is not None else []
    if not rows and not state.get("allow_device_file"):
        return
    report = state["report"]
    names = {stem(report[k]) for k in ("subtask_name", "gcode_file") if report.get(k)}
    inventory = packages(ftp)
    named = [p for p in inventory if stem(p) in names]
    fresh = [p for p, size in inventory.items() if state["before_packages"].get(p) != size]
    candidates = named or (fresh if len(fresh) == 1 and not state.get("allow_device_file") else [])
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
    try:
        import av
    except ImportError:
        av = None
    if av is not None:
        with av.open(str(path)) as container:
            if not container.streams.video or not container.duration or container.duration <= 0:
                raise ValueError("录像缺少视频流或时长")
            if next(container.decode(video=0),None) is None:
                raise ValueError("录像无法解码")
            return container.duration / av.time_base
    proc = subprocess.run(["ffprobe","-v","error","-select_streams","v:0","-show_entries",
                           "stream=width:format=duration","-of","json",str(path)],
                          capture_output=True,timeout=60,check=True)
    info = json.loads(proc.stdout)
    if not info.get("streams") or float(info["format"]["duration"]) <= 0:
        raise ValueError("录像无法解码")
    return float(info["format"]["duration"])


def video_baseline(ftp, enabled):
    if not enabled:
        return None
    try:
        return ftp.timelapses()
    except (OSError, ftplib.Error, ValueError):
        return None


def live_baseline(host, code, ctx, video):
    try:
        with Storage(host, code, ctx) as ftp:
            files = packages(ftp)
            return files, video_baseline(ftp, video)
    except (OSError, ftplib.Error, ValueError):
        # A working status subscription is sufficient for manual feedback.
        return {}, None


def ready_for_review(state, elapsed, next_job=False):
    """End a live run with a usable slice, regardless of camera availability."""
    return bool(state.get("package") and (
        state.get("video") or state.get("before_video") is None
        or not state.get("video_enabled", True) or next_job or elapsed >= 120
    ))


def match_video(store, ftp, state):
    current = ftp.timelapses()
    fresh = {p:s for p,s in current.items() if p not in state["before_video"] and s > 0}
    if len(fresh) != 1 or fresh != state.get("pending_video"):
        state["pending_video"] = fresh
        return
    if store.released(state["source"], state["run"]):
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
    prior = store.db.execute("SELECT archive,chosen_plate FROM runs WHERE source=? AND run=?",
                             (s["source"],s["run"])).fetchone()
    if prior and prior["archive"] is not None and prior["archive"] < 0:
        with store.db:
            store.db.execute("UPDATE runs SET state=?,ended=? WHERE source=? AND run=?",
                             (s.get("outcome","printing"),s.get("ended"),s["source"],s["run"]))
        return
    store.record_run(s["source"], {"id":s["run"], "archive_id":s["run"] if s.get("package") else None,
        "plate_id":s.get("plate"), "status":s.get("outcome","printing"),
        "started_at":s["started"], "completed_at":s.get("ended")})


def close_live_run(root, state, reason=None):
    """Keep incomplete evidence with its original attempt and arm for the next one."""
    state["stage"] = "incomplete" if reason else "accepted"
    if reason:
        state["reason"] = reason
    save(root / f"实打_{state['run']}.json",state)
    return {"stage":"pairing","created":now(),"report":dict(state["report"]),
            "studio_watch":state.get("studio_watch",True),
            "video_enabled":state.get("video_enabled",True),
            "source":state["source"],"folder":state["folder"],"host":state["host"],"allow_device_file":True}


def monitor(args):
    folder = str(args.metadata.resolve())
    with open_store(args.data) as store:
        path = store.root / ("连续采集.json" if args.live else "首单验收.json")
        s = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "stage":"pairing", "created":now(), "report":{}, "folder":folder,"host":args.host}
        if args.live and s["host"] == args.host and (not args.studio_watch or not Path(s["folder"]).is_dir()):
            s["folder"] = folder
        if args.live:
            s["studio_watch"] = args.studio_watch
            s["video_enabled"] = not args.no_video
        if s["folder"] != folder or s["host"] != args.host:
            raise ValueError("验收记录属于另一任务，请使用独立的数据目录")
        if args.live and s["stage"] in ("ready","pairing"):
            s.update(stage="pairing",report={})
        save(path,s)
        import pywintypes
        while True:
            try:
                serial, code, ctx = credentials(args.host,args.ca)
                break
            except pywintypes.error as exc:
                if exc.winerror != 1168:
                    raise
                if args.live and (store.root / "停止设备采集").exists():
                    return
                time.sleep(2)
        source = "studio-" + hashlib.sha256(serial.encode()).hexdigest()[:12]
        if s.get("source",source) != source:
            raise ValueError("已配对设备发生变化")
        s["source"] = source
        s.pop("layer_status", None)
        if args.live:
            s["allow_device_file"] = True
        direct = args.live and not args.no_video
        q = recording.Reports() if direct else queue.Queue()
        camera = None
        client = telemetry(args.host,serial,code,ctx,q)
        if direct:
            q.refresh = lambda: request_status(client, serial)
        connected_since = time.monotonic()
        due = persist = 0
        try:
            while s["stage"] not in ("accepted","ambiguous"):
                if args.live and (store.root/"停止设备采集").exists():
                    save(path,s)
                    return
                try:
                    event = q.get(timeout=1)
                except queue.Empty:
                    event = {}
                if args.live and privacy.paused(store.root):
                    return
                if "connection" in event:
                    raise SubscriptionRejected("状态订阅失败，检查访问码和打印机的局域网权限")
                if event.get("_metrics_reset"):
                    s.pop("layer_status", None)
                    if camera:
                        camera.disconnect()
                    continue
                prior = dict(s["report"])
                s["report"].update(event)
                machine = s["report"].get("gcode_state")
                if args.live and s["stage"]=="collecting":
                    elapsed = time.time() - datetime.fromisoformat(s["ended"]).timestamp()
                    ready = ready_for_review(s, elapsed, machine in ACTIVE)
                    if ready or machine in ACTIVE or elapsed >= 120:
                        incoming = s["report"]
                        s["report"] = prior
                        s = close_live_run(store.root,s,None if ready else "缺少切片，可手动关联后复核")
                        s["report"] = incoming
                        due = 0
                if args.live and s["stage"]=="printing" and recording.changed_task(prior, event):
                    incoming = dict(event, gcode_state=machine)
                    s["report"] = prior
                    s["outcome"] = "interrupted"
                    if camera:
                        camera.finish(store,s)
                        camera = None
                    record(store,s)
                    s = close_live_run(store.root,s,"断线期间任务切换，上一单终态未知")
                    s["report"] = incoming
                    due = 0
                if s["stage"] == "ready" and machine in ACTIVE:
                    # Do not associate a previous job name from a partial status update.
                    if args.live:
                        for field in ("gcode_file","subtask_name","subtask_id","task_id",
                                      "gcode_start_time", *layer_stats.LIMITS):
                            if field not in event:
                                s["report"].pop(field,None)
                    s.update(stage="printing",run=time.time_ns()//1000000,started=now())
                    record(store,s)
                    due = 0
                if s["stage"] == "printing" and machine == "RUNNING" and s["report"].get("gcode_file"):
                    s["confirmed_file"] = s["report"]["gcode_file"]
                if s["stage"] == "printing":
                    layer_stats.observe(store, s, event)
                calibrating = args.live and calibration.recognized(s)
                if direct and not calibrating and s["stage"]=="printing" and machine in ACTIVE and q.consumed:
                    if camera is None:
                        camera = recording.Camera(store.root,q,args.host,ctx,code)
                    camera.start(s)
                    camera.update(s)
                if s["stage"] == "printing" and (machine in TERMINAL or (args.live and machine=="IDLE")):
                    if s.get("confirmed_file") and not s["report"].get("gcode_file"):
                        s["report"]["gcode_file"] = s["confirmed_file"]
                    s.update(stage="collecting",ended=now(),outcome=TERMINAL.get(machine,"interrupted"))
                    if camera:
                        camera.finish(store,s)
                        camera = None
                    elif direct and not calibrating and not s.get("video"):
                        try:
                            recording.archive(store,s)
                        except Exception as exc:
                            s["camera_status"] = "直连录像未归档 · " + type(exc).__name__
                    record(store,s)
                    due = 0
                    if calibrating:
                        s = close_live_run(store.root, s)
                        persist = 0
                if s["stage"] == "collecting" and machine in ACTIVE:
                    s.update(stage="ambiguous",reason="前一单归档尚未完成，设备已开始另一单")
                if time.monotonic() >= due:
                    due = time.monotonic()+30
                    try:
                        if s["stage"] == "pairing" and machine in {"IDLE","FINISH","FAILED"}:
                            if args.live:
                                files, videos = live_baseline(args.host,code,ctx,not args.no_video)
                            else:
                                with Storage(args.host,code,ctx) as ftp:
                                    files = packages(ftp)
                                    videos = ftp.timelapses()
                            s.update(stage="ready",before_video=videos,before_packages=files,ready_at=now())
                        elif s["stage"] == "pairing" and machine in ACTIVE:
                            if not args.live:
                                raise ValueError("设备已有任务运行，无法取得本单开打前的录像清单")
                            s.update(stage="printing",run=time.time_ns()//1000000,started=None,
                                observed_at=now(),baseline_phase="during_print",before_video=None,
                                before_packages={},allow_device_file=True)
                            if calibrating:
                                s["confirmed_file"] = calibration.FILENAME
                            record(store,s)
                            layer_stats.observe(store, s, event)
                            if direct and not calibrating:
                                camera = recording.Camera(store.root,q,args.host,ctx,code)
                                camera.start(s)
                            if not calibrating:
                                _, s["before_video"] = live_baseline(args.host,code,ctx,not args.no_video)
                            due = 0
                        elif s["stage"] == "pairing" and not machine and time.monotonic()-connected_since > 30:
                            raise TimeoutError("已订阅但尚未读到打印机状态，请检查局域网访问权限")
                        elif not calibrating and s["stage"] in ("printing","collecting") and (not s.get("package") or s["stage"]=="collecting"):
                            with Storage(args.host,code,ctx) as ftp:
                                if not s.get("package") and (not args.live or s.get("confirmed_file")):
                                    match_package(store,ftp,s,folder if not args.live or args.studio_watch else None)
                                    record(store,s)
                                if (s["stage"]=="collecting" and not s.get("video") and not args.no_video
                                        and s.get("before_video") is not None):
                                    match_video(store,ftp,s)
                            if (s.get("video") and s.get("package")) or (
                                    args.live and s["stage"]=="collecting" and ready_for_review(s,0)):
                                s["stage"]="accepted"
                                if args.live:
                                    s = close_live_run(store.root,s)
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
            if camera:
                camera.close()
            client.disconnect()
            client.loop_stop()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--host",required=True)
    parser.add_argument("--ca",required=True,type=Path)
    parser.add_argument("--metadata",required=True,type=Path)
    parser.add_argument("--data",default="运行数据")
    parser.add_argument("--live",action="store_true",help="接手正在进行的打印，归档后继续采集")
    parser.add_argument("--studio-watch", action="store_true", help="同时监听 Studio 本机切片")
    parser.add_argument("--no-video", action="store_true", help="仅记录状态和切片，不访问延时录像")
    args = parser.parse_args()
    if args.no_video and not args.live:
        parser.error("首单录像验收不可关闭录像，请改用 --live")
    if args.live and privacy.paused(args.data):
        return
    if args.live and os.name=="nt":
        import msvcrt
        root = Path(args.data)
        root.mkdir(parents=True,exist_ok=True)
        lock = (root/"设备采集.lock").open("a+b")
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            parser.error("此样本库已有采集服务")
        if privacy.paused(root):
            return
    if args.live and args.studio_watch:
        import threading
        from .studio_capture import run
        def watch():
            with open_store(args.data) as store:
                run(store,args.metadata.resolve(),live=True)
        threading.Thread(target=recorder_recovery.retry_storage,
                         args=(Path(args.data), watch, privacy.SPOOL), daemon=True).start()
    while True:
        if args.live and (Path(args.data)/"停止设备采集").exists():
            break
        try:
            if args.live:
                recorder_recovery.retry_storage(Path(args.data), lambda: monitor(args), privacy.STOP)
            else:
                monitor(args)
            break
        except (OSError, ftplib.Error) as exc:
            status = Path(args.data) / ("连续采集.json" if args.live else "首单验收.json")
            try:
                state = json.loads(status.read_text(encoding="utf-8"))
                state["last_error"] = str(exc)[:240]
                save(status,state)
            except OSError:
                # A temporarily locked state file cannot report its own lock.
                pass
            if isinstance(exc, SubscriptionRejected):
                # Only try a rejected login again once the owner changes the credential.
                import win32cred
                from .pair import target
                def revised():
                    return win32cred.CredRead(target(args.host),win32cred.CRED_TYPE_GENERIC)["LastWritten"]
                last_write = revised()
                while last_write == revised():
                    if args.live and (Path(args.data) / "停止设备采集").exists():
                        return
                    time.sleep(3)
            else:
                for _ in range(30):
                    if args.live and (Path(args.data) / "停止设备采集").exists():
                        return
                    time.sleep(1)


if __name__ == "__main__":
    main()
