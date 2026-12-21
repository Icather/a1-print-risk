"""Loopback-only contribution console. The local session token never goes to the receiver."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import desktop, privacy, recording
from . import calibration
from .annotations import FRAME_PCT, custom_issue, validate_annotation, validate_model
from .baseline import evaluate, reference_groups
from .contributions import (
    FINISHED,
    MAX_BYTES,
    REASONS,
    author,
    candidate,
    canonical,
    exclude,
    init,
    local_rows,
    prepare,
    receive,
    received_rows,
    review_group,
    utc,
)
from .receiver import deliver, endpoint, export_received
from .store import LABELS, open_store
from .vision import Ollama, analyze

WEB = Path(__file__).parent / "web"
delivery_lock = threading.RLock()


def settings(store):
    return dict(store.db.execute("SELECT name,value FROM preferences"))


def configure(store, **values):
    with store.db:
        store.db.executemany("INSERT OR REPLACE INTO preferences VALUES(?,?)", values.items())


def rid(row):
    return hashlib.sha256(canonical([row["source"], row["run"]])).hexdigest()[:24]


def public_row(row):
    released = bool(row["released"]) if "released" in row.keys() else False
    payload, status = candidate(row)
    raw = json.loads(row["features"] or "{}")
    evidence = json.loads(row["evidence"] or "null")
    reason = evidence.get("reason") if isinstance(evidence, dict) else None
    current = isinstance(evidence, dict) and (
        not row["reviewed_video"] or row["reviewed_video"] == row["video"]
    )
    return {
        "id": rid(row),
        "day": row["ended"] or row["started"],
        "plate": row["plate"],
        "state": row["state"],
        "layers": raw.get("layer_count"),
        "grams": raw.get("estimated_grams"),
        "duration": raw.get("estimated_seconds"),
        "material": raw.get("plate_filaments") or raw.get("filament_type"),
        "video": bool(row["video"]) and not released,
        "video_released": released,
        "confirmed_without_video": bool(
            (not row["video"] or released) and current and evidence.get("confirmed_without_video") is True
        ),
        "has_slice": bool(row["toolpath"]),
        "status": status,
        "label": row["label"],
        "origin": row["origin"],
        "reason": reason if reason in REASONS else None,
        "annotation": evidence.get("annotation") if current else None,
        "custom_issue": evidence.get("custom_issue") if current else None,
        "onset_frame": evidence.get("onset_frame") if current else None,
        "model_strokes": len((evidence.get("model_marks") or {}).get("strokes", [])) if current else 0,
        "share_annotation": bool(current and evidence.get("share_annotation")),
        "excluded": bool(row["excluded"]),
        "usable": bool(payload),
        "review_group": review_group(row, payload),
        "rev": row["rev"] or 0,
        "observation": row["observation"],
        "version": hashlib.sha256(
            canonical([row["toolpath"], row["video"], row["observation"], row["state"], released])
        ).hexdigest(),
    }


def submit(store, url, bundle):
    receipt = deliver(store, url, bundle)
    configure(store, last_sync=utc(), sync_error="")
    return receipt


def automatic(root):
    while True:
        time.sleep(60)
        if privacy.paused(root):
            continue
        try:
            with delivery_lock, open_store(root) as store:
                prefs = settings(store)
                url = prefs.get("auto")
                if url:
                    batch = prepare(store, prefs.get("vision") == "yes", url)
                    if batch and not privacy.paused(root):
                        submit(store, url, batch)
        except Exception as exc:
            with open_store(root) as store:
                configure(store, sync_error=f"上次同步失败，稍后自动重试。{type(exc).__name__}")


def automatic_vision(root):
    while True:
        time.sleep(60)
        if privacy.paused(root):
            continue
        try:
            with open_store(root) as store:
                model = settings(store).get("model")
                if not model:
                    continue
                detector = Ollama(model)
                sources = store.db.execute(
                    "SELECT DISTINCT source FROM runs WHERE video IS NOT NULL"
                ).fetchall()
                errors = 0
                for (source,) in sources:
                    if privacy.paused(root):
                        break
                    errors += analyze(store, source, detector)["vision_errors"]
                configure(store, vision_error=f"{errors} 条录像分析失败" if errors else "")
        except Exception as exc:
            with open_store(root) as store:
                configure(store, vision_error=f"本机视觉分析暂不可用。{type(exc).__name__}")


def capture_status(root, live, rec, *, pixels=False):
    """Preview is transient and never counts as an archived recording or review evidence."""
    if rec.get("paused") or privacy.paused(root) or (root / "停止设备采集").exists():
        return {"text": "记录已关闭 · 未归档"}
    if not rec.get("running"):
        return {"text": "采集器未运行 · 本盘尚未归档"}
    if rec.get("cloud"):
        return {"text": "云端连接仅记录打印状态，不采集录像"}
    if not rec.get("video_enabled", True) or (root / "停止本盘跟拍").exists():
        return {"text": "本盘未开启跟拍" if not rec.get("video_enabled", True) else "本盘跟拍已停止"}
    finalizing = live["stage"] == "collecting"
    frame = recording.latest_preview(root, live, pixels=pixels) or {}
    count = frame.get("count", rec.get("camera_frames") or 0)
    if count:
        rec["camera_frames"] = count
    status = rec.get("camera_status") or ""
    if finalizing:
        status = "正在归档录像"
    elif live.get("report", {}).get("gcode_state") == "PAUSE":
        status = "打印已暂停 · 恢复后自动续录"
    elif status == "等待本盘新鲜层号":
        status = "等待层号更新" if count else "等待首个有效层号"
    elif status in ("", "直连抽帧中", "等待打印"):
        status = "正在跟拍" if count else "等待首帧"
    text = f"{status} · 已保留 {count} 帧" if count else status
    if frame:
        text += f" · 最近画面 第 {frame['layer']} 层 {frame['time'][11:19]}"
    if not finalizing and (count or status in ("等待首帧", "等待首个有效层号", "正在连接相机")):
        text += " · 归档后可回放"
    return dict(frame, text=text, finalizing=finalizing)


def api(store, action, data, *, desktop_preview=False):
    if action == "summary":
        prefs = settings(store)
        live = desktop.state(store.root)
        info = desktop.discover(store.root, live=live)
        calibrations = []
        rows = local_rows(store, calibrations=calibrations, live=live)
        records = [public_row(r) for r in rows]
        if live.get("stage") in ("printing", "collecting") and live.get("source") and live.get("run"):
            if desktop_preview and info.get("running") and not info.get("paused") and live["stage"] == "printing":
                last = store.db.execute(
                    """SELECT layer,speed_pct,received_ms FROM layer_events
                       WHERE source=? AND run=? ORDER BY id DESC LIMIT 1""",
                    (live["source"], live["run"]),
                ).fetchone()
                if last and 0 <= time.time_ns() // 1000000 - last["received_ms"] < 45000:
                    info.update(layer=last["layer"], speed_pct=last["speed_pct"])
            active = next((r for r in records if r["id"] == rid(live)), None)
            if active and info.get("running") and not info.get("paused") and info.get("progress_text"):
                active["print_progress"] = info["progress_text"]
            if active and not active["video"]:
                active["capture"] = capture_status(store.root, live, info, pixels=desktop_preview)
        return {
            "records": records,
            "calibration": calibration.summary(calibrations, rows, records, live, prefs),
            "recorder": info,
            "key": author(store),
            "auto": prefs.get("auto", ""),
            "vision": prefs.get("vision") == "yes",
            "last_sync": prefs.get("last_sync"),
            "error": prefs.get("sync_error") or prefs.get("vision_error"),
            "model": prefs.get("model", ""),
            "received": sum(1 for _ in received_rows(store)),
        }
    if action == "connect":
        return desktop.start(
            store.root, data["host"], data.get("code", ""), video=data.get("video", True) is True
        )
    if action == "stop":
        privacy.pause(store.root)
        return {"stopping": True}
    if action == "import":
        return receive(store, data["bundle"], trusted_file=True)
    if action == "pool":
        rows = list(received_rows(store))
        active = store.db.execute("SELECT COUNT(*) FROM inbox WHERE payload IS NOT NULL").fetchone()[0]
        reviewed = store.db.execute("""SELECT COUNT(*) FROM inbox WHERE payload IS NOT NULL
            AND json_extract(payload,'$.origin')='human'""").fetchone()[0]
        return {
            "active": active,
            "reviewed": len(rows),
            "failures": sum(r["target"] for r in rows),
            "held": reviewed - len(rows),
            "vision": active - reviewed,
            "metrics": evaluate(reference_groups(rows)),
        }
    if action == "export-pool":
        return export_received(store, data.get("vision") is True)
    if action == "auto":
        model = data.get("model", "").strip()
        if model and model != settings(store).get("model"):
            if "cloud" in model.lower():
                raise ValueError("请选择本地视觉模型")
            Ollama(model)
        with delivery_lock:
            url = endpoint(data["url"]) if data.get("enabled") is True else ""
            configure(
                store,
                auto=url,
                model=model,
                vision="yes" if data.get("vision") is True else "no",
                sync_error="",
                vision_error="",
            )
            return {"auto": url}
    if action in ("preview", "send", "download"):
        with delivery_lock:
            url = endpoint(data["url"]) if data.get("url") else None
            only = None
            if data.get("ids") is not None:
                ids = set(data["ids"])
                only = {(r["source"], r["run"]) for r in local_rows(store) if rid(r) in ids}
            bundle = prepare(store, data.get("vision") is True, url, only)
            if action == "preview":
                return {"bundle": bundle}
            if not bundle or not secrets.compare_digest(bundle["signature"], data.get("signature", "")):
                raise ValueError("样本已变更，请重新预览并确认")
            if action == "download":
                return {"bundle": bundle}
            if not url:
                raise ValueError("请指定接收端")
            return submit(store, url, bundle)
    if action in ("frames", "review", "exclude"):
        row = next((r for r in local_rows(store) if rid(r) == data.get("id")), None)
        if row is None:
            raise ValueError("记录已变化，请刷新列表")
        if action == "frames":
            if not row["video"] or row["released"]:
                return {"frames": []}
            path = store.object_path(row["video"])
            frames = [
                (pct, base64.b64encode(jpeg).decode("ascii"))
                for pct, (_, jpeg) in zip(FRAME_PCT, desktop.sample_video(path))
                if jpeg
            ]
            return {"frames": [data for _, data in frames], "positions": [pct for pct, _ in frames]}
        with delivery_lock:
            if data.get("version") != public_row(row)["version"]:
                raise ValueError("该记录已更新，请刷新后重试")
            if action == "exclude":
                exclude(store, row["source"], row["run"], data["value"] is True)
            else:
                if row["state"] not in FINISHED:
                    raise ValueError("打印终态尚未确认")
                label = data["label"]
                reason = data.get("reason")
                if label not in LABELS or (
                    reason and (reason not in REASONS or label != "visible_failure")
                ):
                    raise ValueError("判定结果或原因无效")
                evidence = {"reason": reason}
                if data.get("custom_issue") is not None:
                    if data.get("annotation") is None:
                        raise ValueError("手动输入的问题类型需要随标注保存")
                    evidence["custom_issue"] = custom_issue(data["custom_issue"])
                if (not row["video"] or row["released"]) and label != "unknown":
                    if data.get("confirmed_without_video") is not True:
                        raise ValueError("此单没有录像，请亲自核对并确认反馈准确")
                    evidence["confirmed_without_video"] = True
                if data.get("annotation") is not None:
                    if label == "unknown":
                        raise ValueError("无法判断时请先清除标注")
                    from .timelapse import playback_map
                    if row["released"]:
                        prior = public_row(row)["annotation"] or {}
                        if data["annotation"].get("regions") != prior.get("regions", []):
                            raise ValueError("录像已清理，不能修改原画面笔迹")
                    frames = playback_map(store, row)[0] if row["video"] else []
                    note = validate_annotation(
                        data["annotation"], public_row(row)["layers"], bool(row["video"]),
                        frame_count=len(frames)
                    )
                    onset = data.get("onset_frame")
                    if onset is not None:
                        if (type(onset) is not int or not 0 <= onset < len(frames)
                                or not note["layer"] or frames[onset]["layer"] != note["layer"]):
                            raise ValueError("首次出现画面与层号不一致，请重新定位。")
                        evidence["onset_frame"] = onset
                        if frames[onset].get("basis") in ("gcode", "ipcam"):
                            evidence["onset_basis"] = frames[onset]["basis"]
                    if "custom_issue" in evidence and "other" not in note["issues"]:
                        raise ValueError("手动输入的问题类型应归入其他")
                    evidence["annotation"] = note
                    if data.get("model_marks") is not None:
                        marks = validate_model(data["model_marks"])
                        if not store.object_path(marks["ref"]["blob"]).is_file():
                            raise ValueError("标注所用模型已丢失，请重新选择")
                        evidence["model_marks"] = marks
                    elif "model_marks" not in data and public_row(row)["model_strokes"]:
                        evidence["model_marks"] = json.loads(row["evidence"])["model_marks"]
                    evidence["share_annotation"] = data.get("share_annotation") is True
                    evidence["reason"] = (
                        (note["issues"] or ["other"])[0] if label == "visible_failure" else None
                    )
                store.observe(
                    row["source"], row["run"], "human", "review-v2", label, row["video"], evidence
                )
            return {"saved": True}
    raise ValueError("未知操作")


class Dashboard(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, content, mime="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        assets = {
            "/": ("index.html", "text/html"),
            "/app.js": ("app.js", "text/javascript"),
            "/app.js?v=0.6.0": ("app.js", "text/javascript"),
            "/app.js?v=0.8.3": ("app.js", "text/javascript"),
            "/app.js?v=0.8.7": ("app.js", "text/javascript"),
            "/app.js?v=0.8.9": ("app.js", "text/javascript"),
            "/app.js?v=0.9.2": ("app.js", "text/javascript"),
            "/app.css": ("app.css", "text/css"),
        }
        if self.path not in assets or self.headers.get("Host") != self.server.hostport:
            return self.send_error(404)
        name, mime = assets[self.path]
        self.reply((WEB / name).read_bytes(), mime)

    def do_POST(self):
        if (
            self.headers.get("Host") != self.server.hostport
            or self.headers.get("Origin") != "http://" + self.server.hostport
            or self.headers.get_content_type() != "application/json"
            or not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), self.server.auth
            )
        ):
            return self.send_error(403)
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BYTES + 4096:
                raise ValueError("请求大小超限")
            data = json.loads(self.rfile.read(length))
            if self.path == "/api/quit":
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                response = {"stopped": True}
            else:
                with open_store(self.server.root) as store:
                    response = api(store, self.path.removeprefix("/api/"), data)
            self.reply(canonical(response))
        except ValueError as exc:
            self.reply(canonical({"error": str(exc)[:240]}), status=400)
        except Exception as exc:
            self.reply(
                canonical({"error": f"操作失败，请核对连接、数据目录或文件。{type(exc).__name__}"}),
                status=400,
            )


def serve(root, port=0):
    with open_store(root) as store:
        init(store)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Dashboard)
    httpd.root = root
    httpd.hostport = f"127.0.0.1:{httpd.server_port}"
    token = secrets.token_hex(32)
    httpd.auth = ("Bearer " + token).encode()
    httpd.url = f"http://{httpd.hostport}/#{token}"
    return httpd


def main():
    app = argparse.ArgumentParser(description="a1炸单检测套件")
    default = Path("运行数据")
    if getattr(sys, "frozen", False):
        default = Path(os.environ["LOCALAPPDATA"]) / "A1打印风险预测" / "运行数据"
    app.add_argument("--data", type=Path, default=default)
    app.add_argument("--port", type=int, default=0)
    app.add_argument("--no-browser", action="store_true")
    args = app.parse_args()
    root = args.data.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and not args.no_browser:
        import msvcrt

        lock = (root / "贡献中心.lock").open("a+b")
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            (root / "显示贡献中心").touch()
            return
    with serve(root, args.port) as server:
        if args.no_browser:
            print(server.url, flush=True)
        else:
            webbrowser.open(server.url)

            def reopen():
                signal = root / "显示贡献中心"
                while True:
                    time.sleep(1)
                    if signal.exists():
                        signal.unlink(missing_ok=True)
                        webbrowser.open(server.url)

            threading.Thread(target=reopen, daemon=True).start()
        threading.Thread(target=automatic, args=(root,), daemon=True).start()
        threading.Thread(target=automatic_vision, args=(root,), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
