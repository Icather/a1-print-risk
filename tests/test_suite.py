"""Synthetic regression checks for the desktop suite. No real device or network."""

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from a1risk.annotations import validate_annotation
from a1risk.contributions import exclude, init, local_rows, prepare, receive, received_rows, review_counts
from a1risk.dashboard import api, public_row
from a1risk.forecast import forecast
from a1risk.store import open_store


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(open_store(self.root / "fixture"))
        self.receiver = self.enterContext(open_store(self.root / "receiver"))
        for store in (self.db, self.receiver):
            init(store)
        self.gcode = self.root / "test.gcode"
        self.gcode.write_bytes(
            b"; total layer number: 120\n; max_z_height: 24.0\n"
            b"; total filament weight [g] : 32.50\n; printer_model = Bambu Lab A1\nG1 E1\n"
        )
        self.digest = hashlib.sha256(self.gcode.read_bytes()).hexdigest()
        self.props = {
            "printer_model": "Bambu Lab A1",
            "layer_count": 120,
            "max_z_mm": 24.0,
            "estimated_grams": 32.5,
        }
        self.note = {
            "issues": ["nozzle_blob", "spaghetti", "overhang"],
            "layer": 89,
            "regions": [{"frame_pct": 60, "width": 350, "points": [[2000, 5000], [6000, 8100]]}],
        }
        self.add_run(1, self.digest)

    def add_run(self, i, toolpath):
        package = f"{i:064x}"
        with self.db.db as sql:
            sql.execute(
                "INSERT INTO plates VALUES (?,?,?,?)", (package, 1, toolpath, json.dumps(self.props))
            )
            sql.execute("INSERT INTO archives VALUES (?,?,?,NULL)", ("local", i, package))
        self.db.record_run("local", {"id": i, "status": "completed", "archive_id": i, "plate_id": 1})
        with self.db.db as sql:
            sql.execute("UPDATE runs SET video=? WHERE run=?", (f"{i + 100:064x}", i))

    def review(self, shared=False, label="visible_failure", annotation=None):
        row = public_row(local_rows(self.db)[0])
        api(
            self.db,
            "review",
            {
                **row,
                "label": label,
                "confirmed_without_video": True,
                "reason": None,
                "custom_issue": None,
                "share_annotation": shared,
                "annotation": self.note if annotation is None else annotation,
            },
        )
        return public_row(local_rows(self.db)[0])

    def test_fleet_counts_match_finished_review_queues_and_do_not_change_evidence(self):
        self.assertEqual(review_counts(self.db.root), (1, 0))
        self.review()
        self.add_run(2, self.digest)
        self.add_run(3, self.digest)
        self.db.observe("local", 3, "vision", "mock/completed", "visible_failure", f"{103:064x}")
        self.db.record_run("local", {"id": 4, "status": "printing"})
        self.db.record_run("local", {"id": 5, "status": "failed"})
        self.db.record_run("local", {"id": 6, "status": "interrupted"})
        self.assertEqual(review_counts(self.db.root), (3, 1))
        exclude(self.db, "local", 2, True)
        self.assertEqual(review_counts(self.db.root), (2, 1))
        self.assertEqual(review_counts(self.receiver.root), (0, 0))
        buckets = {r["run"]: public_row(r)["review_group"] for r in local_rows(self.db)}
        self.assertEqual(buckets, {1: "ready", 2: None, 3: "pending", 4: None, 5: "pending", 6: None})
        exclude(self.db, "local", 1, True)
        self.assertEqual(review_counts(self.db.root), (2, 0))
        exclude(self.db, "local", 1, False)
        self.assertEqual(review_counts(self.db.root), (2, 1))
        self.assertEqual(self.db.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 2)

    def test_fleet_count_does_not_create_libraries_or_hide_failed_reads(self):
        new = self.root / "empty"
        new.mkdir()
        self.assertEqual(review_counts(new), (0, 0))
        self.assertEqual(list(new.iterdir()), [])
        bad = new / "index.sqlite3"
        bad.write_bytes(b"broken")
        self.assertIsNone(review_counts(new))
        self.assertEqual(bad.read_bytes(), b"broken")
        self.assertEqual(review_counts(self.db.root), (1, 0))

    def test_custom_issue_is_local_even_with_detailed_sharing(self):
        row = public_row(local_rows(self.db)[0])
        text = "接缝鼓包 <本地测试>"
        for shared in (False, True):
            for issues in (["other"], ["warp", "other"]):
                api(self.db, "review", {
                    "id": row["id"], "version": row["version"], "label": "visible_failure",
                    "annotation": {**self.note, "issues": issues},
                    "custom_issue": f"  {text}  ", "share_annotation": shared,
                    "confirmed_without_video": True,
                })
                row = public_row(local_rows(self.db)[0])
                self.assertEqual(row["custom_issue"], text)
                self.assertEqual(row["reason"], issues[0])
                bundle = prepare(self.db)
                self.assertNotIn(text, json.dumps(bundle, ensure_ascii=False))
                self.assertNotIn("custom_issue", json.dumps(bundle))
                data = bundle["records"][0]["data"]
                self.assertEqual(data["reason"], issues[0])
                self.assertEqual("annotation" in data, shared)
                if shared:
                    self.assertEqual(data["annotation"]["issues"], issues)
                receive(self.receiver, bundle, trusted_file=True)
        plain = self.review()
        self.assertIsNone(plain["custom_issue"])

    def test_custom_issue_must_be_a_valid_local_description(self):
        row = public_row(local_rows(self.db)[0])
        note = {**self.note, "issues": ["other"]}
        for text, annotation in [
            (" ", note), ("字" * 81, note), ("a\nb", note), (11, note),
            ("接缝", self.note), ("接缝", None),
        ]:
            with self.assertRaises(ValueError):
                api(self.db, "review", {
                    "id": row["id"], "version": row["version"], "label": "visible_failure",
                    "annotation": annotation, "custom_issue": text, "confirmed_without_video": True,
                })
        self.assertEqual(public_row(local_rows(self.db)[0])["version"], row["version"])

    def test_region_privacy_correction_revoke_and_old_format(self):
        row = self.review()
        self.assertEqual(row["annotation"], self.note)
        self.assertEqual(row["reason"], "nozzle_blob")
        first = prepare(self.db)
        self.assertNotIn("annotation", first["records"][0]["data"])
        self.review(True)
        second = prepare(self.db)
        self.assertEqual(second["format"], "a1risk/2")
        self.assertEqual(second["records"][0]["rev"], 2)
        receive(self.receiver, second, trusted_file=True)
        exported = next(received_rows(self.receiver))
        self.assertEqual(exported["annotation"], self.note)
        self.assertNotIn("annotation", exported["features"])
        self.review(False)
        third = prepare(self.db)
        receive(self.receiver, third, trusted_file=True)
        self.assertNotIn("annotation", next(received_rows(self.receiver)))
        self.db.observe("local", 1, "human", "legacy", "visibly_complete")
        legacy = prepare(self.db)
        self.assertEqual(legacy["format"], "a1risk/1")
        receive(self.receiver, legacy, trusted_file=True)
        self.assertEqual(next(received_rows(self.receiver))["target"], 0)

    def test_layer_only_quality_and_stale_recording(self):
        note = {"issues": ["overhang"], "layer": 7, "regions": []}
        self.review(True, "visibly_complete", note)
        sample = prepare(self.db)["records"][0]["data"]
        self.assertEqual(sample["target"], 0)
        self.assertIsNone(sample["reason"])
        self.assertEqual(sample["annotation"]["layer"], 7)
        with self.db.db as sql:
            sql.execute("UPDATE runs SET video=NULL")
        self.assertIsNone(public_row(local_rows(self.db)[0])["annotation"])
        self.assertIsNone(prepare(self.db)["records"][0]["data"])
        with self.assertRaises(ValueError):
            self.review(True)
        self.review(True, annotation={"issues": [], "layer": 11, "regions": []})
        self.assertEqual(prepare(self.db)["records"][0]["data"]["annotation"]["layer"], 11)

    def test_malformed_evidence_and_bounds(self):
        for change in (
            {"layer": 0},
            {"layer": True},
            {"layer": 121},
            {"issues": ["secret"]},
            {"issues": ["warp", "warp"]},
            {"private": "text"},
        ):
            with self.assertRaises(ValueError):
                self.review(True, annotation={**self.note, **change})
        for change in (
            {"frame_pct": 88},
            {"width": 0},
            {"points": [[1, -1]]},
            {"points": [[1, 10001]]},
            {"points": [[2, 3]] * 2049},
            {"comment": "private"},
        ):
            note = copy.deepcopy(self.note)
            note["regions"][0].update(change)
            with self.assertRaises(ValueError):
                validate_annotation(note, 120, True)
        self.assertIsNone(prepare(self.db))

    def test_predict_without_duplicates_or_unreviewed_sample(self):
        result = forecast(self.db, self.gcode)
        self.assertEqual(result["stats"]["runs"], 0)
        self.review()
        pack = prepare(self.db)
        receive(self.db, pack, trusted_file=True)
        plate = forecast(self.db, self.gcode)["plates"][1]
        self.assertEqual(plate["status"], "insufficient_data")
        self.assertEqual(plate["same_toolpath_runs"], 1)
        self.assertEqual(plate["same_toolpath_failures"], 1)
        self.assertEqual(plate["reasons"], [("nozzle_blob", 1)])
        self.assertNotIn("neighbor_failure_fraction", plate)
        for i in range(2, 5):
            self.add_run(i, f"{1000 + i:064x}")
            self.db.observe(
                "local", i, "human", "fixture", "visible_failure" if i == 4 else "visibly_complete"
            )
        plate = forecast(self.db, self.gcode)["plates"][1]
        self.assertAlmostEqual(plate["neighbor_failure_fraction"], 1 / 3)
        self.assertEqual(len(plate["matches"]), 3)
        self.assertEqual(len(local_rows(self.db)), 4)

    def test_multiplate_and_unsupported_input(self):
        self.review()
        path = self.root / "multi.gcode.3mf"
        with ZipFile(path, "w") as z:
            z.writestr("Metadata/project_settings.config", json.dumps(self.props))
            z.writestr("Metadata/plate_4.gcode", self.gcode.read_bytes())
            z.writestr("Metadata/plate_7.gcode", b"; total layer number: 61\nG1 E0\n")
            z.writestr(
                "Metadata/slice_info.config",
                '<root><plate><metadata key="index" value="4"/>'
                '<metadata key="weight" value="32.5"/></plate></root>',
            )
        result = forecast(self.db, path)["plates"]
        self.assertEqual(result[4]["same_toolpath_runs"], 1)
        self.assertEqual(result[7]["status"], "unsupported_or_missing_features")
        self.assertEqual(result[7]["same_toolpath_runs"], 0)
        self.gcode.write_text("plain text")
        with self.assertRaises(ValueError):
            forecast(self.db, self.gcode)

    def test_frame_positions_survive_missing_sample(self):
        row = public_row(local_rows(self.db)[0])
        with patch(
            "a1risk.dashboard.desktop.sample_video",
            return_value=[(0, b"frame"), (1, b""), (2, b"frame")],
        ):
            self.assertEqual(api(self.db, "frames", row)["positions"], [12, 60])
