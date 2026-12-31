import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from a1risk import contributions as c, controlled as ctl, originals as o, originals_github as remote
from a1risk import training as t
from a1risk.store import open_store


class ThreeLayers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.der = cls.key.public_key().public_bytes(serialization.Encoding.DER,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)

    def setUp(self):
        self.enterContext(patch.object(o, "PUBLIC_DER", self.der))
        self.enterContext(patch.object(o, "RECIPIENT", hashlib.sha256(self.der).hexdigest()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.store = self.enterContext(open_store(self.root / "sender"))
        c.init(self.store)
        code = (b"M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.5\n"
                b"G0 X10 Y10 F1200\nG1 X30 Y10 E1\n; secret comment\n")
        packet = io.BytesIO()
        with zipfile.ZipFile(packet, "w") as z:
            z.writestr("Metadata/plate_1.gcode", b"unselected")
            z.writestr("Metadata/plate_2.gcode", code)
            z.writestr("3D/secret.model", b"private")
        self.digest = self.store.put(io.BytesIO(packet.getvalue()))
        self.toolpath = hashlib.sha256(code).hexdigest()
        with self.store.db as db:
            db.execute("INSERT INTO archives VALUES('secret',1,?,NULL)", (self.digest,))
            f = dict(printer_model="Bambu Lab A1", estimated_grams=3, layer_count=1,
                     max_z_mm=.2, plate_filaments=["PETG"], printer_settings_id="secret")
            db.execute("INSERT INTO plates VALUES(?,2,?,?)", (self.digest,self.toolpath,json.dumps(f)))
        for i in range(1, 4):
            self.store.record_run("secret", dict(id=i, status="completed", archive_id=1, plate_id=2))
        self.evidence = dict(reason="other", custom_issue="secret", confirmed_without_video=True,
                             annotation=dict(issues=["other"], layer=1, regions=[]))
        for i in (1,2):
            self.store.observe("secret", i, "human", "review", "visible_failure", evidence=self.evidence)
        c.exclude(self.store, "secret", 2, True)
        self.plan = t.preview(self.store)
        self.folder = self.root / "packet"
        self.folder.mkdir()

    def test_exact_scope_and_no_metadata_or_outcome_in_inputs(self):
        self.assertEqual(len(json.loads(self.plan.index)["records"]), 1)
        r = json.loads(self.plan.index)["records"][0]
        self.assertEqual((r["target"], r["failure_layer"]), (1,1))
        self.assertAlmostEqual(r["features"]["model_extrusion_length_mm"], 20)
        for word in ("secret","unselected","G1 X","recording","video","gcode","date","comment",
                     "custom_issue",self.digest,self.toolpath):
            self.assertNotIn(word, self.plan.index.decode())
        for k in ("target","label","reason","layer_events","device","time","onset","failure_layer","issue_entries"):
            with self.assertRaises(ValueError):
                t.validate_row(dict(r, features={**r["features"], k: 1}))
        with self.assertRaises(ValueError):
            t.validate_row(dict(r, features={**r["features"], "bridge_extrusion_fraction": 1.1}))
        with self.assertRaisesRegex(ValueError,"取消"):
            t.preview(self.store, cancelled=lambda: True)

    def test_layered_issues_round_trip_and_count_once_across_channels(self):
        with self.store.db as db:
            db.execute("UPDATE plates SET features=json_set(features, '$.layer_count', 60)")
        entries = [dict(issues=["other", "warp"], layer=8, custom_issue="private text", regions=[]),
                   dict(issues=["shift", "underextrusion"], layer=42, regions=[])]
        evidence = {**self.evidence, "annotation": {**self.evidence["annotation"], "entries": entries}}
        self.store.observe("secret", 1, "human", "review", "visible_failure", evidence=evidence)
        plan = t.preview(self.store)
        (row,) = t.decode(plan.index, c.author(self.store))
        self.assertEqual((row["target"], row["reason"], row["failure_layer"]), (1, None, None))
        expected = [{"issues": ["other", "warp"], "layer": 8},
                    {"issues": ["shift", "underextrusion"], "layer": 42}]
        self.assertEqual(row["issue_entries"], expected)
        self.assertNotIn("issue_entries", row["features"])
        for field in ("secret", "private text", "regions", "custom_issue", "onset_frame"):
            self.assertNotIn(field, plan.index.decode())
        o._seal(self.store, plan, self.folder, kind=o.TRAINING)
        self.assertEqual(ctl.ingest(self.db, self.folder, self.key, "same")["added"], 1)
        orig = self.root / "original"
        orig.mkdir()
        o._seal(self.store, o.preview(self.store), orig)
        self.assertEqual(ctl.ingest(self.db, orig, self.key, "same", originals=True)["duplicate_or_withdrawn"], 1)
        ctl.export(self.db, self.root / "out")
        label = json.loads((self.root / "out" / "标签.jsonl").read_bytes())
        self.assertEqual(label["issue_entries"], expected)
        entries.reverse()
        entries[0]["issues"].reverse()
        self.store.observe("secret", 1, "human", "review", "visible_failure", evidence=evidence)
        self.assertEqual(t.preview(self.store).index, plan.index)
        self.store.observe("secret", 1, "human", "review", "visibly_complete", evidence=evidence)
        (completed,) = t.decode(t.preview(self.store).index, c.author(self.store))
        self.assertEqual((completed["target"], completed["issue_entries"]), (0, expected))

    def test_old_rows_and_strict_label_scope(self):
        data = json.loads(self.plan.index)
        (row,) = data["records"]
        (entry,) = row["issue_entries"]
        for bad in (None, [entry] * 129, [dict(entry, issues=["secret"])],
                    [dict(entry, layer=True)], [dict(entry, layer=2)],
                    [dict(entry, issues=["other", "other"])], [dict(entry, custom_issue="secret")],
                    [dict(entry, regions=[])], [dict(entry, issues=["warp"])], []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                t.validate_row(dict(row, issue_entries=bad))
        legacy = {k: v for k, v in row.items() if k != "issue_entries"}
        old_bytes = c.canonical(dict(data, records=[legacy]))
        self.assertEqual(t.decode(old_bytes, data["author"]), [legacy])
        self.assertEqual(t.normalized_row(legacy), row)
        old = replace(self.plan, index=old_bytes, batch="b" * 64)
        o._seal(self.store, old, self.folder, kind=o.TRAINING)
        self.assertEqual(ctl.ingest(self.db, self.folder, self.key, "same")["added"], 1)
        with self.db:
            self.db.execute("UPDATE samples SET payload=?", (c.canonical(legacy),))
        o._seal(self.store, self.plan, self.folder, kind=o.TRAINING)
        self.assertEqual(ctl.ingest(self.db, self.folder, self.key, "same")["duplicate_or_withdrawn"], 1)
        self.assertEqual(next(ctl.active(self.db))["issue_entries"], [entry])

    def test_consent_bound_to_scope_and_contents(self):
        account = ("tester", 3)
        with patch.object(remote, "submit") as send:
            for plan, consent in ((self.plan, False), (replace(self.plan, batch="0"*64), True),
                                  (o.preview(self.store),True)):
                with self.assertRaises(ValueError):
                    t.publish(self.store,None,plan,account,consent=consent)
            self.store.observe("secret",1,"human","review","visibly_complete",evidence=self.evidence)
            with self.assertRaises(ValueError):
                t.publish(self.store,None,self.plan,account,consent=True)
            send.assert_not_called()

    def test_encrypted_only_round_trip_dedup_and_cross_channel(self):
        def submit(directory, batch, identity, *, training, progress):
            self.assertTrue(training)
            remote._local_batch(directory,batch,True)
            with self.assertRaises(ValueError):
                remote._local_batch(directory,batch)
            for f in directory.iterdir():
                self.assertNotIn(b"model_extrusion_length_mm", f.read_bytes())
                (self.folder/f.name).write_bytes(f.read_bytes())
            return "https://github.com/Icather/a1-print-risk/pull/31"
        with patch.object(remote,"submit",side_effect=submit):
            self.assertEqual(t.publish(self.store,None,self.plan,("tester",3),consent=True),"https://github.com/Icather/a1-print-risk/pull/31")
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM contribution_receipts WHERE channel='training' AND pr=31").fetchone()[0], 1)
        self.assertEqual(ctl.ingest(self.db,self.folder,self.key,"same")["added"],1)
        self.assertTrue(ctl.ingest(self.db,self.folder,self.key,"same")["repeated_batch"])
        with self.assertRaises(ValueError):
            ctl.ingest(self.db,self.folder,self.key,"other")
        orig = self.root/"original"
        orig.mkdir()
        o._seal(self.store,o.preview(self.store),orig)
        with self.assertRaises(ValueError):
            ctl.ingest(self.db,orig,self.key,"same")
        self.assertEqual(ctl.ingest(self.db,orig,self.key,"same",originals=True)["duplicate_or_withdrawn"],1)
        self.assertEqual(len(list(ctl.active(self.db))),1)
        ctl.export(self.db,self.root/"out")
        for name,keys in (("特征",{"sample","features"}),("标签",{"sample","target","reason","failure_layer","issue_entries"}),
                          ("分组",{"sample","group","family","device","contributor","batch"})):
            data=json.loads((self.root/"out"/(name+".jsonl")).read_bytes())
            self.assertEqual(set(data),keys)
        self.assertIsNone(ctl.publish(self.db,self.root/"ledger.sqlite",self.root/"output"))
        self.assertFalse((self.root/"output"/"dataset"/"statistics"/"000001.json").exists())

    def test_training_github_branch_and_retry(self):
        from test_originals_github import GitHub
        api = GitHub(channel="training", batch=self.plan.batch)
        for _ in range(2):
            o._seal(self.store, self.plan, self.folder, kind=o.TRAINING)
            link = remote.submit(self.folder, self.plan.batch, api.identity, api, training=True)
            self.assertTrue(link.endswith("/pull/42"))
        self.assertTrue(api.branch.startswith("a1-training-"))
        self.assertEqual(sum(path.endswith("/pulls") for method,path,_ in api.writes),1)

    def test_change_and_withdrawal(self):
        o._seal(self.store,self.plan,self.folder,kind=o.TRAINING)
        ctl.ingest(self.db,self.folder,self.key,"same")
        self.store.observe("secret",1,"human","review","visibly_complete",evidence=self.evidence)
        changed=t.preview(self.store)
        o._seal(self.store,changed,self.folder,kind=o.TRAINING)
        with self.assertRaises(ValueError):
            ctl.ingest(self.db,self.folder,self.key,"same")
        self.assertEqual(ctl.ingest(self.db,self.folder,self.key,"same",replace=True)["corrected"],1)
        self.assertEqual(next(ctl.active(self.db))["target"],0)
        self.db.execute("UPDATE samples SET payload=NULL")
        self.db.commit()
        self.assertFalse(list(ctl.active(self.db)))
