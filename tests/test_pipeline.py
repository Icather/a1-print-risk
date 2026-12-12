import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

from a1risk.__main__ import export_dataset
from a1risk.bambuddy import Client, sync
from a1risk.slices import inspect_slice
from a1risk.store import open_store
from a1risk.vision import analyze, sample_frames, verdict


def sliced(numbers=(16,), checksum=None):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps({
            "printer_model": "Bambu Lab A1", "filament_type": ["PETG"], "layer_height": "0.20",
        }))
        for n in numbers:
            path = f"Metadata/plate_{n}.gcode"
            gcode = f"; total layer number: {n}\nG1 X10 E1\n".encode()
            z.writestr(path, gcode)
            z.writestr(path + ".md5", checksum or hashlib.md5(gcode, usedforsecurity=False).hexdigest())
    return buf.getvalue()


@contextmanager
def bambuddy(rows, files):
    calls = []
    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            path = url.path.removeprefix("/api/v1/")
            calls.append(path)
            if self.headers.get("X-API-Key") != "test-only":
                return self.send_error(401)
            if path == "printers/2":
                data = json.dumps({"id": 2, "model": "A1"}).encode()
            elif path == "print-log/":
                args = parse_qs(url.query)
                assert args["printer_id"] == ["2"]
                offset = int(args["offset"][0])
                data = json.dumps({"items": rows[offset:offset + 2], "total": len(rows)}).encode()
            elif path in files:
                data = files[path]
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Api) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield Client(f"http://127.0.0.1:{server.server_port}", "test-only"), calls
        finally:
            server.shutdown()
            thread.join()


class Detector:
    method = "unit-test-model"

    def classify(self, jpeg):
        return {"state": "spaghetti", "reason": "fixture"}


class PipelineTests(unittest.TestCase):
    def test_each_plate_checksum_missing_fields_and_no_toolpath(self):
        plates = inspect_slice(io.BytesIO(sliced((7, 16))))
        self.assertEqual(list(plates), [7, 16])
        self.assertEqual(plates[16]["features"]["layer_count"], 16)
        self.assertIsNone(plates[7]["features"]["estimated_grams"])
        with self.assertRaisesRegex(ValueError, "校验失败"):
            inspect_slice(io.BytesIO(sliced(checksum="bad")))
        with self.assertRaisesRegex(ValueError, "没有已切片"):
            inspect_slice(io.BytesIO(sliced(())))

    def test_complete_pipeline_retry_reprint_unknown_and_label_priority(self):
        rows = [
            {"id": 1, "printer_id": 2, "archive_id": 9, "plate_id": 16, "status": "completed", "timelapse_path": "a.mp4"},
            {"id": 2, "printer_id": 2, "archive_id": 9, "plate_id": 16, "status": "cancelled", "timelapse_path": "b.mp4"},
            {"id": 3, "printer_id": 2, "status": "failed", "failure_reason": "dispatch error"},
        ]
        files = {"archives/9/download": sliced(), "archives/9/runs/1/timelapse": b"video one"}
        with tempfile.TemporaryDirectory() as tmp, open_store(tmp) as store, bambuddy(rows, files) as (client, calls):
            self.assertEqual(sync(store, client, "lab", 2)["attachment_errors"], 1)
            self.assertEqual(store.stats()["runs"], 3)
            files["archives/9/runs/2/timelapse"] = b"video two"
            self.assertEqual(sync(store, client, "lab", 2)["attachment_errors"], 0)
            self.assertEqual(calls.count("archives/9/download"), 1)
            self.assertEqual(calls.count("archives/9/runs/1/timelapse"), 1)
            self.assertEqual(store.stats()["runs_with_video"], 2)
            self.assertEqual(list(store.dataset()), [])
            with patch("a1risk.vision.sample_frames", return_value=[(1, b"a"), (2, b"b")]):
                self.assertEqual(analyze(store, "lab", Detector())["analyzed"], 2)
                self.assertEqual(analyze(store, "lab", Detector())["analyzed"], 0)
            self.assertEqual(list(store.dataset()), [])
            weak = list(store.dataset(True))
            self.assertEqual([r["target"] for r in weak], [1, 1])
            self.assertEqual(weak[0]["group_gcode_sha256"], weak[1]["group_gcode_sha256"])
            self.assertNotIn("video", weak[0]["features"])
            self.assertNotIn("state", weak[0]["features"])
            with self.assertRaisesRegex(ValueError, "不匹配"):
                store.observe("lab", 1, "vision", "other", "visibly_complete", "wrong")
            store.observe("lab", 1, "human", "manual-v1", "visibly_complete")
            store.observe("lab", 2, "human", "manual-v1", "unknown")
            self.assertEqual([r["target"] for r in store.dataset(True)], [0])
            out = export_dataset(store, False)
            self.assertEqual(out["samples"], 1)
            self.assertEqual(json.loads(Path(out["file"]).read_text(encoding="utf8"))["id"], ["lab", 1])

    def test_wrong_or_ambiguous_plate_is_excluded(self):
        rows = [{"id": i, "printer_id": 2, "archive_id": 1, "plate_id": plate, "status": "completed"}
                for i, plate in enumerate([None, 1, 16], 1)]
        with tempfile.TemporaryDirectory() as tmp, open_store(tmp) as store, bambuddy(
                rows, {"archives/1/download": sliced((16, 17))}) as (client, _):
            sync(store, client, "lab", 2)
            for r in rows:
                store.observe("lab", r["id"], "human", "manual-v1", "visibly_complete",evidence={"confirmed_without_video":True})
            self.assertEqual([r["plate"] for r in store.dataset()], [16])

    def test_corrupt_archive_retains_attempt_and_can_be_repaired(self):
        rows = [{"id": 1, "printer_id": 2, "archive_id": 9, "status": "failed"}]
        files = {"archives/9/download": b"invalid 3mf"}
        with tempfile.TemporaryDirectory() as tmp, open_store(tmp) as store, bambuddy(rows, files) as (client, _):
            self.assertEqual(sync(store, client, "lab", 2)["attachment_errors"], 1)
            self.assertEqual(store.stats()["unreadable_archives"], 1)
            files["archives/9/download"] = sliced()
            self.assertEqual(sync(store, client, "lab", 2, refresh=True)["attachment_errors"], 0)
            self.assertEqual(store.stats()["unreadable_archives"], 0)

    def test_weak_label_requires_visible_evidence(self):
        def decide(states, machine="completed"):
            return verdict([{"state": s} for s in states], machine)
        self.assertEqual(decide(["intact", "intact"]), "visibly_complete")
        self.assertEqual(decide(["intact", "intact"], "cancelled"), "unknown")
        self.assertEqual(decide(["spaghetti", "intact", "intact"]), "unknown")
        self.assertEqual(decide(["spaghetti", "detached"], "cancelled"), "visible_failure")
        self.assertEqual(decide(["unclear", "unclear"]), "unknown")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_ffmpeg_decodes_real_video_container_at_five_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "test.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x120:r=25",
                            "-t", "2", "-c:v", "mpeg4", str(video)], check=True)
            frames = list(sample_frames(video))
        self.assertEqual(len(frames), 5)
        self.assertTrue(all(jpeg.startswith(b"\xff\xd8") for _, jpeg in frames))
