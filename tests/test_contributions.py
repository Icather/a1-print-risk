import importlib.util
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from a1risk import contributions, github
from a1risk.contributions import canonical, exclude, init, review_counts, reviewed_rows
from a1risk.dashboard import api, serve
from a1risk.store import open_store


class ContributionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.sender = stack.enter_context(open_store(base / "sender"))
        init(self.sender)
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
        self.assertFalse(list(reviewed_rows(self.sender)))
        self.mark()
        self.add_attempt(2, "d")
        self.mark("visible_failure", 2)
        packet = list(reviewed_rows(self.sender))
        self.assertEqual(len(packet), 2)
        text = canonical(packet).decode().lower()
        for s in ("private", "secret", "c" * 64, "b" * 64, ".3mf", "192.168"):
            self.assertNotIn(s, text)

    def test_legacy_services_and_writers_are_absent(self):
        for module in ("a1risk.receiver", "a1risk.public_data"):
            self.assertIsNone(importlib.util.find_spec(module))
        for mod, names in ((contributions, ("prepare", "receive", "received_rows", "validate")),
                           (github, ("preview", "publish", "submit", "instructions"))):
            for name in names:
                self.assertFalse(hasattr(mod, name))
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master")}
        self.assertFalse(tables & {"inbox", "exchange", "deliveries", "allowed_authors"})

    def test_legacy_exclusion_survives_upgrade_and_explicit_restore(self):
        self.mark()
        with self.db:
            self.db.execute("DROP TABLE review_exclusions")
            self.db.execute("CREATE TABLE exchange(source, run, sample, rev, payload, excluded)")
            self.db.execute("INSERT INTO exchange VALUES('private-address',1,'old',1,'unused',1)")
        self.assertEqual(review_counts(self.sender.root), (0, 0))
        with open_store(self.sender.root) as upgraded:
            self.assertFalse(list(upgraded.dataset()))
            self.assertFalse(list(reviewed_rows(upgraded)))
            exclude(upgraded, "private-address", 1, False)
        with open_store(self.sender.root) as reopened:
            self.assertEqual(len(list(reopened.dataset())), 1)
            self.assertEqual(len(list(reviewed_rows(reopened))), 1)
            self.assertEqual(reopened.db.execute("SELECT payload FROM exchange").fetchone()[0], "unused")

    def test_duplicate_video_with_opposing_labels_removed_from_training(self):
        self.mark()
        self.add_attempt(2, "c")
        self.mark("visible_failure", 2)
        self.assertFalse(list(reviewed_rows(self.sender)))
        self.mark("visibly_complete", 2)
        self.assertEqual(len(list(reviewed_rows(self.sender))), 1)

    def test_exclusion_and_changed_recording(self):
        self.mark()
        item = api(self.sender, "summary", {})["records"][0]
        api(self.sender, "exclude", {**item, "value": True})
        self.assertFalse(list(reviewed_rows(self.sender)))
        api(self.sender, "exclude", {**item, "value": False})
        api(self.sender, "review", {**item, "label": "visible_failure", "reason": "detached"})
        self.assertEqual(next(reviewed_rows(self.sender))["reason"], "detached")
        with self.db:
            self.db.execute("UPDATE runs SET video=?", ("e" * 64,))
        self.assertFalse(list(reviewed_rows(self.sender)))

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
