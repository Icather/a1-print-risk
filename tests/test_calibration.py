"""Built-in calibration history, tested on synthetic local runs."""

import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1risk import acceptance, calibration, dashboard, local_printer
from a1risk.contributions import init, local_rows, review_counts
from a1risk.store import open_store


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(open_store(self.root))
        init(self.store)
        self.source = "studio-123abc"
        self.enterContext(patch("a1risk.desktop.discover", return_value={
            "running": False, "host": "", "choices": [], "error": "",
        }))

    def add(self, run, ended, *, source=None, status="completed", started=None):
        self.store.record_run(source or self.source, dict(
            id=run, status=status, started_at=started, completed_at=ended))

    def evidence(self, run, /, terminal="FINISH", **changes):
        report = dict(gcode_state=terminal, layer_num=0, total_layer_num=0, mc_percent=100)
        data = dict(source=self.source, run=run, confirmed_file=calibration.FILENAME,
                    observed_at="2026-12-12T06:14:19+00:00", report=report)
        data.update(changes)
        (self.root / f"实打_{run}.json").write_text(json.dumps(data), encoding="utf8")
        return data

    def summary(self):
        return dashboard.api(self.store, "summary", {})

    def test_classification_requires_evidence_and_consistent_identity(self):
        self.add(1, "2026-12-12T06:33:22+00:00")
        self.assertEqual(len(local_rows(self.store)), 1)
        for changes in [
            {"source": "another"}, {"run": 2}, {"confirmed_file": "my_" + calibration.FILENAME},
            {"report": {"layer_num": 0}}, {"report": {"layer_num": 0, "total_layer_num": 8}},
            {"report": {"layer_num": 0, "total_layer_num": 0, "gcode_file": "part.gcode"}},
        ]:
            self.evidence(1, **changes)
            self.assertEqual(len(local_rows(self.store)), 1)
        self.evidence(1)
        self.assertFalse(local_rows(self.store))
        self.assertEqual(review_counts(self.root), (0, 0))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
        self.store.observe(self.source, 1, "human", "review", "unknown")
        self.assertEqual(len(local_rows(self.store)), 1)

    def test_duration_outcomes_and_counts_are_per_device(self):
        self.add(1, "2026-12-12T06:13:32+00:00", started="2026-12-12T06:00:40+00:00")
        self.evidence(1, "IDLE")
        self.assertIsNone(self.summary()["calibration"]["last"])
        self.add(2, "2026-12-12T06:33:22+00:00")
        self.evidence(2)
        self.add(3, "2026-12-12T07:00:00+00:00")
        self.add(4, "2026-12-12T08:00:00+00:00", source="studio-other")
        self.add(5, "2026-12-12T09:00:00+00:00", status="failed")
        self.evidence(5, "FAILED")
        self.add(6, None, status="printing")
        self.store.observe(self.source, 3, "human", "review", "visible_failure",
                           evidence={"confirmed_without_video": True})
        dashboard.configure(self.store, calibration_jobs="1")
        info = self.summary()
        cal = info["calibration"]
        failed, partial, full = cal["history"]
        self.assertFalse(failed["finished"])
        self.assertEqual(cal["last"], partial["end"])
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["end"] - partial["start"], 1143)
        self.assertFalse(full["partial"])
        self.assertEqual(full["end"] - full["start"], 772)
        self.assertEqual((cal["jobs"], cal["reviewed"], cal["failures"]), (1, 1, 1))
        self.assertTrue(cal["due"])
        self.assertNotIn(self.source, json.dumps(cal))
        self.assertEqual(cal["first"], next(r["id"] for r in info["records"] if r["label"]))
        self.assertEqual(len(info["records"]), 3)
        dashboard.configure(self.store, calibration_jobs="0")
        self.assertFalse(self.summary()["calibration"]["due"])

    def test_live_snapshot_and_day_threshold(self):
        self.add(1, None, status="printing", started="2026-12-12T06:14:19+00:00")
        live = self.evidence(1, "RUNNING")
        (self.root / "实打_1.json").unlink()
        (self.root / "连续采集.json").write_text(json.dumps(live), encoding="utf8")
        info = self.summary()
        self.assertFalse(info["records"])
        self.assertEqual(info["calibration"]["history"][0]["status"], "校准中")
        event = dict(source=self.source, end=100, start=50, finished=True)
        for seconds, due in [(86399, False), (86400, True)]:
            data = calibration.summary([event], [], [], live, {"calibration_days": "1"}, now=100+seconds)
            self.assertEqual(data["due"], due)

    @unittest.skipUnless(importlib.util.find_spec("paho"), "MQTT")
    def test_lan_message_keeps_explicit_zero_counters(self):
        from queue import Queue

        events = Queue()
        with patch("paho.mqtt.client.Client"):
            client = local_printer.telemetry("example", "serial", "dummy", None, events)
            report = dict(gcode_state="RUNNING", gcode_file=calibration.FILENAME,
                          layer_num=0, total_layer_num=0)
            msg = SimpleNamespace(retain=False, payload=json.dumps({"print": report}).encode())
            client.on_message(client, None, msg)
            self.assertTrue(calibration.recognized({"report": events.get_nowait()}))

    @unittest.skipUnless(importlib.util.find_spec("pywintypes"), "Windows recorder")
    def test_cali_finishes_without_waiting_for_missing_video_or_slice(self):
        def feed(host, serial, code, ctx, events):
            events.put(dict(gcode_state="RUNNING", gcode_file=calibration.FILENAME,
                            layer_num=0, total_layer_num=0, mc_percent=61))
            events.put(dict(gcode_state="FINISH", gcode_file="", mc_percent=100))
            return Mock()

        def ready(*args):
            (self.root / "停止设备采集").touch()
            return {}, None

        args = SimpleNamespace(metadata=self.root, data=self.root, live=True, studio_watch=False,
                               no_video=False, host="local", ca=None)
        with (patch.object(acceptance, "credentials", return_value=("serial", "", None)),
              patch.object(acceptance, "telemetry", feed),
              patch.object(acceptance, "live_baseline", ready),
              patch.object(acceptance.recording, "Camera") as camera,
              patch.object(acceptance, "Storage") as ftp):
            acceptance.monitor(args)
        camera.assert_not_called()
        ftp.assert_not_called()
        info = self.summary()
        self.assertFalse(info["records"])
        self.assertTrue(info["calibration"]["history"][0]["finished"])

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop")
    def test_assistant_persists_limits_and_opens_first_print(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from a1risk.portable import Window

        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        self.add(1, "2026-12-12T06:33:22+00:00")
        self.evidence(1)
        self.add(2, "2026-12-12T07:00:00+00:00")
        self.add(3, "2026-12-12T08:00:00+00:00")
        win = Window(self.root)
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.tray.hide)

        def wait():
            until = time.monotonic()+10
            while win.refreshing or win.busy:
                self.assertLess(time.monotonic(), until)
                QTest.qWait(10)
            self.assertFalse(win.warning.isVisible(), win.warning.text())

        win.show()
        wait()
        win.calibration_btn.click()
        dlg = win.calibration_dialog
        self.assertEqual(dlg.table.rowCount(), 1)
        self.assertIn("至少", dlg.table.item(0, 2).text())
        self.assertEqual(dlg.limits[1].value(), 0)
        dlg.limits[1].setValue(2)
        dlg.save.click()
        wait()
        self.assertEqual(dashboard.settings(self.store)["calibration_jobs"], "2")
        self.assertIn("待复查", win.calibration_btn.text())
        dlg.first.click()
        self.assertEqual(win.row["id"], win.info["calibration"]["first"])
        self.assertIsNone(win.calibration_dialog)
        win.exiting = True
        win.close()
