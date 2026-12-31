import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from a1risk import dashboard
from a1risk.store import open_store


class LocalDashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.server = self.enterContext(dashboard.serve(self.root))
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://{self.server.hostport}"
        self.opener = build_opener(ProxyHandler({}))
        self.enterContext(patch.object(dashboard.desktop, "discover", return_value={"running": False}))

    def post(self, action, data=None):
        request = Request(f"{self.origin}/api/{action}", data=json.dumps(data or {}).encode(), headers={
            "Origin": self.origin,
            "Authorization": self.server.auth.decode(),
            "Content-Type": "application/json",
        })
        with self.opener.open(request, timeout=5) as response:
            return json.load(response)

    def test_resume_uses_saved_options_and_refuses_a_stale_or_incomplete_pairing(self):
        rec = dict(host="192.168.2.4", running=False, cloud=False, paired_lan=True,
                   ca="saved-cert", watch=False, video_enabled=False)
        data = dict(resume=True, host=rec["host"], code="ignored", video=True, watch=True)
        with patch.object(dashboard.desktop, "start", return_value={}) as start:
            with patch.object(dashboard.desktop, "discover", return_value=rec):
                self.post("connect", data)
            start.assert_called_once_with(self.root, rec["host"], "", certificate="saved-cert",
                                          watch=False, video=False)
            start.reset_mock()
            for change in (dict(host="192.168.2.8"), dict(running=True), dict(cloud=True),
                           dict(paired_lan=False), dict(ca=""), dict(host="")):
                with self.subTest(change=change), patch.object(
                        dashboard.desktop, "discover", return_value={**rec, **change}):
                    with self.assertRaises(HTTPError) as rejected:
                        self.post("connect", data)
                    with rejected.exception as response:
                        self.assertEqual(response.code, 400)
            start.assert_not_called()

    def test_old_exchange_routes_and_preferences_are_inert(self):
        with open_store(self.root) as store:
            dashboard.configure(store, auto="https://obsolete.invalid", vision="yes",
                                last_sync="old-receipt", sync_error="old-error")
        for action in ("auto", "preview", "send", "download", "import", "pool", "export-pool"):
            with self.subTest(action=action):
                with self.assertRaises(HTTPError) as rejected:
                    self.post(action)
                with rejected.exception as response:
                    self.assertEqual(response.code, 404)
        summary = self.post("summary")
        self.assertEqual(set(summary), {"records", "calibration", "recorder", "error", "model"})
        self.assertIsNone(summary["error"])

    def test_local_page_serves_the_versioned_script(self):
        script_path = "/app.js?v=0.17.3"
        style_path = "/app.css?v=0.17.3"
        with self.opener.open(self.origin + "/", timeout=5) as response:
            page = response.read().decode()
        self.assertIn(f'src="{script_path}"', page)
        self.assertIn(f'href="{style_path}"', page)
        with self.opener.open(self.origin + style_path, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "text/css")
            self.assertIn("color-scheme", response.read().decode())
        self.assertNotIn("私下交换", page)
        with self.opener.open(self.origin + script_path, timeout=5) as response:
            script = response.read().decode()
        self.assertIn('api("vision-settings"', script)
        self.assertNotIn(".a1data", script)

    def test_manual_cli_review_uses_one_explicit_conclusion_and_keeps_unknown_unverified(self):
        from a1risk import __main__ as cli

        with open_store(self.root) as store:
            store.record_run("printer", {"id": 1, "status": "completed"})
        for label, extra in (("visibly_complete", []), ("unknown", ["--confirm-accuracy"])):
            args = cli.parser().parse_args(["--data", str(self.root), "review", "--source", "printer",
                                            "--run", "1", label, *extra])
            with patch.object(cli, "emit"):
                self.assertEqual(cli.execute(args), 0)
            with open_store(self.root) as store:
                row = store.db.execute("SELECT evidence FROM observations WHERE label=?", (label,)).fetchone()
                self.assertEqual(json.loads(row["evidence"])["confirmed_without_video"], label != "unknown")

    def test_local_review_exclusion_and_vision_settings(self):
        with open_store(self.root) as store:
            store.record_run("printer", {"id": 1, "status": "completed"})
        row = self.post("summary")["records"][0]
        annotation = {"issues": ["other"], "layer": None, "regions": []}
        self.assertEqual(self.post("review", {
            "id": row["id"], "version": row["version"], "label": "visible_failure",
            "confirmed_without_video": True, "annotation": annotation, "custom_issue": "接缝鼓包",
            "share_annotation": True,
        }), {"saved": True})
        row = self.post("summary")["records"][0]
        self.assertEqual(row["annotation"], annotation)
        self.assertEqual(row["custom_issue"], "接缝鼓包")
        self.assertNotIn("share_annotation", row)
        with open_store(self.root) as store:
            evidence = store.db.execute("SELECT evidence FROM observations").fetchone()[0]
        self.assertNotIn("share_annotation", json.loads(evidence))
        for excluded in (True, False):
            self.post("exclude", {"id": row["id"], "version": row["version"], "value": excluded})
            row = self.post("summary")["records"][0]
            self.assertEqual(row["excluded"], excluded)
            self.assertEqual(row["annotation"], annotation)
        self.assertEqual(self.post("frames", {"id": row["id"]}), {"frames": []})
        with patch.object(dashboard, "Ollama") as vision:
            self.assertEqual(self.post("vision-settings", {"model": " local-model "}), {"model": "local-model"})
            vision.assert_called_once_with("local-model")
            self.assertEqual(self.post("summary")["model"], "local-model")
            self.assertEqual(self.post("vision-settings", {"model": ""}), {"model": ""})
