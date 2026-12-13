import importlib.util
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from a1risk import recording as rec
from a1risk.store import open_store

MEDIA = all(importlib.util.find_spec(s) for s in ("PIL", "av"))


class ClockTests(unittest.TestCase):
    def test_state_reader_retries_transient_windows_sharing_conflict(self):
        from pathlib import Path
        from a1risk import desktop

        with (patch("a1risk.desktop.time.sleep") as delay,
              patch.object(Path, "read_text", side_effect=[
                  PermissionError(13, "busy"), PermissionError(13, "busy"),
                  '{"stage":"printing","run":5}',
              ])):
            self.assertEqual(desktop.state(Path(".")), {"stage": "printing", "run": 5})
            self.assertEqual(delay.call_count, 2)
        with (patch("a1risk.desktop.time.sleep"),
              patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")),
              self.assertRaises(PermissionError)):
            desktop.state(Path("."))

    def test_quiet_layer_refresh_requires_a_real_reply(self):
        reports = rec.Reports()
        calls = []
        with patch("a1risk.recording.time.monotonic") as clock:
            clock.return_value = 100
            reports.put({"gcode_state": "RUNNING", "layer_num": 1})
            epoch = reports.epoch
            reports.refresh = lambda: calls.append(clock.return_value)
            for t in (107, 108, 109, 115):
                clock.return_value = t
                self.assertEqual(reports.snapshot(epoch)[2]["layer_age_ms"], (t - 100) * 1000)
            self.assertEqual(calls, [108])
            clock.return_value = 116
            self.assertIsNone(reports.snapshot(epoch))
            self.assertEqual(calls, [108, 116])
            clock.return_value = 117
            reports.put({"layer_num": 1})
            self.assertEqual(reports.snapshot(epoch)[2]["layer_age_ms"], 0)
            clock.return_value = 126
            reports.put({"gcode_state": "PAUSE"})
            self.assertIsNone(reports.snapshot(epoch))
            self.assertEqual(calls, [108, 116])

    def test_refresh_does_not_relabel_received_frame_or_issue_print_controls(self):
        from unittest.mock import Mock
        from a1risk.local_printer import request_status
        import json

        client = Mock()
        client.is_connected.return_value = False
        request_status(client, "fixture")
        client.publish.assert_not_called()
        client.is_connected.return_value = True
        request_status(client, "fixture")
        topic, payload = client.publish.call_args.args
        self.assertEqual(topic, "device/fixture/request")
        self.assertEqual(json.loads(payload), {"pushing": {"command": "pushall", "sequence_id": "0"}})
        reports = rec.Reports()
        with patch("a1risk.recording.time.monotonic") as clock:
            clock.return_value = 100
            reports.put({"gcode_state": "RUNNING", "layer_num": 1})
            def reply():
                self.assertFalse(reports.lock.locked())
                reports.put({"layer_num": 2})
            reports.refresh = reply
            clock.return_value = 109
            self.assertEqual(reports.snapshot(reports.epoch)[1]["layer_num"], 1)
            self.assertEqual(reports.snapshot(reports.epoch)[1]["layer_num"], 2)

    def test_state_file_conflict_is_not_a_printer_rejection(self):
        from a1risk.acceptance import SubscriptionRejected, save

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            actual_replace = os.replace
            attempts = []
            def replace(src, dst):
                attempts.append(1)
                if len(attempts) == 1:
                    raise PermissionError("file in use")
                actual_replace(src, dst)
            with patch("a1risk.acceptance.os.replace", replace):
                save(path, {"layer": 38})
            self.assertIn("38", path.read_text())
            self.assertEqual(len(attempts), 2)
            self.assertNotIsInstance(PermissionError("file in use"), SubscriptionRejected)

    def test_timestamps_are_callback_side_not_collector_poll_time(self):
        reports = rec.Reports()
        with patch("a1risk.recording.time.monotonic", side_effect=[100, 100.25, 100.52, 116, 117, 117.1]):
            reports.put({"gcode_state": "RUNNING", "layer_num": 40})
            reports.get()
            reports.put({"mc_percent": 52})
            _, status, stamp = reports.snapshot(reports.consumed)
            self.assertEqual(status["layer_num"], 40)
            self.assertEqual(stamp["report_age_ms"], 270)
            self.assertEqual(stamp["layer_age_ms"], 520)
            self.assertIsNone(reports.snapshot(reports.consumed))
            reports.put({"layer_num": 41})
            self.assertEqual(reports.snapshot(reports.consumed)[1]["layer_num"], 41)

    def test_switch_or_terminal_invalidates_old_stream_immediately(self):
        for event in ({"layer_num": 1}, {"subtask_id": "two"}, {"gcode_state": "FINISH"},
                      {"gcode_state": "FAILED"}, {"connection": "closed"}):
            reports = rec.Reports()
            reports.put({"gcode_state": "RUNNING", "layer_num": 10, "subtask_id": "one"})
            reports.get()
            old = reports.consumed
            self.assertIsNotNone(reports.snapshot(old))
            reports.put(event)
            self.assertIsNone(reports.snapshot(old))


