"""Loopback interface for managing the local print library."""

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

from . import desktop, privacy, recording, recorder_recovery
from . import calibration
from .annotations import FRAME_PCT, annotation_summary, issue_entries, review_annotation, single_reason, validate_model
from .contributions import (
    FINISHED,
    REASONS,
    candidate,
    canonical,
    exclude,
    init,
    local_rows,
    review_group,
    receipt_index,
    rid,
)
from .store import LABELS, open_store
from .vision import Ollama, analyze

WEB = Path(__file__).parent / "web"
MAX_REQUEST_BYTES = 2 * 1024 * 1024 + 4096
POST_ACTIONS = {"summary", "connect", "stop", "vision-settings", "frames", "review", "exclude", "quit"}
review_lock = threading.Lock()


def settings(store):
    return dict(store.db.execute("SELECT name,value FROM preferences"))


def configure(store, **values):
    with store.db:
        store.db.executemany("INSERT OR REPLACE INTO preferences VALUES(?,?)", values.items())


def public_row(row, receipts=None):
    record = rid(row)
    submitted = (receipts or {}).get(record, {})
    names = {"training": "训练表", "originals": "原件", "public": "历史公开数据"}
    history = "、".join(names[k] + (f" #{v}" if v else "") for k, v in submitted.items())
    released = bool(row["released"]) if "released" in row.keys() else False
    payload, status = candidate(row)
    group = review_group(row, payload)
    raw = json.loads(row["features"] or "{}")
    evidence = json.loads(row["evidence"] or "null")
    current = isinstance(evidence, dict) and (
        not row["reviewed_video"] or row["reviewed_video"] == row["video"]
    )
    note = evidence.get("annotation") if current else None
    grouped = note and note.get("entries")
    if grouped:
        # Recompute v0.17.0 summaries in memory, leaving the original evidence intact.
        note = {**annotation_summary(grouped), "entries": grouped}
    reason = None
    if current and row["label"] == "visible_failure":
        reason = single_reason(issue_entries(evidence, True))
    return {
        "id": record,
        "day": row["ended"] or row["started"],
        "plate": row["plate"],
        "chosen_plate": row["chosen_plate"] if "chosen_plate" in row.keys() else None,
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
        "reason": reason,
        "annotation": note,
        "custom_issue": evidence.get("custom_issue") if current and not grouped else None,
        "onset_frame": evidence.get("onset_frame") if current and not grouped else None,
        "model_strokes": len((evidence.get("model_marks") or {}).get("strokes", [])) if current else 0,
        "excluded": bool(row["excluded"]),
        "usable": bool(payload),
        "contribution": history,
        "review_group": "contributed" if history and group == "ready" else group,
        "observation": row["observation"],
        "version": hashlib.sha256(
            canonical([row["toolpath"], row["video"], row["observation"], row["state"], released])
        ).hexdigest(),
    }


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
        return {"text": "采集器未运行 · 无法确认这盘的当前状态"}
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
        receipts = receipt_index(store.db)
        records = [public_row(r, receipts) for r in rows]
        if desktop_preview:
            info["storage_warning"] = recorder_recovery.storage_warning(store.root)
            if not info["running"]:
                info["stopped_reason"] = recorder_recovery.stopped_reason(store.root, info)
        current = None
        if live.get("stage") in ("printing", "collecting") and live.get("source") and live.get("run"):
            if info["running"] and not info.get("paused"):
                current = rid(live)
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
        for row in records:
            if row["state"] == "printing" and row["id"] != current:
                row["status"] = "状态待核"
                row["unconfirmed"] = True
        return {
            "records": records,
            "calibration": calibration.summary(calibrations, rows, records, live, prefs),
            "recorder": info,
            "error": prefs.get("vision_error"),
            "model": prefs.get("model", ""),
        }
    if action == "connect":
        if data.get("resume") is True:
            info = desktop.discover(store.root)
            if (info.get("running") or info.get("cloud") or not info.get("paired_lan")
                    or not info.get("ca") or not info.get("host") or info["host"] != data.get("host")):
                raise ValueError("配对或记录状态已变化，请刷新后重试。")
            return desktop.start(
                store.root, info["host"], "", certificate=info["ca"],
                watch=info["watch"], video=info["video_enabled"],
            )
        return desktop.start(
            store.root, data["host"], data.get("code", ""), video=data.get("video", True) is True
        )
    if action == "stop":
        privacy.pause(store.root)
        return {"stopping": True}
    if action == "vision-settings":
        if not isinstance(data.get("model"), str):
            raise ValueError("请填写本机视觉模型名称，留空可关闭")
        model = data["model"].strip()
        if model and model != settings(store).get("model"):
            if "cloud" in model.lower():
                raise ValueError("请选择本地视觉模型")
            Ollama(model)
        configure(store, model=model, vision_error="")
        return {"model": model}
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
        with review_lock:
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
                if data.get("custom_issue") is not None and data.get("annotation") is None:
                    raise ValueError("手动输入的问题类型需要随标注保存")
                if (not row["video"] or row["released"]) and label != "unknown":
                    if data.get("confirmed_without_video") is not True:
                        raise ValueError("此单没有录像，请亲自核对并确认反馈准确")
                    evidence["confirmed_without_video"] = True
                if data.get("annotation") is not None:
                    if label == "unknown":
                        raise ValueError("无法判断时请先清除标注")
                    from .timelapse import playback_map
                    prior = public_row(row)
                    if row["released"] and prior.get("onset_frame") is not None:
                        prior["onset_basis"] = json.loads(row["evidence"]).get("onset_basis")
                    frames = playback_map(store, row)[0] if prior["video"] else []
                    if data.get("model_marks") is not None:
                        marks = validate_model(data["model_marks"])
                        if not store.object_path(marks["ref"]["blob"]).is_file():
                            raise ValueError("标注所用模型已丢失，请重新选择")
                        evidence["model_marks"] = marks
                    elif "model_marks" not in data and prior["model_strokes"]:
                        evidence["model_marks"] = json.loads(row["evidence"])["model_marks"]
                    evidence.update(review_annotation(
                        data, prior["layers"], bool(row["video"]), frames, prior,
                        len(evidence.get("model_marks", {}).get("strokes", [])), row["released"],
                    ))
                    evidence["reason"] = (single_reason(issue_entries(evidence, True))
                                          if label == "visible_failure" else None)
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
            "/app.js?v=0.9.5": ("app.js", "text/javascript"),
            "/app.js?v=0.13.0": ("app.js", "text/javascript"),
            "/app.js?v=0.14.0": ("app.js", "text/javascript"),
            "/app.js?v=0.14.1": ("app.js", "text/javascript"),
            "/app.js?v=0.15.0": ("app.js", "text/javascript"),
            "/app.js?v=0.16.0": ("app.js", "text/javascript"),
            "/app.js?v=0.16.1": ("app.js", "text/javascript"),
            "/app.js?v=0.16.2": ("app.js", "text/javascript"),
            "/app.js?v=0.16.3": ("app.js", "text/javascript"),
            "/app.js?v=0.16.4": ("app.js", "text/javascript"),
            "/app.js?v=0.16.7": ("app.js", "text/javascript"),
            "/app.js?v=0.17.1": ("app.js", "text/javascript"),
            "/app.js?v=0.17.2": ("app.js", "text/javascript"),
            "/app.js?v=0.17.3": ("app.js", "text/javascript"),
            "/app.css": ("app.css", "text/css"),
            "/app.css?v=0.13.0": ("app.css", "text/css"),
            "/app.css?v=0.14.0": ("app.css", "text/css"),
            "/app.css?v=0.14.1": ("app.css", "text/css"),
            "/app.css?v=0.15.0": ("app.css", "text/css"),
            "/app.css?v=0.16.0": ("app.css", "text/css"),
            "/app.css?v=0.16.1": ("app.css", "text/css"),
            "/app.css?v=0.16.2": ("app.css", "text/css"),
            "/app.css?v=0.16.3": ("app.css", "text/css"),
            "/app.css?v=0.16.4": ("app.css", "text/css"),
            "/app.css?v=0.16.7": ("app.css", "text/css"),
            "/app.css?v=0.17.1": ("app.css", "text/css"),
            "/app.css?v=0.17.2": ("app.css", "text/css"),
            "/app.css?v=0.17.3": ("app.css", "text/css"),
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
        prefix, _, action = self.path.rpartition("/")
        if prefix != "/api" or action not in POST_ACTIONS:
            return self.reply(canonical({"error": "未知操作"}), status=404)
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise ValueError("请求大小超限")
            data = json.loads(self.rfile.read(length))
            if action == "quit":
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                response = {"stopped": True}
            else:
                with open_store(self.server.root) as store:
                    response = api(store, action, data)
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
        threading.Thread(target=automatic_vision, args=(root,), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
