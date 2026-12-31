import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from a1risk import originals as o
from a1risk import contributions as c
from a1risk.restore_originals import restore
from a1risk.store import open_store


class OriginalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.der = cls.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.s = self.enterContext(open_store(self.root))
        c.init(self.s)
        self.enterContext(patch.object(o, "PUBLIC_DER", self.der))
        self.enterContext(patch.object(o, "RECIPIENT", hashlib.sha256(self.der).hexdigest()))
        self.enterContext(patch.object(o, "CHUNK", 512))
        self.data = b"; synthetic\nG1 E1\n" * 128
        self.digest = self.s.put(io.BytesIO(self.data))
        self.video = self.s.put(io.BytesIO(b"SECRET_MEDIA"))
        self.db = self.s.db
        self.db.execute("INSERT INTO archives VALUES('secret-source',1,?,NULL)", (self.digest,))
        self.db.execute("INSERT INTO plates VALUES(?,1,?,'{}')", (self.digest, self.digest))
        for i, state in enumerate(["completed", "failed", "running", "cancelled"], 1):
            self.s.record_run("secret-source", {"id": i, "archive_id": 1, "status": state})
        c.exclude(self.s, "secret-source", 4, True)
        self.db.execute("UPDATE runs SET video=?,video_ref='secret-ref'", (self.video,))
        self.db.execute("INSERT INTO layer_events(source,run,received_ms,layer,state) VALUES('secret-source',1,100,2,'RUNNING')")
        self.db.execute("INSERT INTO camera_timelines VALUES('secret-source',1,?,?)",
                        (self.video, json.dumps([dict(layer=2, image="SECRET_MEDIA")])))
        self.s.observe("secret-source", 1, "human", "review", "visible_failure", self.video,
                       dict(reason="other", custom_issue="自定义问题", token="secret-token"))
        self.plan = o.preview(self.s)

    def test_failed_or_invalid_response_is_never_counted(self):
        for problem in ("invalid", ValueError("interrupted")):
            with patch("a1risk.originals_github.submit", side_effect=[problem]):
                with self.assertRaises(ValueError):
                    o.publish(self.s, None, self.plan, ("abc", 1), consent=True)
            self.assertEqual(c.receipt_index(self.db), {})

    def test_round_trip(self):
        self.assertEqual(len(self.plan.files), 1)
        self.assertEqual(len(json.loads(self.plan.index)["records"]), 2)
        selected = json.loads(self.plan.index)["records"][0]["id"]
        self.assertEqual(len(json.loads(o.preview(self.s, selected).index)["records"]), 1)
        with self.assertRaises(ValueError):
            o.preview(self.s, "not-a-record")
        with patch("a1risk.originals_github.submit") as submit:
            def check(folder, batch, identity, *, progress):
                from a1risk.originals_github import _local_batch
                _local_batch(folder, batch)
                self.assertGreater(len(list(folder.glob("*.bin"))), 1)
                for f in folder.iterdir():
                    self.assertNotIn(b"synthetic", f.read_bytes())
                target = self.root / "result.zip"
                self.assertEqual(restore(folder, target, self.private), 2)
                with zipfile.ZipFile(target) as z:
                    self.assertEqual(set(z.namelist()), {"打印记录.json", self.digest + ".gcode"})
                    self.assertEqual(z.read(self.digest + ".gcode"), self.data)
                    raw = z.read("打印记录.json")
                    self.assertIn("自定义问题".encode(), raw)
                    self.assertIn(b'"received_ms":100', raw)
                    for item in (b"secret-", b"SECRET_MEDIA", self.video.encode()):
                        self.assertNotIn(item, raw)
                return "https://github.com/Icather/a1-print-risk/pull/42"
            submit.side_effect = check
            self.assertEqual(o.publish(self.s, None, self.plan, ("abc", 1), consent=True), "https://github.com/Icather/a1-print-risk/pull/42")
        self.assertEqual(c.receipt_index(self.db), {
            r["id"]: {"originals": 42} for r in json.loads(self.plan.index)["records"]
        })
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone())

    def test_no_authorization_or_changed_data(self):
        with patch("a1risk.originals_github.submit") as submit:
            with self.assertRaises(ValueError):
                o.publish(self.s, None, self.plan, ("abc", 1))
            self.s.object_path(self.digest).write_bytes(self.data.replace(b"E1", b"E9"))
            with self.assertRaises(ValueError):
                o.publish(self.s, None, self.plan, ("abc", 1), consent=True)
            c.exclude(self.s, "secret-source", 1, True)
            with self.assertRaises(ValueError):
                o.publish(self.s, None, self.plan, ("abc", 1), consent=True)
            submit.assert_not_called()

    def test_refuse_video_and_missing_file(self):
        self.db.execute("UPDATE archives SET package=?", (self.video,))
        with self.assertRaises(ValueError):
            o.preview(self.s)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("Metadata/plate_1.gcode", self.data)
            z.writestr("movie.MP4", "secret")
        digest = self.s.put(io.BytesIO(archive.getvalue()))
        self.db.execute("UPDATE archives SET package=?", (digest,))
        with self.assertRaises(ValueError):
            o.preview(self.s)
        self.s.object_path(digest).unlink()
        with self.assertRaises(ValueError):
            o.preview(self.s)

    def test_tamper(self):
        o._seal(self.s, self.plan, self.root)
        manifest = json.loads((self.root / "manifest.json").read_bytes())
        manifest["batch"] = "0" * 64
        with self.assertRaises(ValueError):
            o.verify_manifest(c.canonical(manifest))
        (self.root / "000001.bin").write_bytes(b"modified")
        output = self.root / "result.zip"
        with self.assertRaises(ValueError):
            restore(self.root, output, self.private)
        self.assertFalse(output.exists())
