"""Exercise device tools against temporary profiles and stubbed network operations."""

import json
import tempfile
import unittest
import importlib.util

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from a1risk import ai_devices, bambu_cloud, desktop, fleet_recorders, privacy, studio_pairing


class DeviceToolsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.write_state(self.root, "192.168.71.1")
        self.other = desktop.new_profile(self.root, "192.168.71.2")
        self.other_id = self.other.name
        self.write_state(self.other, "192.168.71.2", "studio-121212121212")
        self.recorders = Mock(spec=fleet_recorders.Recorders)
        self.recorders.pending, self.recorders.editing = {}, set()
        self.recorders.status.return_value = ""
        self.cameras = Mock()
        self.cameras.windows = {}
        self.window = SimpleNamespace(
            root=self.root, recorders=self.recorders, cameras=self.cameras, busy=False, exiting=False,
            refresh=Mock(), update_identity=Mock(), restore=Mock(), dispatch=Mock(), pair=Mock(),
        )
        self.discover = self.enterContext(patch.object(desktop, "discover", side_effect=self.device_snapshot))

    @staticmethod
    def write_state(path, host, source="studio-111111111111"):
        (path / "连续采集.json").write_text(
            json.dumps({"host": host, "source": source, "test_secret": "not-in-the-api"}),
            encoding="utf-8",
        )

    def device_snapshot(self, path, *, fleet=False, live=None):
        if fleet:
            return {"fleet": [
                (p, desktop.state(p)["host"], False, "printing", 42, True, "42%")
                for p in desktop.profiles(path)
            ]}
        return {
            "host": desktop.state(path)["host"], "running": False,
            "cloud": (path / bambu_cloud.SESSION).is_file(), "ca": "private-cert-path",
            "paused": privacy.paused(path), "paired_lan": True, "recorder_version": "",
            "stage": "ready", "progress": 42, "progress_text": "42%",
            "error": "private-recorder-error", "watch": True, "video_enabled": False,
        }

    def call(self, tool, **args):
        return ai_devices.ai_call(self.window, tool, args)

    def test_catalog_exposes_closed_structured_inputs(self):
        catalog = {spec["name"]: spec for spec in ai_devices.ai_tools()}
        self.assertEqual(len(catalog), len(ai_devices.ai_tools()))
        for spec in catalog.values():
            self.assertIn(spec["mode"], {"read", "write", "confirm"})
            self.assertEqual(spec["inputSchema"]["type"], "object")
            self.assertFalse(spec["inputSchema"]["additionalProperties"])
            self.assertTrue(set(spec["inputSchema"]["required"]) <= spec["inputSchema"]["properties"].keys())
        self.assertTrue(catalog["devices.list"]["worker"])
        self.assertEqual(catalog["collector.start"]["mode"], "confirm")
        self.assertEqual(catalog["bambu.open_account"]["inputSchema"]["properties"], {})
        with self.assertRaisesRegex(ValueError, "设备接口参数无效"):
            self.call("devices.edit_pairing", code="ABCD1234")
        with self.assertRaisesRegex(ValueError, "设备接口参数无效"):
            self.call("collector.set_auto_retry", enabled="false")

    def test_read_list_and_selected_device_return_only_public_fields(self):
        self.window.root = self.other
        listed = self.call("devices.list")["devices"]
        self.assertEqual([r["device_id"] for r in listed], ["main", self.other_id])
        self.assertEqual([r["current"] for r in listed], [False, True])
        self.assertEqual(self.call("devices.get")["device_id"], self.other_id)
        main = self.call("devices.get", device_id="main")
        self.assertEqual(main["address_or_label"], "192.168.71.1")
        self.assertTrue(main["has_error"])
        self.assertTrue(main["has_trusted_ca"])
        serialized = json.dumps([listed, main], allow_nan=False)
        for secret in ("not-in-the-api", "private-recorder-error", "private-cert-path", "studio-111111111111"):
            self.assertNotIn(secret, serialized)
        with self.assertRaisesRegex(ValueError, "设备已变化"):
            self.call("devices.get", device_id="../other")

    def test_add_and_rename_only_touch_selected_profile(self):
        created = self.call("devices.add", ipv4="192.168.71.3")
        created_path = self.root / "多机" / created["device_id"]
        self.assertTrue(created_path.is_dir())
        self.call("devices.rename", device_id=created["device_id"], name="测试机")
        self.assertEqual(desktop.profile_alias(created_path), "测试机")
        self.assertEqual(desktop.profile_alias(self.root), "")
        self.call("devices.rename", device_id=created["device_id"], name="")
        self.assertEqual(desktop.profile_alias(created_path), "")
        with self.assertRaisesRegex(ValueError, "已在列表"):
            self.call("devices.add", ipv4="192.168.71.3")

    def test_sync_uses_selected_device_without_opening_the_edit_form(self):
        with (patch.object(desktop, "update_pairing", return_value={"host": "192.168.71.5"}) as sync,
              patch.object(ai_devices, "edit_pairing") as show):
            result = self.call("devices.sync_studio_pairing", device_id=self.other_id)
        show.assert_not_called()
        sync.assert_called_once_with(self.other, "192.168.71.2", previous_host="192.168.71.2", studio=True)
        self.assertEqual(result, {"device_id": self.other_id, "updated": True, "address": "192.168.71.5"})
        self.call("devices.set_auto_studio_sync", device_id=self.other_id, enabled=True)
        self.assertTrue(studio_pairing.enabled(self.other, "studio-121212121212"))
        self.assertFalse((self.root / studio_pairing.AUTO).exists())

    def test_start_resumes_explicit_target_once_without_prompt(self):
        privacy.pause(self.other)

        def request(path, *, resume):
            self.assertTrue(resume)
            self.recorders.pending[path] = object()

        self.recorders.request.side_effect = request
        with patch("a1risk.portable.confirm", side_effect=AssertionError("unexpected prompt")):
            result = self.call("collector.start", device_id=self.other_id)
            with self.assertRaisesRegex(ValueError, "正在启动"):
                self.call("collector.start", device_id=self.other_id)
        self.assertTrue(result["submitted"])
        self.recorders.request.assert_called_once_with(self.other, resume=True)
        self.assertTrue(privacy.paused(self.other))

    def test_cloud_start_stop_and_local_logout_are_direct_and_device_scoped(self):
        session = self.root / bambu_cloud.SESSION
        other = self.other / bambu_cloud.SESSION
        for file in (session, other):
            file.write_bytes(b"offline-fixture")
        with (patch("a1risk.portable.confirm", side_effect=AssertionError("unexpected prompt")),
              patch.object(ai_devices, "Account", side_effect=AssertionError("unexpected dialog"))):
            self.call("collector.start")
            self.recorders.request.assert_called_once_with(self.root, resume=False)
            self.call("collector.stop")
            self.assertTrue(privacy.paused(self.root))
            self.assertTrue(self.call("bambu.remove_local_session")["removed"])
            self.assertFalse(self.call("bambu.remove_local_session")["removed"])
        self.assertFalse(session.exists())
        self.assertTrue(other.exists())
        self.assertFalse(privacy.paused(self.other))

    def test_start_with_options_uses_saved_pairing_and_native_background_operation(self):
        studio_pairing.set_enabled(self.root, desktop.state(self.root)["source"], True)
        result = self.call("collector.start_with_options", watch_slices=False, record_video=True)
        self.assertTrue(result["submitted"])
        action, params, _callback, _message = self.window.dispatch.call_args.args
        self.assertEqual(action, "connect")
        self.assertEqual(params, {"host": "192.168.71.1", "previous_host": "192.168.71.1",
                                  "code": "", "certificate": "private-cert-path",
                                  "watch": False, "video": True, "use_studio": True})
        self.assertNotIn("private-cert-path", json.dumps(result))

    def test_retry_setting_and_stop_are_per_device(self):
        self.call("collector.set_auto_retry", device_id=self.other_id, enabled=True)
        self.assertTrue(fleet_recorders.configured(self.other))
        self.assertFalse(fleet_recorders.configured(self.root))
        self.call("collector.stop", device_id=self.other_id)
        self.assertTrue(privacy.paused(self.other))
        self.assertTrue((self.other / privacy.STOP).is_file())
        self.assertTrue((self.other / privacy.SPOOL).is_file())
        self.assertFalse(privacy.paused(self.root))
        self.assertTrue(fleet_recorders.configured(self.other))

    def test_camera_open_is_idempotent_and_cannot_start_while_cloud_connected(self):
        viewer = Mock(stream=SimpleNamespace(done=Event()))
        self.cameras.windows[self.other] = viewer
        self.assertTrue(self.call("camera.open", device_id=self.other_id)["preview_open"])
        self.cameras.toggle.assert_not_called()
        self.call("camera.close", device_id=self.other_id)
        viewer.close.assert_called_once_with()
        del self.cameras.windows[self.other]
        (self.other / bambu_cloud.SESSION).write_bytes(b"example-encrypted-session")
        with self.assertRaisesRegex(ValueError, "云端连接不提供相机"):
            self.call("camera.open", device_id=self.other_id)
        self.cameras.toggle.assert_not_called()
        result = self.call("bambu.account_status", device_id=self.other_id)
        self.assertEqual(result, {"device_id": self.other_id, "cloud_connected": True})


    def test_camera_batch_binds_all_before_open_and_never_returns_pixels(self):
        main, other = "studio-111111111111", "studio-121212121212"
        for keys in ([main, main], [main, "studio-aaaaaaaaaaaa"], [main, 17], [], [main] * 5):
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                self.call("camera.open", queue_device_ids=keys)
        with self.assertRaises(ValueError):
            self.call("camera.open", queue_device_ids=[main], device_id="main")
        self.cameras.toggle.assert_not_called()

        def toggle(w, profile, running, **kwargs):
            self.cameras.windows[profile] = SimpleNamespace(
                stream=SimpleNamespace(done=Event()), frame_received=None, pix=b"secret frame", close=Mock())
        self.cameras.toggle.side_effect = toggle
        rows = self.call("camera.open", queue_device_ids=[other, main])["items"]
        self.assertEqual([r["queue_device_id"] for r in rows], [other, main])
        self.assertTrue(all(x["stream_state"] == "connecting" for x in rows))
        self.assertNotIn("secret", str(rows))
        self.call("camera.open", queue_device_ids=[other, main])
        self.assertEqual(self.cameras.toggle.call_count, 2)
        self.call("camera.close", queue_device_ids=[other])
        self.cameras.windows[self.root].close.assert_not_called()
        self.cameras.windows[self.other].close.assert_called_once()

    def test_camera_batch_reports_partial_availability(self):
        self.cameras.toggle.side_effect = ValueError("192.168.0.1 private error")
        rows = self.call("camera.open", queue_device_ids=["studio-111111111111", "studio-121212121212"])["items"]
        self.assertEqual([row["stream_state"] for row in rows], ["blocked"] * 2)
        self.assertNotIn("private", str(rows))
        self.assertNotIn("192.168", str(rows))

    def test_camera_status_tracks_frame_age_and_disconnect(self):
        stream = SimpleNamespace(done=Event(), message="设备连接已断开")
        viewer = SimpleNamespace(stream=stream, frame_received=None, pix=b"private-frame")
        self.cameras.windows[self.other] = viewer

        with patch.object(ai_devices, "time", SimpleNamespace(monotonic=lambda: 100)):
            for receipt, expected, ready, age in (
                (None, "connecting", False, None),
                (96, "live", True, 4000),
                (94, "stale", False, 6000),
            ):
                with self.subTest(state=expected):
                    viewer.frame_received = receipt
                    result = self.call("camera.status", device_id=self.other_id)
                    self.assertTrue(result["preview_open"])
                    self.assertEqual(result["stream_state"], expected)
                    self.assertIs(result["frame_ready"], ready)
                    self.assertEqual(result["frame_age_ms"], age)
                    self.assertNotIn("private-frame", json.dumps(result))

            viewer.frame_received = 99
            stream.done.set()
            ended = self.call("camera.status", device_id=self.other_id)

        self.assertEqual(ended["stream_state"], "ended")
        self.assertFalse(ended["preview_open"])
        self.assertFalse(ended["frame_ready"])
        self.assertIsNone(ended["frame_age_ms"])
        self.assertEqual(ended["reason"], stream.message)

    def test_camera_open_resolves_queue_identity_and_returns_window_status_only(self):
        from a1risk.plugin_ui import PluginContext

        viewer = SimpleNamespace(
            stream=SimpleNamespace(done=Event()), frame_received=None, pix=b"private-frame",
        )

        def open_view(_window, path, _running, *, interactive):
            self.assertFalse(interactive)
            self.cameras.windows[path] = viewer

        self.cameras.toggle.side_effect = open_view
        queue_id = desktop.state(self.other)["source"]
        context = PluginContext(self.window, "a1_print_queue", api=2)
        result = context.open_idle_camera(queue_id)

        self.cameras.toggle.assert_called_once_with(self.window, self.other, False, interactive=False)
        self.assertEqual(result, {
            "preview_open": True, "frame_ready": False, "frame_age_ms": None,
            "stream_state": "connecting", "reason": None,
        })
        status = self.call("camera.status", queue_device_id=queue_id)
        self.assertEqual(status["device_id"], self.other_id)
        self.assertEqual(status["next_tool"], "camera.status")

    def test_camera_rejects_invalid_conflicting_or_nonunique_queue_identity(self):
        queue_id = desktop.state(self.other)["source"]
        for args, message in (
            ({"queue_device_id": "studio-not-a-hash"}, "有效的"),
            ({"device_id": self.other_id, "queue_device_id": queue_id}, "只传一个"),
            ({"queue_device_id": "studio-aaaaaaaaaaaa"}, "没有唯一对应"),
        ):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                self.call("camera.open", **args)

        duplicate = desktop.new_profile(self.root, "192.168.71.3")
        self.write_state(duplicate, "192.168.71.3", queue_id)
        with self.assertRaisesRegex(ValueError, "没有唯一对应"):
            self.call("camera.open", queue_device_id=queue_id)
        self.cameras.toggle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
