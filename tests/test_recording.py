import importlib.util
import io
import os
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1risk import recording as rec
from a1risk.store import open_store

MEDIA = all(importlib.util.find_spec(s) for s in ("PIL", "av"))


class ClockTests(unittest.TestCase):
    def test_resume_and_reconnect_require_a_current_layer_and_state(self):
        q = rec.Reports()
        q.refresh = Mock()
        q.put({"gcode_state": "RUNNING", "layer_num": 143, "subtask_id": "a"})
        epoch, segment = q.epoch, q.segment
        q.put({"gcode_state": "PAUSE", "layer_num": 143})
        q.put({"gcode_state": "RUNNING"})
        self.assertIsNone(q.snapshot(epoch))
        q.refresh.assert_called_once()
        q.put({"layer_num": 143})
        self.assertIsNone(q.snapshot(epoch, segment))
        self.assertEqual(q.snapshot(epoch)[1]["layer_num"], 143)
        q.put({"_metrics_reset": True})
        q.put({"layer_num": 144})
        self.assertIsNone(q.snapshot(epoch))
        q.put({"gcode_state": "RUNNING"})
        self.assertEqual(q.snapshot(epoch)[1]["layer_num"], 144)
        q.put({"_metrics_reset": True})
        q.put({"gcode_state": "RUNNING", "layer_num": 1})
        self.assertNotEqual(q.epoch, epoch)
        self.assertIsNone(q.snapshot(epoch))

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
        for event in ({"layer_num": 1}, {"task_id": "two"}, {"subtask_id": "two"}, {"gcode_state": "FINISH"},
                      {"gcode_state": "FAILED"}, {"connection": "closed"}):
            reports = rec.Reports()
            reports.put({"gcode_state": "RUNNING", "layer_num": 10, "task_id": "one", "subtask_id": "one"})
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

        def fake(host, ctx, code, received, *, on_stream):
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

    def test_network_loss_then_filament_pause_resumes_same_layer_and_archives(self):
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 78, "total_layer_num": 267})
        q.get()
        camera = rec.Camera(self.root, q, "local", None, "")
        calls = []

        def pictures(*args, received, on_stream):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                received()
                yield self.jpeg("red"), (96, 64)
                raise ssl.SSLEOFError("network dropped; private details")
            if len(calls) == 2:
                q.put({"layer_num": 143})
                received()
                yield self.jpeg("blue"), (96, 64)
                q.put({"gcode_state": "PAUSE"})
                q.put({"gcode_state": "RUNNING", "layer_num": 143})
                received()
                yield self.jpeg("black"), (96, 64)  # in flight on the old connection
            if len(calls) == 3:
                received()
                yield self.jpeg("green"), (96, 64)
                q.put({"layer_num": 267})
                received()
                yield self.jpeg("white"), (96, 64)
            q.put({"gcode_state": "FINISH"})

        with patch("a1risk.passive.pictures", pictures):
            camera.start(self.state)
            camera.thread.join(5)
            self.assertFalse(camera.thread.is_alive())
            camera.finish(self.store, self.state)
        frames = rec.timeline(self.store, self.state)
        self.assertEqual([x["layer"] for x in frames], [78, 143, 143, 267])
        self.assertEqual([bool(x.get("gap")) for x in frames], [False, True, True, False])
        self.assertEqual(self.state["camera_restarts"], 2)
        self.assertNotIn("private", str(self.state))
        self.assertEqual(self.state["camera_last_layer"], 267)

    def test_pause_breaks_blocked_socket_and_privacy_wins_over_retry(self):
        from a1risk import privacy
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 2})
        q.get()
        camera = rec.Camera(self.root, q, "local", None, "")
        bound, closed = threading.Event(), threading.Event()
        sock = Mock()
        sock.shutdown.side_effect = lambda _: closed.set()

        def blocked(*args, received, on_stream):
            if on_stream(sock):
                bound.set()
            closed.wait(3)
            received()
            yield self.jpeg("red"), (96, 64)

        with patch("a1risk.passive.pictures", blocked):
            camera.start(self.state)
            self.assertTrue(bound.wait(2))
            thread = camera.thread
            q.put({"gcode_state": "PAUSE"})
            q.get()
            camera.start(self.state)
            self.assertTrue(closed.wait(1))
            self.assertIs(thread, camera.thread)
            privacy.pause(self.root)
            q.put({"gcode_state": "RUNNING", "layer_num": 2})
            thread.join(2)
            camera.start(self.state)
            self.assertFalse(thread.is_alive())
            self.assertEqual(camera.count, 0)
            sock.shutdown.assert_called_once()

    def test_rapid_pause_resume_then_paused_disconnect_does_not_use_old_stamp(self):
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 143})
        q.get()
        camera = rec.Camera(self.root, q, "local", None, "")
        opened = []

        def pictures(*args, received, on_stream):
            opened.append(q.segment)
            received()
            yield self.jpeg("red" if len(opened) == 1 else "blue"), (96, 64)
            if len(opened) == 1:
                q.put({"gcode_state": "PAUSE"})
                q.put({"gcode_state": "RUNNING", "layer_num": 143})
                q.put({"gcode_state": "PAUSE"})
                q.put({"_metrics_reset": True})
                q.put({"gcode_state": "PAUSE", "layer_num": 143})
                received()
                yield self.jpeg("black"), (96, 64)
            else:
                q.put({"gcode_state": "FINISH"})

        with patch("a1risk.passive.pictures", pictures):
            camera.start(self.state)
            end = time.monotonic() + 3
            while "已暂停" not in camera.status and time.monotonic() < end:
                time.sleep(.01)
            self.assertIn("已暂停", camera.status)
            self.assertEqual(camera.count, 1)
            q.put({"gcode_state": "RUNNING", "layer_num": 143})
            camera.thread.join(3)
            camera.finish(self.store, self.state)
        self.assertEqual(len(opened), 2)
        frames = rec.timeline(self.store, self.state)
        self.assertEqual([r["layer"] for r in frames], [143, 143])
        self.assertTrue(frames[1]["gap"])

    def test_recovery_is_bound_to_original_video_and_does_not_invent_layers(self):
        from datetime import datetime, timedelta
        from a1risk.recovery import append_samples
        from a1risk.timelapse import playback_map, sd_appendix
        import av

        old_frames = self.collect()
        old = self.state["video"]
        t = datetime.fromisoformat(old_frames[-1]["time"]) + timedelta(minutes=10)
        with self.store.db:
            self.store.db.execute("UPDATE runs SET ended=?", ((t + timedelta(hours=1)).isoformat(),))
            self.store.db.executemany(
                "INSERT INTO layer_events(source,run,received_ms,layer,state) VALUES('local',1,?,?,'RUNNING')",
                [(round((t.timestamp()+offset)*1000), layer)
                 for offset, layer in [(-8, 42), (8, 42), (26, 43), (100, 43)]])
        samples = [(tp, tp, self.jpeg("green")) for tp in [t, t + timedelta(seconds=14), t + timedelta(seconds=60)]]
        with self.assertRaises(ValueError):
            append_samples(self.store, "local", 1, old, [(t, t + timedelta(hours=2), self.jpeg("red"))])
        self.assertEqual(self.store.db.execute("SELECT video FROM runs").fetchone()[0], old)
        new = append_samples(self.store, "local", 1, old, samples)
        row = self.store.db.execute("SELECT * FROM runs").fetchone()
        self.assertEqual(row["video"], new)
        self.assertNotEqual(new, old)
        self.assertEqual(rec.timeline(self.store, self.state), old_frames)
        self.assertFalse(rec.timeline(self.store, row))
        frames, _ = playback_map(self.store, row)
        self.assertEqual(frames[:4], old_frames)
        self.assertEqual([r["layer"] for r in frames[4:]], [42, None, None])
        self.assertTrue(all(r["basis"] == "ipcam" for r in frames[4:]))
        self.assertFalse(sd_appendix(self.store, {**dict(row), "run": 2}, row["video_ref"]))
        self.assertFalse(sd_appendix(self.store, row, "ipcam-append-v1:../bad"))
        with av.open(str(self.store.object_path(new))) as video:
            self.assertEqual(len(list(video.decode(video=0))), len(frames))
        with self.assertRaises(ValueError):
            append_samples(self.store, "local", 1, old, samples)

    def test_late_frame_notice_suppressed_during_pause(self):
        from a1risk import desktop
        live = {**self.state, "stage": "printing", "report": {"gcode_state": "RUNNING"},
                "camera_frames": 10, "camera_status": "直连抽帧中"}
        with patch.object(rec, "latest_preview", return_value={"time": "2020-01-01T12:00:00+08:00"}):
            self.assertIn("2 分钟", desktop.camera_warning(self.root, live))
            live["report"]["gcode_state"] = "PAUSE"
            self.assertEqual(desktop.camera_warning(self.root, live), "")
            live["report"]["gcode_state"] = "RUNNING"
            live["video_enabled"] = False
            self.assertEqual(desktop.camera_warning(self.root, live), "")

    def test_dead_thread_rearms_original_index_and_reports_missing_tail(self):
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 11})
        q.get()
        camera = rec.Camera(self.root, q, "local", None, "")
        sampler = rec.resume(rec.staging(self.root, self.state))
        sampler.accept(self.jpeg("red"), (96, 64), {"layer_num": 10}, 1)
        camera.job = self.state["source"], self.state["run"]
        camera.thread = threading.Thread(target=lambda: None)
        camera.thread.start()
        camera.thread.join()

        def pictures(*args, received, on_stream):
            received()
            yield self.jpeg("blue"), (96, 64)
            q.put({"gcode_state": "FINISH", "layer_num": 14})

        with patch("a1risk.passive.pictures", pictures):
            camera.start(self.state)
            camera.thread.join(3)
            self.state["report"] = {"layer_num": 14}
            camera.finish(self.store, self.state)
        frames = rec.timeline(self.store, self.state)
        self.assertEqual([x["layer"] for x in frames], [10, 11])
        self.assertTrue(frames[-1]["gap"])
        self.assertIn("第 11 层", self.state["camera_status"])

    def test_index_write_failure_allows_next_frame_without_overwriting_existing_jpegs(self):
        sampler = rec.resume(rec.staging(self.root, self.state))
        rgb = self.jpeg("blue")
        report = {"layer_num": 24}
        path = sampler.folder / "00001_层24.jpg"
        real_open = Path.open

        def short_write(file, *args, **kwargs):
            handle = real_open(file, *args, **kwargs)
            if file.suffix == ".jsonl":
                write = handle.write
                handle.write = lambda data: write(data[:2])
            return handle

        with patch.object(Path, "open", short_write), self.assertRaises(OSError):
            sampler.accept(rgb, (96, 64), report, 0)
        self.assertFalse(path.exists())
        self.assertEqual(rec.resume(sampler.folder).count, 0)
        self.assertTrue(sampler.accept(rgb, (96, 64), report, 10))
        self.assertEqual(path.read_bytes(), rgb)
        self.assertEqual(rec.resume(sampler.folder).count, 1)

    def test_watchdog_wakes_stalled_stream_without_a_second_writer(self):
        q = rec.Reports()
        q.put({"gcode_state": "RUNNING", "layer_num": 3})
        q.get()
        camera = rec.Camera(self.root, q, "local", None, "")
        bound, unblock = threading.Event(), threading.Event()
        sock = Mock()
        sock.shutdown.side_effect = lambda _: unblock.set()

        def hang(*args, received, on_stream):
            if on_stream(sock):
                bound.set()
            unblock.wait(3)
            q.put({"gcode_state": "FINISH"})
            raise EOFError
            yield

        with patch("a1risk.passive.pictures", hang):
            camera.start(self.state)
            self.assertTrue(bound.wait(2))
            thread = camera.thread
            camera.last_received -= rec.STREAM_TIMEOUT + 1
            camera.start(self.state)
            self.assertTrue(unblock.wait(1))
            thread.join(2)
            self.assertIs(thread, camera.thread)
            self.assertFalse(thread.is_alive())
            sock.shutdown.assert_called_once()

    def test_privacy_guard_prevents_camera(self):
        from a1risk.privacy import pause
        pause(self.root)
        camera = rec.Camera(self.root, rec.Reports(), "local", None, "")
        camera.start(self.state)
        self.assertIsNone(camera.thread)
        self.assertFalse(rec.staging(self.root, self.state).exists())

    @unittest.skipUnless(importlib.util.find_spec("pywintypes"), "Windows recorder")
    def test_recorder_survives_pause_and_reconnect_during_slow_storage(self):
        from types import SimpleNamespace
        from a1risk import acceptance

        args = SimpleNamespace(metadata=self.root, data=self.root, live=True, studio_watch=False,
                               no_video=False, host="local", ca=None)
        client, finished = Mock(), threading.Event()
        connections = []

        def telemetry(host, serial, code, ctx, events):
            client.events = events
            events.put({"gcode_state": "RUNNING", "subtask_id": "job", "layer_num": 143,
                        "total_layer_num": 267, "spd_mag": 100})
            return client

        def images(*args, received, on_stream):
            q = client.events
            connections.append(q.segment)
            if len(connections) == 1:
                received()
                yield self.jpeg("red"), (96, 64)
                q.put({"gcode_state": "PAUSE", "layer_num": 143})
                q.put({"_metrics_reset": True})
                q.put({"gcode_state": "RUNNING", "subtask_id": "job", "layer_num": 143, "spd_mag": 133})
                received()
                yield self.jpeg("black"), (96, 64)
            else:
                received()
                yield self.jpeg("blue"), (96, 64)
                q.put({"layer_num": 267})
                received()
                yield self.jpeg("white"), (96, 64)
                q.put({"gcode_state": "FINISH", "layer_num": 267})
                finished.set()

        def baseline(*args):
            self.assertTrue(finished.wait(5))
            return {}, None

        def offline(*args):
            if self.store.db.execute("SELECT 1 FROM runs WHERE video IS NOT NULL").fetchone():
                (self.root / "停止设备采集").touch()
            raise OSError("storage unavailable")

        with (patch.object(acceptance, "credentials", return_value=("serial", "", None)),
              patch.object(acceptance, "telemetry", telemetry),
              patch.object(acceptance, "live_baseline", baseline),
              patch.object(acceptance, "Storage", offline),
              patch("a1risk.passive.pictures", images)):
            acceptance.monitor(args)
        jobs = list(self.store.db.execute("SELECT * FROM runs WHERE source!='local'"))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["state"], "completed")
        frames = rec.timeline(self.store, jobs[0])
        self.assertEqual([r["layer"] for r in frames], [143, 143, 267])
        self.assertTrue(frames[1]["gap"])
        self.assertEqual(frames[1]["speed_pct"], 133)
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT state FROM layer_events ORDER BY id")],
                         ["RUNNING", "PAUSE", "RUNNING", "RUNNING"])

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

        def pictures(host, ctx, code, received, *, on_stream):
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
    def test_switch_review_entries_seeks_each_exact_frame_and_edits_independently(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from a1risk.annotation_ui import Review
        from a1risk.dashboard import api, local_rows, public_row
        from a1risk.replay_ui import clip_for_row

        app = QApplication.instance() or QApplication([])
        self.collect()
        row = public_row(next(iter(local_rows(self.store))))
        clip = clip_for_row(self.store, row)["clip"]
        dlg = Review(None, row, {}, None, clip=clip)
        self.addCleanup(dlg.deleteLater)
        self.wait_frame(dlg.replay)
        self.assertFalse(hasattr(dlg, "take"))
        self.assertFalse(hasattr(dlg.model, "assign"))
        self.assertIn("第 37 层", dlg.add_entry.text())
        dlg.add_entry.click()
        dlg.add_entry.click()  # Reuse the initial draft, also on an accidental double-click.
        self.assertEqual((len(dlg.entries), dlg.layer.value(), dlg.onset), (1, 37, 0))
        dlg.options["warp"].click()
        dlg.replay.seek(2)
        self.assertFalse(dlg.add_entry.isEnabled())
        self.wait_frame(dlg.replay)
        self.assertEqual((dlg.layer.value(), dlg.onset), (37, 0))
        dlg.add_entry.click()
        self.assertEqual((len(dlg.entries), dlg.layer.value(), dlg.onset, dlg.issues), (2, 38, 2, []))
        dlg.options["shift"].click()
        dlg.save()
        request = dict(id=row["id"], version=row["version"], **dlg.values)
        entries = request["annotation"]["entries"]
        self.assertEqual([(e["layer"], e["onset_frame"]) for e in entries], [(37, 0), (38, 2)])
        entries[1]["onset_frame"] = 0
        with self.assertRaisesRegex(ValueError, "第 2 条"):
            api(self.store, "review", request)
        entries[1]["onset_frame"] = 2
        api(self.store, "review", request)
        saved = public_row(next(iter(local_rows(self.store))))
        dlg = Review(None, saved, {}, None, clip=clip, index=3)
        self.addCleanup(dlg.deleteLater)
        self.wait_frame(dlg.replay)
        self.assertEqual(dlg.replay.index, 0)
        dlg.entry_list.setCurrentRow(1)
        self.wait_frame(dlg.replay)
        self.assertEqual((dlg.replay.index, dlg.onset, dlg.layer.value()), (2, 2, 38))
        dlg.layer.setValue(40)
        self.assertIsNone(dlg.onset)
        dlg.entry_list.setCurrentRow(0)
        self.wait_frame(dlg.replay)
        self.assertEqual((dlg.replay.index, dlg.onset), (0, 0))
        dlg.replay.target.setMaximum(38)
        dlg.entry_list.setCurrentRow(1)
        self.wait_frame(dlg.replay)
        self.assertEqual(dlg.replay.index, 3)  # An entry's layer must not be clamped to layer 38.
        dlg.layer.setValue(48)
        dlg.entry_list.setCurrentRow(0)
        self.wait_frame(dlg.replay)
        dlg.entry_list.setCurrentRow(1)
        self.assertIn("第 48 层没有留存", dlg.replay.hint.text())
        self.assertEqual(dlg.position_for_entry(), (48, None))
        dlg.save()
        self.assertEqual([e["onset_frame"] for e in dlg.values["annotation"]["entries"]], [0, None])
        app.processEvents()

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop dependencies")
    def test_click_freezes_displayed_frame_and_missing_layer_never_reuses_it(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QMenu
        from a1risk.annotation_ui import Review
        from a1risk.dashboard import local_rows, public_row
        from a1risk.replay_ui import clip_for_row

        app = QApplication.instance() or QApplication([])
        self.collect()
        row = public_row(local_rows(self.store)[0])
        dlg = Review(None, row, {}, None, clip=clip_for_row(self.store, row)["clip"])
        self.addCleanup(dlg.deleteLater)
        dlg.show()
        app.processEvents()
        self.wait_frame(dlg.replay)
        dlg.replay.toggle()
        dlg.replay.tick()
        self.assertTrue(dlg.replay.play_step)
        dlg.add_entry.click()
        self.assertFalse(dlg.replay.pending)
        self.assertEqual((dlg.onset, dlg.layer.value()), (0, 37))
        dlg.options["warp"].click()
        dlg.replay.next.click()
        self.wait_frame(dlg.replay)
        dlg.add_entry.click()
        dlg.options["shift"].click()
        self.assertEqual((dlg.onset, dlg.layer.value()), (1, 37))
        self.assertEqual(len(dlg.entries), 2)
        target = dlg.replay.target
        target.setFocus()
        target.selectAll()
        QTest.keyClicks(target, "39")
        self.assertEqual(dlg.replay.index, 1)
        QTest.keyClick(target, Qt.Key_Return)
        self.assertEqual(dlg.position_for_entry(), (39, None))
        dlg.add_entry.click()
        dlg.options["support"].click()
        self.assertEqual((dlg.layer.value(), dlg.onset), (39, None))
        target.setValue(40)
        self.wait_frame(dlg.replay)
        point = dlg.entry_list.visualItemRect(dlg.entry_list.item(1)).center()

        class PickCorrection(QMenu):
            def exec(self, *_):
                return self.actions()[0]

        with patch("a1risk.annotation_ui.QMenu", PickCorrection):
            QTest.mousePress(dlg.entry_list.viewport(), Qt.RightButton, pos=point)
            self.assertEqual(dlg.entry_index, 2)
            dlg.entry_menu(point)
            QTest.mouseRelease(dlg.entry_list.viewport(), Qt.RightButton, pos=point)
        self.assertEqual((dlg.entry_index, dlg.onset, dlg.layer.value()), (1, 3, 40))
        dlg.save()
        self.assertEqual([(e["layer"], e["onset_frame"], e["issues"]) for e in dlg.values["annotation"]["entries"]],
                         [(37, 0, ["warp"]), (40, 3, ["shift"]), (39, None, ["support"])])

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
        self.assertFalse(hasattr(dlg.replay, "go"))
        self.assertIn("没有留存", dlg.replay.hint.text())
        self.assertEqual(dlg.replay.layer, 38)
        self.assertEqual(dlg.position_for_entry(), (39, None))
        self.assertNotIn("此帧", dlg.add_entry.text())
        dlg.replay.next.click()
        self.wait_frame(dlg.replay)
        self.assertEqual(dlg.replay.layer, 40)
        self.assertIn("39", dlg.replay.hint.text())
        dlg.add_entry.click()
        dlg.toggle("spaghetti")
        QTest.mouseClick(dlg.canvas, Qt.LeftButton, pos=dlg.canvas.rect().center())
        dlg.replay.prev.click()
        self.wait_frame(dlg.replay)
        self.assertFalse(dlg.model.undo.isEnabled())
        dlg.layer.setValue(38)
        self.assertIsNone(dlg.onset)
        dlg.correct_entry(0, *dlg.position_for_entry())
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
