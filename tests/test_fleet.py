import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_acceptance import Card
from test_pipeline import sliced

from a1risk import desktop
from a1risk.acceptance import match_package
from a1risk.store import open_store


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = "studio-" + hashlib.sha256(b"primary").hexdigest()[:12]
        (self.root / "连续采集.json").write_text(
            json.dumps(
                {
                    "host": "192.168.4.10",
                    "source": self.source,
                    "stage": "printing",
                    "report": {"mc_percent": 25},
                }
            ),
            encoding="utf-8",
        )
        self.second = desktop.new_profile(self.root, "192.168.4.11")

    def test_management_does_not_cross_libraries(self):
        class Worker:
            def __init__(self, root):
                self.info = {"name": "a1炸单检测套件.exe"}
                self.root = root

            def cmdline(self):
                return ["collector", "--record", "--live", "--data", str(self.root)]

            def cwd(self):
                return str(self.root)

        with patch("psutil.process_iter", return_value=[Worker(self.root), Worker(self.second)]):
            info = desktop.discover(self.second, fleet=True)
            self.assertEqual([r[2] for r in info["fleet"]], [True, True])
            self.assertEqual(info["fleet"][0][4], 25)
            self.assertEqual(info["host"], "192.168.4.11")
            self.assertFalse(info["watch"])
        with patch("psutil.process_iter", return_value=[Worker(self.root)]):
            self.assertFalse(desktop.discover(self.second)["running"])
            self.assertTrue(desktop.discover(self.root)["running"])
        with self.assertRaises(ValueError):
            desktop.check_identity(self.second, "192.168.4.11", "primary")
        with self.assertRaises(ValueError):
            desktop.check_identity(self.root, "192.168.4.10", "other")
        desktop.check_identity(self.second, "192.168.4.11", "other")
        for invalid in (
            "192.168.4.10",
            "192.168.4.11",
            "8.8.8.8",
            "127.0.0.1",
            "../x",
            "::1",
            "0.0.0.0",
        ):
            with self.assertRaises(ValueError):
                desktop.new_profile(self.second, invalid)
        self.assertEqual(desktop.home(self.second), self.root)

    def test_two_direct_sd_matches_without_studio(self):
        with ExitStack() as stack:
            stores = [stack.enter_context(open_store(root)) for root in (self.root, self.second)]
            for idx, store in enumerate(stores, 1):
                state = {
                    "source": str(idx),
                    "run": 7,
                    "before_packages": {},
                    "allow_device_file": True,
                    "report": {"gcode_file": "example.gcode.3mf"},
                }
                match_package(store, Card(sliced((idx,))), state, None)
                self.assertEqual(state["package_origin"], "printer_reported_file")
                self.assertEqual(state["plate"], idx)
                other = {
                    "source": "bad",
                    "run": 8,
                    "before_packages": {},
                    "allow_device_file": True,
                    "report": {"gcode_file": "different.gcode.3mf"},
                }
                match_package(store, Card(sliced((idx,))), other, None)
                self.assertNotIn("package", other)
            for idx, store in enumerate(stores, 1):
                self.assertEqual(
                    [r[0] for r in store.db.execute("SELECT source FROM archives")], [str(idx)]
                )
