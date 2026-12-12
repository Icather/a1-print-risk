import csv
import importlib.util
import json
import os
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from a1risk import bambu_cloud, layer_stats, local_printer, privacy, recording
from a1risk.dashboard import rid
from a1risk.store import open_store


class LayerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(open_store(self.root))
        self.state = {"source": "local", "run": 1, "stage": "printing", "report": {}}
        self.store.record_run("local", {"id": 1, "status": "printing"})

    def report(self, ms, **data):
        event = layer_stats.Report(data)
        event.received_ms = ms
        self.state["report"].update(data)
        layer_stats.observe(self.store, self.state, event)

    def rows(self):
        return layer_stats.history(self.store, rid(self.state))

    def test_no_video_speed_changes_pause_layer_and_sampling(self):
        self.report(1000, gcode_state="PREPARE", layer_num=9, spd_mag=100)
        self.report(1100, gcode_state="RUNNING")
        self.assertEqual(self.rows(), [])
        self.report(2000, layer_num=1, nozzle_temper=244.75, nozzle_target_temper=245)
        self.report(2200, nozzle_temper=244.5)
        self.report(2300, spd_mag=133)
        self.report(2500, spd_mag=100)
        self.report(2600, layer_num=2)
        self.report(2800, gcode_state="PAUSE")
        self.report(2900, gcode_state="RUNNING")
        self.report(3000, bed_target_temper=70)
        self.report(17500, bed_temper=69.5)
        self.report(18000, bed_temper=70.25)
        rows = self.rows()
        self.assertEqual([r["received_ms"] for r in rows], [2000, 2300, 2500, 2600, 2800, 2900, 3000, 18000])
        self.assertEqual([r["speed_pct"] for r in rows[:4]], [100, 133, 100, 100])
        self.assertEqual(rows[1]["nozzle_c"], 244.5)
        self.assertEqual(rows[3]["layer"], 2)
        self.assertEqual(rows[4]["state"], "PAUSE")
        self.assertEqual(rows[-1]["bed_c"], 70.25)
        self.assertIsNone(self.store.db.execute("SELECT video FROM runs").fetchone()[0])
        privacy.pause(self.root)
        self.report(20000, spd_mag=166)
        self.assertEqual(self.rows(), rows)

    def test_level_only_no_guessed_multiplier_or_carry_between_jobs(self):
        self.report(1, gcode_state="RUNNING", layer_num=1, spd_mag=100, spd_lvl=2)
        self.report(2, spd_lvl=3)
        self.report(3, spd_mag=124)
        self.report(4, layer_num=3)
        self.assertEqual([r["speed_pct"] for r in self.rows()], [100, None, 124, 124])
        self.assertEqual([r["layer"] for r in self.rows()], [1, 1, 1, 3])
        self.state["run"] = 2
        self.store.record_run("local", {"id": 2, "status": "printing"})
        self.report(5, layer_num=1)
        self.assertIsNone(self.rows()[0]["speed_pct"])
        self.assertIsNone(self.rows()[0]["speed_level"])

    @unittest.skipUnless(importlib.util.find_spec("paho"), "MQTT")
    def test_lan_callback_and_camera_delta_reset(self):
        reports = recording.Reports()
        with patch("paho.mqtt.client.Client"):
            client = local_printer.telemetry("host", "serial", "dummy", None, reports)
            def send(**fields):
                msg = SimpleNamespace(retain=False, payload=json.dumps({"print": fields}).encode())
                client.on_message(client, None, msg)
                return reports.get(timeout=1)
            event = send(gcode_state="RUNNING", layer_num=34, spd_mag=124, spd_lvl=3,
                         nozzle_temper=245.25, bed_temper=70.1, mc_percent=8, unused="private")
            self.assertNotIn("unused", event)
            self.assertGreater(event.received_ms, 0)
            self.assertEqual(reports.snapshot(reports.epoch)[2]["speed_pct"], 124)
            send(spd_lvl=4)
            self.assertNotIn("speed_pct", reports.snapshot(reports.epoch)[2])
            send(spd_mag=166)
            client.on_disconnect()
            self.assertIsNone(reports.snapshot(reports.epoch))
            self.assertEqual(layer_stats.fields(dict(spd_mag=True, layer_num=-1, spd_lvl=20,
                             nozzle_temper=float("inf"), bed_temper="private")), {})

    @unittest.skipUnless(importlib.util.find_spec("paho"), "MQTT")
    def test_cloud_deltas_disconnection_and_private_fields(self):
        events = queue.Queue()
        state = {"stage": "ready", "source": "cloud", "report": {}}
        with patch("paho.mqtt.client.Client"):
            client = bambu_cloud.subscribe(dict(region="cn", serial="FAKE", token="fake", user="123"), events)
            for fields in [
                dict(gcode_state="RUNNING", layer_num=50, subtask_id="123", spd_mag=100,
                     nozzle_temper=245.5, gcode_file="secret"),
                dict(spd_mag=133), dict(layer_num=51),
            ]:
                msg = SimpleNamespace(topic="device/FAKE/report", retain=False,
                                      payload=json.dumps({"print": fields}).encode())
                client.on_message(client, None, msg)
                event = events.get(timeout=1)
                self.assertNotIn("secret", str(event))
                bambu_cloud.update(self.store, state, event)
        bambu_cloud.update(self.store, state, {"connected": False})
        bambu_cloud.update(self.store, state, {"connected": True})
        bambu_cloud.update(self.store, state, {"layer_num": 54, "gcode_state": "RUNNING"})
        rows = layer_stats.history(self.store, rid(state))
        self.assertEqual([r["speed_pct"] for r in rows], [100, 133, 133, None])
        self.assertEqual(rows[2]["nozzle_c"], 245.5)
        self.assertIsNone(rows[-1]["nozzle_c"])

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop")
    def test_filter_and_export_local_observations(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from a1risk.layer_ui import LayerHistory

        app = QApplication.instance() or QApplication([])
        self.report(1000, gcode_state="RUNNING", layer_num=26, spd_mag=100)
        self.report(1200, spd_mag=133)
        self.report(1500, layer_num=28)
        dlg = LayerHistory(None, self.rows())
        dlg.show()
        app.processEvents()
        dlg.layer.setValue(26)
        self.assertEqual(dlg.events.rowCount(), 2)
        self.assertIn("100% → 133%", dlg.summary.text())
        dlg.layer.setValue(27)
        self.assertEqual(dlg.events.rowCount(), 0)
        path = self.root / "打印记录.csv"
        with (patch("a1risk.layer_ui.QFileDialog.getSaveFileName", return_value=(str(path), "")),
              patch("a1risk.layer_ui.QMessageBox.warning", side_effect=AssertionError("export failed"))):
            dlg.export()
        with path.open(encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual([row[2] for row in rows[1:]], ["100", "133", "133"])
        self.assertNotIn("local", str(rows))
        dlg.close()
