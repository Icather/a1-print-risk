"""Only use verified camera events to align older SD-card recordings."""

import hashlib
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from a1risk.timelapse import trigger_layers


def plate():
    lines = []
    for n in range(1, 4):
        lines += [
            f"; layer num/total_layer_count: {n}/3",
            f"M73 L{n}",
            f"M991 S0 P{n-1} ; notify layer change",
            "M1002 judge_flag timelapse_record_flag",
            "M622 J1",
            "M971 S11 C11 O0",
            "M623",
        ]
    lines += [
        "M1002 judge_flag timelapse_record_flag",
        "M622 J1",
        "M971 S11 C11 O0",
        "M971 S11 C11 O0",
        "M991 S0 P-1 ; end timelapse",
        "M623",
    ]
    return ("\n".join(lines) + "\n").encode()


class Events(unittest.TestCase):
    def parse(self, code, count=5, digest=None):
        return trigger_layers(io.BytesIO(code), 3, count, digest or hashlib.sha256(code).hexdigest())

    def test_final_exposures_and_repeated_intermediate_layer(self):
        code = plate()
        self.assertEqual(self.parse(code), ((1, False), (2, False), (3, False), (3, True), (3, True)))
        second = code.index(b"M971", code.index(b"M73 L2"))
        extra = code[:second] + b"M971 S11 C11 O0\n" + code[second:]
        self.assertEqual([n for n, _ in self.parse(extra, 6)], [1, 2, 2, 3, 3, 3])

    def test_reject_mismatched_count_plate_or_markers(self):
        code = plate()
        for count in (3, 4, 6, 33):
            self.assertFalse(self.parse(code, count))
        self.assertFalse(self.parse(code, digest="x" * 64))
        for src in (b"M73 L2", b"M991 S0 P1", b"2/3", b"M971 S11 C11 O0",
                    b"M1002 judge_flag timelapse_record_flag", b"M622 J1", b"M991 S0 P-1"):
            self.assertFalse(self.parse(code.replace(src, b"", 1)), src)


@unittest.skipUnless(all(importlib.util.find_spec(k) for k in ("av", "PySide6", "numpy", "PIL")),
                     "requires desktop dependencies")
class SDPlayback(unittest.TestCase):
    def test_inferred_map_keeps_rate_and_can_reopen_exact_local_frame(self):
        import av
        from PIL import Image
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from a1risk import recording, dashboard
        from a1risk.contributions import init
        from a1risk.replay_ui import clip_for_row, Replay
        from a1risk.store import open_store
        from a1risk.timelapse import playback_map

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = self.enterContext(open_store(root))
        init(store)
        code = plate()
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            z.writestr("Metadata/plate_1.gcode", code)
        data.seek(0)
        package = store.put(data)
        path = root / "clip.avi"
        with av.open(str(path), "w", format="avi") as movie:
            stream = movie.add_stream("mjpeg", rate=24)
            stream.width, stream.height, stream.pix_fmt = 96, 64, "yuvj420p"
            for k in range(5):
                frame = av.VideoFrame.from_image(Image.new("RGB", (96, 64), (k*40, 50, 10)))
                movie.mux(stream.encode(frame))
            movie.mux(stream.encode())
        with path.open("rb") as f:
            video = store.put(f)
        store.record_run("local", {"id": 1, "archive_id": 2, "status": "completed", "plate_id": 1})
        db = store.db
        with db:
            db.execute("INSERT INTO archives VALUES ('local',2,?,NULL)", (package,))
            db.execute("INSERT INTO plates VALUES (?,1,?,?)",
                       (package, hashlib.sha256(code).hexdigest(), json.dumps({"layer_count": 3})))
            db.execute("UPDATE runs SET video=?,video_ref='/timelapse/local.avi'", (video,))
        row = dashboard.local_rows(store)[0]
        public = dashboard.public_row(row)
        clip = clip_for_row(store, public)["clip"]
        self.assertEqual(clip["bound"], (package, 1))
        self.assertTrue(all("time" not in f for f in clip["frames"]))
        self.assertEqual(recording.timeline(store, row), [])
        replay = Replay()
        self.addCleanup(replay.reset)
        replay.load(clip, 4)
        replay.show()
        self.addCleanup(replay.close)

        def settle():
            deadline = time.monotonic()+5
            while replay.pending:
                self.assertLess(time.monotonic(), deadline)
                QTest.qWait(10)

        settle()
        self.assertEqual((replay.decoder.rate, replay.layer, replay.local_pos.value()), (24, 3, 3))
        self.assertIn("收尾", replay.info.text())
        self.assertIn("刀路推算", replay.info.text())
        replay.local_pos.setValue(1)
        replay.local_pos.setValue(3)
        replay.local_pos.setValue(2)
        settle()
        self.assertEqual((replay.index, replay.layer, replay.position.value()), (3, 3, 3))
        message = dict(id=public["id"], version=public["version"], onset_frame=3, label="visible_failure",
                       annotation={"issues": ["spaghetti"], "layer": 3, "regions": []})
        with self.assertRaises(ValueError):
            dashboard.api(store, "review", dict(message, onset_frame=1))
        dashboard.api(store, "review", message)
        evidence = json.loads(dashboard.local_rows(store)[0]["evidence"])
        self.assertEqual((evidence["onset_basis"], evidence["onset_frame"]), ("gcode", 3))
        self.assertEqual(recording.timeline(store, row), [])
        with db:
            db.execute("UPDATE runs SET video_ref='other.avi'")
        self.assertFalse(playback_map(store, row)[0])
        replay.reset()
        replay.load({"path": str(path), "frames": []})
        settle()
        self.assertTrue(replay.local_bar.isHidden())
        self.assertFalse(replay.first)
        self.assertIsNone(replay.layer)
        app.processEvents()
