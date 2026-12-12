import copy
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from a1risk.contributions import author, canonical, init, key, prepare, receive, received_rows, validate
from a1risk.dashboard import api, serve
from a1risk.receiver import deliver, endpoint, server
from a1risk.store import open_store


class ContributionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.sender = stack.enter_context(open_store(base / "sender"))
        self.receiver = stack.enter_context(open_store(base / "receiver"))
        for store in (self.sender, self.receiver):
            init(store)
        self.db = self.sender.db
        props = {
            "printer_model": "Bambu Lab A1",
            "printer_settings_id": "my-secret-name",
            "max_z_mm": 14.0,
            "estimated_grams": 3.5,
            "layer_count": 80,
            "filament_type": ["PRIVATE_PROJECT"],
            "nozzle_temperature": ["245"],
            "support_used": "true",
            "sparse_infill_density": "15%",
        }
        with self.db:
            self.db.execute(
                "INSERT INTO plates VALUES(?,?,?,?)", ("b" * 64, 3, "a" * 64, json.dumps(props))
            )
            self.db.execute("INSERT INTO archives VALUES(?,?,?,NULL)", ("private-address", 7, "b" * 64))
        self.add_attempt(1, "c")

    def add_attempt(self, run, char):
        self.sender.record_run(
            "private-address", {"id": run, "status": "completed", "archive_id": 7, "plate_id": 3}
        )
        with self.db:
            self.db.execute("UPDATE runs SET video=? WHERE run=?", (char * 64, run))

    def mark(self, label="visibly_complete", run=1):
        self.sender.observe(
            "private-address",
            run,
            "human",
            "private-method",
            label,
            evidence={"reason": "spaghetti", "comment": "private-comment"},
        )

    def test_no_implicit_label_no_private_fields_and_two_reprints(self):
        self.assertIsNone(prepare(self.sender))
        self.mark()
        self.add_attempt(2, "d")
        self.mark("visible_failure", 2)
        packet = prepare(self.sender)
        self.assertEqual(len(packet["records"]), 2)
        text = canonical(packet).decode().lower()
        for s in ("private", "secret", "c" * 64, "b" * 64, ".3mf", "192.168"):
            self.assertNotIn(s, text)
        self.assertEqual(receive(self.receiver, packet, trusted_file=True)["added"], 2)
        self.assertEqual(receive(self.receiver, packet, trusted_file=True)["skipped"], 2)
        self.assertEqual(len(list(received_rows(self.receiver))), 2)

    def test_correct_withdraw_and_block_resurrection(self):
        self.mark()
        first = prepare(self.sender)
        receive(self.receiver, first, trusted_file=True)
        self.mark("visible_failure")
        changed = prepare(self.sender)
        receive(self.receiver, changed, trusted_file=True)
        self.assertEqual(next(received_rows(self.receiver))["target"], 1)
        self.mark("unknown")
        retract = prepare(self.sender)
        self.assertIsNone(retract["records"][0]["data"])
        self.assertEqual(receive(self.receiver, retract, trusted_file=True)["withdrawn"], 1)
        receive(self.receiver, changed, trusted_file=True)
        self.assertEqual(list(received_rows(self.receiver)), [])

    def test_reject_invalid_signature_unknown_field_and_conflicting_batch(self):
        self.mark()
        first = prepare(self.sender)
        receive(self.receiver, first, trusted_file=True)
        self.add_attempt(2, "d")
        self.mark(run=2)
        new = prepare(self.sender)
        bad = copy.deepcopy(new)
        bad["records"][0]["data"]["target"] = 1
        with self.assertRaises(ValueError):
            receive(self.receiver, bad, trusted_file=True)
        for add_field in (True, False):
            altered = copy.deepcopy(new)
            altered.pop("signature")
            original = next(r for r in altered["records"] if r["sample"] == first["records"][0]["sample"])
            if add_field:
                original["data"]["features"]["ip"] = "private"
            else:
                original["data"]["target"] = 1
            altered["signature"] = key(self.sender).sign(canonical(altered)).hex()
            with self.assertRaises(ValueError):
                receive(self.receiver, altered, trusted_file=True)
        self.assertEqual(len(list(received_rows(self.receiver))), 1)

    def test_vision_separate_manual_unknown_overrides_and_stale_video(self):
        self.sender.observe("private-address", 1, "vision", "model/completed", "visible_failure", "c" * 64)
        self.assertIsNone(prepare(self.sender))
        batch = prepare(self.sender, True)
        receive(self.receiver, batch, trusted_file=True)
        self.assertEqual(len(list(received_rows(self.receiver))), 0)
        self.assertEqual(len(list(received_rows(self.receiver, True))), 1)
        self.mark("unknown")
        self.assertIsNone(prepare(self.sender, True)["records"][0]["data"])

    def test_duplicate_video_with_opposing_labels_removed_from_training(self):
        self.mark()
        self.add_attempt(2, "c")
        self.mark("visible_failure", 2)
        receive(self.receiver, prepare(self.sender), trusted_file=True)
        self.assertEqual(list(received_rows(self.receiver)), [])

    def test_dashboard_only_shares_the_previewed_revision_and_honors_exclusion(self):
        self.mark()
        body = api(self.sender, "preview", {})["bundle"]
        validate(json.loads(canonical(body)))
        item = api(self.sender, "summary", {})["records"][0]
        api(self.sender, "exclude", {**item, "value": True})
        with self.assertRaisesRegex(ValueError, "样本已变更"):
            api(self.sender, "download", {"signature": body["signature"]})
        self.assertIsNone(api(self.sender, "preview", {})["bundle"]["records"][0]["data"])
        api(self.sender, "exclude", {**item, "value": False})
        api(self.sender, "review", {**item, "label": "visible_failure", "reason": "detached"})
        result = prepare(self.sender)
        self.assertEqual(result["records"][0]["data"]["reason"], "detached")
        with self.db:
            self.db.execute("UPDATE runs SET video=?", ("e" * 64,))
        self.assertIsNone(prepare(self.sender)["records"][0]["data"])

    def test_allowlist_receipt_and_retry(self):
        self.mark()
        with server(self.receiver.root, 0) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{httpd.server_port}"
                batch = prepare(self.sender, endpoint=url)
                with self.assertRaises(ValueError):
                    deliver(self.sender, url, batch)
                self.assertEqual(batch, prepare(self.sender, endpoint=url))
                with self.receiver.db:
                    self.receiver.db.execute(
                        "INSERT INTO allowed_authors VALUES(?)", (author(self.sender),)
                    )
                self.assertEqual(deliver(self.sender, url, batch)["added"], 1)
                self.assertIsNone(prepare(self.sender, endpoint=url))
                self.assertEqual(deliver(self.sender, url, batch)["skipped"], 1)
            finally:
                httpd.shutdown()
                thread.join()
        for url in ("http://example.org", "https://a:b@host", "file:///tmp"):
            with self.assertRaises(ValueError):
                endpoint(url)

    def test_local_api_rejects_foreign_origin(self):
        with serve(self.sender.root) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                req = Request(
                    "http://" + httpd.hostport + "/api/summary",
                    data=b"{}",
                    headers={
                        "Authorization": httpd.auth.decode(),
                        "Origin": "https://example.org",
                        "Content-Type": "application/json",
                    },
                )
                with self.assertRaises(HTTPError) as caught:
                    urlopen(req, timeout=5)
                self.assertEqual(caught.exception.code, 403)
            finally:
                httpd.shutdown()
                thread.join()
