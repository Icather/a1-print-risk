import io
import json
import os
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_pipeline import sliced

from a1risk import bambu_cloud as cloud
from a1risk import desktop, manual_slice, privacy, public_data
from a1risk.acceptance import ready_for_review, video_baseline
from a1risk.contributions import (
    canonical,
    init,
    key,
    local_rows,
    prepare,
    receive,
    received_rows,
    validate,
)
from a1risk.dashboard import api, public_row
from a1risk.store import open_store

FAKE = "039ABCDEFGHIJKL"
SESSION = {"serial": FAKE, "user": "u_1", "token": "synthetic-session", "region": "cn"}


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(open_store(self.root))
        init(self.store)
        self.live = {"stage": "ready", "source": cloud.source(FAKE), "report": {}}

    def report(self, **fields):
        cloud.update(self.store, self.live, fields)

    def row(self):
        return public_row(local_rows(self.store)[0])

    def complete(self):
        self.report(gcode_state="RUNNING", mc_percent=3, task_hash="abc")
        self.report(gcode_state="FINISH", mc_percent=100, task_hash="abc")

    def bind_slice(self):
        path = self.root / "private-name.gcode"
        path.write_bytes(
            b"; printer_model = Bambu Lab A1\n; total layer number: 30\n; max_z_height: 6.0\n; total filament weight [g]: 12.5\nG1 X1\n"
        )
        row = self.row()
        digest = manual_slice.inspect(path)[1]["gcode_sha256"]
        manual_slice.attach(
            self.store, path=path, plate=1, toolpath=digest, selected=row["id"], version=row["version"]
        )

    def test_no_media_confirm_each_result_and_every_training_path(self):
        self.complete()
        self.bind_slice()
        row = self.row()
        self.assertTrue(row["has_slice"])
        self.assertFalse(row["video"])
        for value in (False, 1, None, "yes"):
            with self.assertRaises(ValueError):
                api(
                    self.store,
                    "review",
                    {**row, "label": "visibly_complete", "confirmed_without_video": value},
                )
        self.assertIsNone(prepare(self.store))
        self.assertFalse(list(self.store.dataset()))
        api(self.store, "review", {**row, "label": "visibly_complete", "confirmed_without_video": True})
        self.assertEqual(len(list(self.store.dataset())), 1)
        packet = prepare(self.store)
        self.assertEqual(packet["format"], "a1risk/3")
        data = packet["records"][0]["data"]
        self.assertIs(data["confirmed_without_video"], True)
        self.assertIsNone(data["recording"])
        self.assertNotIn("private-name", canonical(packet).decode())
        public_data.encode(packet)
        with self.assertRaises(ValueError):
            api(
                self.store,
                "review",
                {"id": row["id"], "version": self.row()["version"], "label": "visible_failure"},
            )
        api(self.store, "review", {**self.row(), "label": "unknown"})
        self.assertFalse(self.row()["usable"])
        self.assertIsNone(prepare(self.store)["records"][0]["data"])
        self.assertFalse(list(self.store.dataset()))

    def test_external_interruption_excluded_from_all_local_training_paths(self):
        from a1risk.__main__ import export_dataset

        self.complete()
        self.bind_slice()
        api(self.store, "review", {
            **self.row(), "label": "visible_failure", "confirmed_without_video": True,
            "custom_issue": "换料长暂停后错层", "annotation": {
                "issues": ["shift", "other"], "layer": None, "regions": []
            },
        })
        self.assertEqual([r["target"] for r in self.store.dataset()], [1])
        api(self.store, "exclude", {**self.row(), "value": True})
        row = self.row()
        self.assertEqual(row["label"], "visible_failure")
        self.assertEqual(row["reason"], "shift")
        self.assertIsNone(row["annotation"]["layer"])
        self.assertTrue(row["excluded"])
        self.assertFalse(list(received_rows(self.store, with_local=True)))
        self.assertIsNone(prepare(self.store))
        self.assertEqual(self.store.stats()["eligible_reviewed_runs"], 0)
        for include_vision in (True, False):
            self.assertFalse(list(self.store.dataset(include_vision)))
            self.assertEqual(export_dataset(self.store, include_vision)["samples"], 0)
        api(self.store, "exclude", {**row, "value": False})
        self.assertEqual([r["target"] for r in self.store.dataset()], [1])
        self.assertEqual(len(list(received_rows(self.store, with_local=True))), 1)

    def test_old_unconfirmed_labels_kept_but_excluded(self):
        self.complete()
        self.bind_slice()
        raw = local_rows(self.store)[0]
        with self.store.db as db:
            db.execute(
                "INSERT INTO observations(source,run,origin,method,label,evidence) VALUES(?,?,'human','legacy','visibly_complete','{}')",
                (raw["source"], raw["run"]),
            )
        self.assertEqual(self.row()["label"], "visibly_complete")
        self.assertEqual(self.row()["status"], "无录像 · 待本人确认")
        self.assertFalse(list(self.store.dataset()))
        self.assertIsNone(prepare(self.store))
        api(
            self.store,
            "review",
            {**self.row(), "label": "visible_failure", "confirmed_without_video": True},
        )
        old = prepare(self.store)
        del old["records"][0]["data"]["confirmed_without_video"]
        del old["signature"]
        old["signature"] = key(self.store).sign(canonical(old)).hex()
        with self.assertRaises(ValueError):
            validate(old)
        del old["signature"]
        old["format"] = "a1risk/1"
        old["signature"] = key(self.store).sign(canonical(old)).hex()
        receive(self.store, old, trusted_file=True)
        self.assertFalse(list(received_rows(self.store)))
        with self.assertRaises(ValueError):
            public_data.encode(old)

    def test_missing_video_never_requires_camera(self):
        ftp = Mock()
        self.assertIsNone(video_baseline(ftp, False))
        ftp.timelapses.assert_not_called()
        ftp.timelapses.side_effect = PermissionError()
        self.assertIsNone(video_baseline(ftp, True))
        self.assertTrue(ready_for_review({"package": "x", "before_video": None}, 0))
        self.assertFalse(ready_for_review({"package": "x", "before_video": {}}, 1))
        self.assertTrue(ready_for_review({"package": "x", "before_video": {}}, 120))
        self.assertTrue(ready_for_review({"package": "x", "before_video": {}}, 2, True))

    def test_pause_stops_writes_and_does_not_bridge_tasks(self):
        self.report(gcode_state="RUNNING", task_hash="one")
        (self.root / "连续采集.json").write_text(json.dumps(self.live), encoding="utf-8")
        api(self.store, "stop", {})
        self.assertTrue(privacy.paused(self.root))
        self.assertTrue((self.root / "停止切片监听").exists())
        self.assertTrue((self.root / "停止设备采集").exists())
        self.report(gcode_state="FINISH")
        self.assertEqual(self.row()["state"], "printing")
        with self.assertRaises(InterruptedError):
            self.store.put(io.BytesIO(b"private"), recording=True)
        self.assertFalse(list(self.store.objects.rglob("*")))
        privacy.resume(self.store)
        self.assertFalse(privacy.paused(self.root))
        self.assertNotIn("run", desktop.state(self.root))
        self.assertEqual(self.row()["state"], "interrupted")

    def test_manual_multiplate_stale_selection_is_rejected(self):
        self.complete()
        path = self.root / "sample.3mf"
        path.write_bytes(sliced((3, 4)))
        digest = manual_slice.inspect(path)[4]["gcode_sha256"]
        row = self.row()
        params = {
            "path": path,
            "plate": 4,
            "selected": row["id"],
            "version": row["version"],
            "toolpath": digest,
        }
        with self.assertRaises(ValueError):
            manual_slice.attach(self.store, **{**params, "plate": 3})
        manual_slice.attach(self.store, **params)
        self.assertEqual(self.row()["plate"], 4)
        with self.assertRaises(ValueError):
            manual_slice.attach(self.store, **params)

    def test_cloud_account_filters_secrets_and_wrong_device_models(self):
        with patch.object(cloud, "request") as req:
            cloud.send_code("cn", "13800000000")
            self.assertEqual(req.call_args.args[1], cloud.SMS)
            cloud.send_code("global", "example@example.com")
            self.assertEqual(req.call_args.args[1], cloud.EMAIL)
            req.side_effect = [
                {"accessToken": "synthetic-session"},
                {"uid": 1},
                {
                    "devices": [
                        {"dev_id": FAKE, "online": True, "dev_access_code": "never-copy"},
                        {"dev_id": "030ABCDEFGHIJKL"},
                    ]
                },
            ]
            result = cloud.login("cn", "example@example.com", "123456")
            self.assertEqual(result, [("A1", True, SESSION)])
            self.assertNotIn("never-copy", str(result))
        with self.assertRaises(ValueError):
            cloud.validate_account("global", "13800000000")

    def test_only_subscribes_to_selected_printer_no_camera_or_commands(self):
        q = queue.Queue()
        with patch("paho.mqtt.client.Client"):
            client = cloud.subscribe(SESSION, q)
            client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
            topic = "device/" + FAKE + "/report"
            client.subscribe.assert_called_once_with(topic)
            client.publish.assert_not_called()
            self.assertEqual(client.connect_async.call_args.args, ("cn.mqtt.bambulab.com", 8883))
            msg = SimpleNamespace(
                topic=topic,
                retain=False,
                payload=json.dumps(
                    {
                        "print": {
                            "mc_percent": 15,
                            "gcode_state": "RUNNING",
                            "subtask_id": "1234",
                            "subtask_name": "secret",
                            "gcode_file": "private.gcode",
                        }
                    }
                ).encode(),
            )
            client.on_message(client, None, msg)
            event = q.get_nowait()
            self.assertEqual(set(event), {"mc_percent", "gcode_state", "task_hash"})
            self.assertNotIn("secret", str(event))
            msg.topic = "device/another/report"
            client.on_message(client, None, msg)
            self.assertTrue(q.empty())
        self.report(gcode_state="FINISH")
        self.assertFalse(local_rows(self.store))
        self.complete()
        self.report(gcode_state="FINISH")
        self.assertEqual(len(local_rows(self.store)), 1)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_encrypted_account_binding_is_opt_in_and_reuses_library(self):
        with patch("a1risk.desktop.discover", return_value={"running": False}):
            root = cloud.attach(self.root, SESSION)
            self.assertEqual(cloud.credentials(root), SESSION)
            self.assertNotIn(b"synthetic-session", (root / cloud.SESSION).read_bytes())
            self.assertTrue(privacy.paused(root))
            self.assertEqual(desktop.home(root), self.root)
            self.assertEqual(cloud.attach(self.root, SESSION), root)
            self.assertNotIn(FAKE, (root / "连续采集.json").read_text(encoding="utf-8"))
