import io
import json
import struct
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from a1risk import passive, privacy


def jpeg(color):
    stream = io.BytesIO()
    Image.new("RGB", (80, 64), color).save(stream, "JPEG")
    return stream.getvalue()


class PassiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_frame_integrity_and_bounds(self):
        data = jpeg("red")
        head = struct.pack("<4I", len(data), 0, 0, 0)
        self.assertEqual(passive.read_frame(io.BytesIO(head + data)), (data, (80, 64)))
        for invalid in (
            head[:9],
            head + data[:-4],
            struct.pack("<4I", 2**31, 0, 0, 0),
            head + b"x" * len(data),
        ):
            with self.assertRaises((ValueError, EOFError)):
                passive.read_frame(io.BytesIO(invalid))

    def test_layer_time_and_duplicates(self):
        out = self.root / "samples"
        sampler = passive.Sampler(out)

        def push(c, n, t):
            return sampler.accept(
                jpeg(c), (80, 64), {"layer_num": n, "total_layer_num": 100, "gcode_file": "private"}, t
            )

        self.assertTrue(push("red", 1, 0))
        self.assertFalse(push("blue", 1, 4))
        self.assertTrue(push("green", 2, 5))
        self.assertFalse(push("green", 2, 20))
        self.assertTrue(push("red", 2, 21))
        raw = (out / "帧索引.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("private", raw)
        self.assertEqual(
            [json.loads(line)["trigger"] for line in raw.splitlines()], ["layer", "layer", "interval"]
        )
        self.assertEqual(len(list(out.glob("*.jpg"))), 3)

    def test_explicit_privacy_switch_and_unavailable_status_block_capture(self):
        path = self.root / "连续采集.json"
        for state in (
            {"stage": "ready"},
            {"stage": "printing", "run": 1, "video_enabled": False},
            {"stage": "printing", "run": 1, "last_error": "denied"},
        ):
            path.write_text(json.dumps(state))
            with self.assertRaises(InterruptedError):
                passive.current(self.root)
        path.write_text(json.dumps({"stage": "printing", "run": 1}))
        self.assertEqual(passive.current(self.root)["run"], 1)
        privacy.pause(self.root)
        with self.assertRaises(InterruptedError):
            passive.current(self.root)