@unittest.skipUnless(MEDIA, "requires the camera dependencies")
class Captures(unittest.TestCase):
    def wait_frame(self, replay):
        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 5
        while replay.pending:
            self.assertLess(time.monotonic(), deadline)
            QTest.qWait(10)
        self.assertEqual(replay.index, replay.wanted)

    def setUp(self):
        from a1risk.contributions import init

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(open_store(self.root))
        init(self.store)
        self.state = {"source": "local", "run": 1}
        self.store.record_run("local", {"id": 1, "status": "completed"})

    @staticmethod
    def jpeg(color):
        from PIL import Image

        out = io.BytesIO()
        Image.new("RGB", (96, 64), color).save(out, format="JPEG")
        return out.getvalue()

    def collect(self):
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 37, "total_layer_num": 155})
        q.get()

        def fake(host, ctx, code, received):
            for i, layer in enumerate([37, 37, 38, 40]):
                q.put({"layer_num": layer})
                received()
                yield self.jpeg((i * 50, 30, 10)), (96, 64)
            q.put({"gcode_state": "FINISH"})

        camera = rec.Camera(self.root, q, "local", None, "")
        with patch("a1risk.passive.pictures", fake):
            camera.start(self.state)
            camera.thread.join(3)
            self.assertFalse(camera.thread.is_alive())
            self.assertEqual(camera.count, 4, camera.status)
            camera.finish(self.store, self.state)
        self.assertIn("video", self.state, self.state.get("camera_status"))
        return rec.timeline(self.store, self.state)

    def test_real_container_and_run_isolation(self):
        import av
        frames = self.collect()
        self.assertEqual([r["layer"] for r in frames], [37, 37, 38, 40])
        self.assertEqual(frames[1]["trigger"], "before_change")
        self.assertFalse(rec.timeline(self.store, {**self.state, "run": 2}))
        self.assertFalse(rec.timeline(self.store, {**self.state, "video": "another"}))
        self.assertTrue(all("layer_age_ms" in r for r in frames))
        self.assertFalse(rec.staging(self.root, self.state).exists())
        with av.open(str(self.store.object_path(self.state["video"]))) as v:
            self.assertEqual([x.time for x in v.decode(video=0)], [0, .1, .2, .3])
        with self.assertRaises(ValueError):
            rec.attach(self.store, self.state, "other", frames)

    def test_privacy_guard_prevents_camera(self):
        from a1risk.privacy import pause
        pause(self.root)
        camera = rec.Camera(self.root, rec.Reports(), "local", None, "")
        camera.start(self.state)
        self.assertIsNone(camera.thread)
        self.assertFalse(rec.staging(self.root, self.state).exists())

    @unittest.skipUnless(importlib.util.find_spec("pywintypes"), "Windows recorder")
    def test_live_monitor_prefers_passive_even_when_storage_is_offline(self):
        from threading import Event
        from types import SimpleNamespace
        from unittest.mock import Mock

        from a1risk import acceptance

        args = SimpleNamespace(metadata=self.root, data=self.root, live=True, studio_watch=False,
                               no_video=False, host="local", ca=None)
        done = Event()
        client = Mock()
        def telemetry(host, serial, code, ctx, events):
            client.events = events
            events.put({"gcode_state": "RUNNING", "subtask_id": "test", "layer_num": 1,
                        "total_layer_num": 2, "spd_mag": 100})
            return client

        def pictures(host, ctx, code, received):
            for layer in (1, 2):
                client.events.put({"layer_num": layer, "spd_mag": 100 if layer == 1 else 133})
                received()
                yield self.jpeg((layer * 40, 0, 0)), (96, 64)
            client.events.put({"gcode_state": "FINISH"})
            done.set()

        def baseline(*args):
            self.assertTrue(done.wait(5))
            return {}, None

        def offline(*args):
            if self.store.db.execute("SELECT 1 FROM runs WHERE video IS NOT NULL").fetchone():
                (self.root / "停止设备采集").touch()
            raise OSError("storage unavailable")

        with (patch.object(acceptance, "credentials", return_value=("serial", "", None)),
              patch.object(acceptance, "telemetry", telemetry),
              patch.object(acceptance, "live_baseline", baseline),
              patch.object(acceptance, "Storage", offline),
              patch("a1risk.passive.pictures", pictures)):
            acceptance.monitor(args)
        row = self.store.db.execute("SELECT * FROM runs WHERE video IS NOT NULL").fetchone()
        self.assertEqual(row["state"], "completed")
        self.assertEqual([x["layer"] for x in rec.timeline(self.store, row)], [1, 2])
        self.assertEqual([x["speed_pct"] for x in rec.timeline(self.store, row)], [100, 133])
        events = self.store.db.execute("SELECT layer,speed_pct FROM layer_events ORDER BY id")
        self.assertEqual(list(map(tuple, events)), [(1, 100), (2, 133)])

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop dependencies")
    def test_drag_supersedes_slow_seek_and_releases_shared_previews(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from threading import Event, get_ident

        from PySide6.QtWidgets import QApplication

        from a1risk.dashboard import local_rows, public_row
        from a1risk.replay_ui import Replay, clip_for_row

        app = QApplication.instance() or QApplication([])
        self.collect()
        clip = clip_for_row(self.store, public_row(next(iter(local_rows(self.store)))))
        player, other = Replay(), Replay()
        self.addCleanup(player.reset)
        self.addCleanup(other.reset)
        player.load(clip["clip"])
        self.wait_frame(player)
        deck = player.reader.cache
        deck.task.result(timeout=6)
        self.assertIn(3, deck.images)
        self.assertLessEqual(deck.size, deck.LIMIT)
        other.load(clip["clip"])
        self.assertIs(deck, other.reader.cache)
        other.reset()
        self.assertFalse(deck.stop.is_set())

        started, release = Event(), Event()
        calls, shown = [], []
        ui_thread = get_ident()
        read = player.decoder.read
        def delayed(index, cancelled):
            calls.append((index, get_ident()))
            if index == 1:
                started.set()
                release.wait(2)
            return read(index, cancelled)

        player.shown.connect(lambda pix, n: shown.append(n))
        with patch.object(player.decoder, "read", delayed):
            player.seek(1)
            self.assertTrue(started.wait(1))
            self.assertNotEqual(calls[0][1], ui_thread)
            slider = player.position
            slider.setSliderDown(True)
            for index in [2, 0, 3, 1, 0, 2] * 20 + [3]:
                slider.setValue(index)
            player.scrub()
            self.assertTrue(player.pending)
            self.assertEqual(player.layer, 40)
            slider.setSliderDown(False)
            release.set()
            self.wait_frame(player)
            app.processEvents()
        self.assertEqual([item[0] for item in calls], [1, 3])
        self.assertTrue(shown and all(n == 3 for n in shown))
        self.assertEqual(player.index, 3)
        self.assertEqual(player.layer, 40)
        player.reset()
        self.assertTrue(deck.stop.is_set())
        self.assertFalse(deck.images)

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop dependencies")
    def test_seek_readonly_video_reopen_and_reject_false_anchor(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from a1risk.annotation_ui import Review
        from a1risk.dashboard import api, local_rows, public_row
        from a1risk.replay_ui import clip_for_row

        app = QApplication.instance() or QApplication([])
        self.collect()
        row = public_row(next(iter(local_rows(self.store))))
        clip = clip_for_row(self.store, row)["clip"]
        dlg = Review(None, row, {}, None, clip=clip)
        dlg.show()
        app.processEvents()
        self.wait_frame(dlg.replay)
        self.assertEqual(dlg.replay.layer, 37)
        self.assertFalse(dlg.model.link.isChecked())
        self.assertFalse(dlg.model.link.isEnabled())
        self.assertEqual(dlg.replay.by_layer[37], [0, 1])
        dlg.replay.local_pos.setValue(2)
        self.wait_frame(dlg.replay)
        self.assertEqual((dlg.replay.layer, dlg.replay.index), (37, 1))
        dlg.replay.local_pos.setValue(1)
        self.wait_frame(dlg.replay)
        dlg.replay.next.click()
        dlg.replay.next.click()
        self.wait_frame(dlg.replay)
        self.assertFalse(dlg.replay.local_pos.isEnabled())
        dlg.replay.target.setValue(39)
        dlg.replay.go.click()
        self.assertIn("没有留存", dlg.replay.hint.text())
        self.assertEqual(dlg.replay.layer, 38)
        self.assertFalse(dlg.take.isEnabled())
        dlg.replay.next.click()
        self.wait_frame(dlg.replay)
        self.assertEqual(dlg.replay.layer, 40)
        self.assertIn("39", dlg.replay.hint.text())
        dlg.take.click()
        dlg.toggle("spaghetti")
        QTest.mouseClick(dlg.canvas, Qt.LeftButton, pos=dlg.canvas.rect().center())
        dlg.replay.prev.click()
        self.wait_frame(dlg.replay)
        self.assertFalse(dlg.model.undo.isEnabled())
        dlg.layer.setValue(38)
        self.assertIsNone(dlg.onset)
        dlg.take.click()
        dlg.save()
        self.assertTrue(dlg.values)
        self.assertEqual(dlg.values["annotation"]["regions"], [])
        request = {"id": row["id"], "version": row["version"], **dlg.values}
        with self.assertRaises(ValueError):
            api(self.store, "review", {**request, "onset_frame": 0})
        api(self.store, "review", request)
        row = public_row(next(iter(local_rows(self.store))))
        self.assertEqual(row["onset_frame"], 2)
        second = Review(None, row, {}, None, clip=clip, index=row["onset_frame"])
        self.wait_frame(second.replay)
        self.assertEqual(second.replay.layer, 38)
        second.replay.next.click()
        self.wait_frame(second.replay)
        self.assertFalse(second.model.undo.isEnabled())
        second.reject()
