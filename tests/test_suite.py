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
from a1risk.contributions import exclude, init, local_rows, reviewed_rows, review_counts
from a1risk.dashboard import api, public_row
from a1risk.forecast import forecast
from a1risk.store import open_store


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(open_store(self.root / "fixture"))
        init(self.db)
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

    def review(self, label="visible_failure", annotation=None):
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
        self.assertEqual(review_counts(self.root / "unused"), (0, 0))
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

    def test_old_sharing_flag_does_not_include_custom_issue_or_regions(self):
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
                self.assertEqual(row["reason"], "other" if len(issues) == 1 else None)
                self.assertNotIn("share_annotation", row)
                data = next(reviewed_rows(self.db))
                self.assertNotIn(text, json.dumps(data, ensure_ascii=False))
                self.assertNotIn("custom_issue", data)
                self.assertNotIn("annotation", data)
                self.assertEqual(data["reason"], row["reason"])
                self.assertEqual(data["issue_entries"], [{"issues": issues, "layer": self.note["layer"]}])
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

    def test_region_stays_in_local_review_and_correction_replaces_result(self):
        row = self.review()
        self.assertEqual(row["annotation"], self.note)
        self.assertIsNone(row["reason"])
        self.assertNotIn("annotation", next(reviewed_rows(self.db)))
        self.db.observe("local", 1, "human", "legacy", "visibly_complete")
        self.assertEqual(next(reviewed_rows(self.db))["target"], 0)

    def test_layer_entries_round_trip_without_multiplying_training_samples(self):
        entries = [
            {"issues": ["shift", "support"], "layer": 42, "regions": []},
            {"issues": ["warp", "other"], "layer": 8, "regions": self.note["regions"],
             "custom_issue": " 左侧局部鼓起 "},
            {"issues": ["warp"], "layer": 42},
            {"issues": ["warp"], "layer": None},
        ]
        row = self.review(annotation={"entries": entries})
        note = row["annotation"]
        self.assertEqual((row["reason"], note["layer"]), (None, None))
        self.assertCountEqual(note["issues"], ["shift", "support", "warp", "other"])
        self.assertIsNone(row["custom_issue"])
        self.assertEqual(note["regions"], self.note["regions"])
        self.assertEqual([e["layer"] for e in note["entries"]], [42, 8, 42, None])
        self.assertEqual(note["entries"][1]["custom_issue"], "左侧局部鼓起")
        self.assertEqual(note["entries"][2]["regions"], [])
        self.assertEqual(self.review(annotation=note)["annotation"], note)
        samples = list(reviewed_rows(self.db))
        self.assertEqual(len(samples), 1)
        self.assertIsNone(samples[0]["reason"])
        self.assertEqual(samples[0]["issue_entries"],
                         [{"issues": e["issues"], "layer": e["layer"]} for e in entries])
        self.assertEqual(dict(forecast(self.db, self.gcode)["plates"][1]["reasons"]),
                         {"warp": 3, "shift": 1, "support": 1, "other": 1})
        self.assertNotIn("左侧局部鼓起", json.dumps(samples, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, "多条"):
            self.review(annotation=self.note)
        single = self.review("visibly_complete", {"entries": entries[1:2]})
        self.assertNotIn("entries", single["annotation"])
        self.assertEqual((single["annotation"]["layer"], single["custom_issue"]), (8, "左侧局部鼓起"))
        self.assertIsNone(single["reason"])

    def test_bad_secondary_entry_never_partially_replaces_a_review(self):
        initial = self.review()
        first = {"issues": ["warp"], "layer": 8}
        second = {"issues": ["shift"], "layer": 42}
        for bad in ({"layer": 121}, {"layer": True}, {"issues": ["invalid"]}, {"issues": ["shift"] * 2},
                    {"onset_frame": 1}, {"custom_issue": "未归入其他"}, {"model_strokes": 1},
                    {"model_strokes": False}, {"regions": [{"unknown": True}]}, {"extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.review(annotation={"entries": [first, {**second, **bad}]})
        for invalid in ([], [first] * 129, "invalid", [None], [first, {"issues": [], "layer": None}]):
            with self.assertRaises(ValueError):
                self.review(annotation={"entries": invalid})
        with self.assertRaises(ValueError):
            self.review(annotation={**self.note, "entries": [first, second]})
        self.assertEqual(public_row(local_rows(self.db)[0])["version"], initial["version"])

    def test_all_issue_counts_ignore_order_and_count_plate_once(self):
        layers = [{"issues": ["warp"], "layer": 8},
                  {"issues": ["shift", "underextrusion"], "layer": 42}]
        expected = {"warp": 1, "shift": 1, "underextrusion": 1}
        for label, failures in (("visible_failure", 1), ("visibly_complete", 0)):
            for entries in (layers, [{"layer": e["layer"], "issues": e["issues"][::-1]}
                                     for e in reversed(layers)]):
                row = self.review(label, {"entries": entries})
                self.assertIsNone(row["reason"])
                self.assertIsNone(row["annotation"]["layer"])
                plate = forecast(self.db, self.gcode)["plates"][1]
                self.assertEqual(dict(plate["reasons"]), expected)
                self.assertEqual((plate["same_toolpath_runs"], plate["same_toolpath_failures"]),
                                 (1, failures))
                (sample,) = self.db.dataset()
                self.assertEqual(sample["issue_entries"], entries)
                self.assertNotIn("issue_entries", sample["features"])

    def test_old_first_entry_summary_is_recomputed_without_writing_evidence(self):
        entries = [{"issues": ["other"], "layer": 42, "regions": [], "custom_issue": "旧的备注"},
                   {"issues": ["shift", "warp"], "layer": 8, "regions": []}]
        old = {"reason": "other", "custom_issue": "旧的备注",
               "annotation": {"entries": entries, "issues": ["other"], "layer": 42, "regions": []}}
        self.db.observe("local", 1, "human", "review-v2", "visible_failure", f"{101:064x}", old)
        raw = local_rows(self.db)[0]
        row = public_row(raw)
        self.assertEqual(row["annotation"]["entries"], entries)
        self.assertCountEqual(row["annotation"]["issues"], ["other", "shift", "warp"])
        self.assertIsNone(row["reason"])
        self.assertIsNone(row["custom_issue"])
        self.assertIsNone(row["annotation"]["layer"])
        self.assertEqual(dict(forecast(self.db, self.gcode)["plates"][1]["reasons"]),
                         {"other": 1, "shift": 1, "warp": 1})
        self.assertEqual(local_rows(self.db)[0]["evidence"], raw["evidence"])
        self.assertEqual(self.review(annotation=old["annotation"])["annotation"]["issues"],
                         row["annotation"]["issues"])

    def test_separate_layer_only_entries_do_not_invent_a_problem(self):
        row = self.review(annotation={"entries": [{"issues": [], "layer": n} for n in (8, 42)]})
        self.assertEqual(row["annotation"]["issues"], [])
        self.assertIsNone(row["annotation"]["layer"])
        self.assertEqual(forecast(self.db, self.gcode)["plates"][1]["reasons"], [])

    def test_released_review_keeps_original_frame_and_strokes_only(self):
        from a1risk.annotations import review_annotation

        prior = dict(annotation=self.note, onset_frame=5, onset_basis="gcode")
        first = {**self.note, "onset_frame": 5}
        second = {"issues": ["warp"], "layer": 8}

        def submit(entry):
            return review_annotation({"annotation": {"entries": [entry, second]}},
                                     120, True, [], prior, 0, released=True)

        saved = submit(first)
        self.assertEqual(saved["annotation"]["entries"][0]["onset_basis"], "gcode")
        self.assertEqual(saved["annotation"]["entries"][0]["onset_frame"], 5)
        self.assertNotIn("onset_frame", saved)
        for change in ({"regions": []}, {"layer": 87}, {"onset_frame": 6}):
            with self.assertRaises(ValueError):
                submit({**first, **change})

    def test_ink_and_released_frames_cannot_silently_move_between_entries(self):
        from a1risk.annotations import review_annotation

        a = dict(layer=8, issues=["warp"], onset_frame=3, regions=self.note["regions"], model_strokes=1)
        b = dict(layer=8, issues=["shift"], onset_frame=4, regions=[], model_strokes=0)
        old = {"annotation": {"entries": [a, b]}}

        def submit(items):
            return review_annotation({"annotation": {"entries": items}}, 120, True, [], old, 1, released=True)

        for items in ([dict(a, model_strokes=0), dict(b, model_strokes=1)],
                      [dict(a, onset_frame=4), dict(b, onset_frame=3)],
                      [dict(a, regions=[]), dict(b, regions=a["regions"])],
                      [dict(a, source_index=0), dict(b, source_index=0)]):
            with self.assertRaises(ValueError):
                submit(items)
        moved = submit([dict(b, source_index=1), dict(a, source_index=0)])
        entries = moved["annotation"]["entries"]
        self.assertEqual([e["onset_frame"] for e in entries], [4, 3])
        self.assertEqual(entries[1]["model_strokes"], 1)
        self.assertNotIn("source_index", entries[1])
        single = review_annotation({"annotation": {"entries": [dict(a, source_index=1)]}},
                                   120, True, [], {"annotation": {"entries": [b, a]}}, 1, released=True)
        self.assertEqual(single["annotation"]["issues"], ["warp"])

    def test_layer_only_quality_and_stale_recording(self):
        note = {"issues": ["overhang"], "layer": 7, "regions": []}
        self.review("visibly_complete", note)
        sample = next(reviewed_rows(self.db))
        self.assertEqual(sample["target"], 0)
        self.assertIsNone(sample["reason"])
        self.assertEqual(public_row(local_rows(self.db)[0])["annotation"]["layer"], 7)
        with self.db.db as sql:
            sql.execute("UPDATE runs SET video=NULL")
        self.assertIsNone(public_row(local_rows(self.db)[0])["annotation"])
        self.assertFalse(list(reviewed_rows(self.db)))
        with self.assertRaises(ValueError):
            self.review()
        self.review(annotation={"issues": [], "layer": 11, "regions": []})
        self.assertEqual(public_row(local_rows(self.db)[0])["annotation"]["layer"], 11)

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
                self.review(annotation={**self.note, **change})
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
        self.assertFalse(list(reviewed_rows(self.db)))

    def test_predict_without_duplicates_or_unreviewed_sample(self):
        result = forecast(self.db, self.gcode)
        self.assertEqual(result["stats"]["runs"], 0)
        self.review()
        # A stale pre-upgrade inbox must never contribute to predictions.
        with self.db.db as db:
            db.execute("CREATE TABLE inbox(author, sample, payload)")
            db.execute("INSERT INTO inbox VALUES('other','1','invalid old payload')")
        plate = forecast(self.db, self.gcode)["plates"][1]
        self.assertEqual(plate["status"], "insufficient_data")
        self.assertEqual(plate["same_toolpath_runs"], 1)
        self.assertEqual(plate["same_toolpath_failures"], 1)
        self.assertEqual(dict(plate["reasons"]), {k: 1 for k in self.note["issues"]})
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
