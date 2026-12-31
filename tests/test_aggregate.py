import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from a1risk import aggregate


def rows(count=20, start=0, material="PLA", failures=6):
    return [
        {
            "sample": f"{index + start + 100:032x}",
            "contributor": f"{index % 5:032x}",
            "device": f"{index + start + 1000:032x}",
            "features": {"materials": [material], "secret": "private note"},
            "target": int(index < failures),
            "reason": ("warp" if index < 3 else "other") if index < failures else None,
            "private": "never public",
        }
        for index in range(count)
    ]


class AggregateTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "repo"
        self.root.mkdir()
        self.ledger = base / "private.sqlite"
        self.source = base / "training.jsonl"

    def publish(self, records, ledger=None):
        self.source.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        return aggregate.publish(self.source, ledger or self.ledger, self.root)

    def test_publish_only_mutually_exclusive_qualified_material_rows(self):
        records = rows() + rows(19, 100, "PETG") + rows(20, 200, "ABS")
        records[0]["features"]["materials"] = ["PLA", "PLA-CF"]
        records[-1]["features"]["materials"] = ["ASA"]
        path = self.publish(records)
        # Windows TEMP can use an 8.3 alias while publish() returns a resolved path.
        self.assertEqual(path.relative_to(self.root.resolve()).as_posix(), "dataset/statistics/000001.json")
        raw = path.read_bytes()
        data = aggregate.decode_public(raw)
        self.assertEqual(set(data), {"format", "rows"})
        self.assertEqual([row["material"] for row in data["rows"]], ["PLA", "ABS_ASA"])
        for row in data["rows"]:
            self.assertEqual(row, {
                "material": row["material"], "plates": 20, "failed": 6,
                "contributors": 5, "max_contributor_share_percent": 20,
                "classified_failures": 3,
            })
        self.assertNotIn(b"private", raw)
        self.assertNotIn(records[0]["sample"].encode(), raw)
        self.assertNotIn(records[0]["device"].encode(), raw)
        self.assertNotIn(records[0]["contributor"].encode(), raw)
        self.assertNotIn(b"PETG", raw)
        self.assertEqual(aggregate.material_class(["ABS", "ASA"]), "ABS_ASA")
        self.assertEqual(aggregate.material_class(["PETG", "PLA"]), "OTHER")

    def test_suppression_uses_people_not_devices_and_both_outcomes(self):
        cases = [rows(19), rows(failures=2), rows(failures=18)]
        four_people = rows()
        for index, row in enumerate(four_people):
            row["contributor"] = f"{index % 4:032x}"
        dominated = rows()
        for row in dominated[:5]:
            row["contributor"] = dominated[0]["contributor"]
        cases.extend((four_people, dominated))
        for records in cases:
            self.assertIsNone(self.publish(records))
            self.assertFalse((self.root / "dataset" / "statistics").exists())
        # Exactly 30% and exactly 3 failures are allowed.
        edge = rows(failures=3)
        edge[1]["contributor"] = edge[2]["contributor"] = edge[0]["contributor"]
        row = aggregate.decode_public(self.publish(edge).read_bytes())["rows"][0]
        self.assertEqual(row["max_contributor_share_percent"], 30)
        self.assertIsNone(row["classified_failures"])

    def test_release_ledger_excludes_old_samples_but_allows_unpublished_ones(self):
        initial = rows() + rows(19, 100, "PETG")
        first = self.publish(initial)
        first_content = first.read_bytes()
        self.assertIsNone(self.publish(initial))
        second = self.publish(initial + rows(1, 300, "PETG", 0))
        self.assertEqual(second.name, "000002.json")
        self.assertEqual(aggregate.decode_public(second.read_bytes())["rows"][0]["plates"], 20)
        self.assertEqual(first.read_bytes(), first_content)
        self.assertIsNone(self.publish(initial))
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM published_samples").fetchone()[0], 40)
        with self.assertRaises(ValueError):
            self.publish(rows(start=500), self.ledger.with_name("missing.sqlite"))

    def test_recover_after_ledger_commit_and_fail_on_public_tampering(self):
        records = rows()
        with patch.object(aggregate, "_write_release", side_effect=OSError("synthetic interruption")):
            with self.assertRaises(OSError):
                self.publish(records)
        self.assertIsNone(self.publish(records))
        path = self.root / "dataset" / "statistics" / "000001.json"
        self.assertEqual(aggregate.decode_public(path.read_bytes())["rows"][0]["plates"], 20)
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.publish(rows(start=600))

    def test_verifier_rejects_extra_keys_types_totals_and_small_cells(self):
        valid = aggregate.decode_public(self.publish(rows()).read_bytes())
        malformed = []
        for key, bad in (
            ("material", "ALL"), ("plates", 19), ("plates", True), ("failed", 2),
            ("failed", 18), ("contributors", 4), ("max_contributor_share_percent", 40),
            ("max_contributor_share_percent", 10), ("classified_failures", 2),
            ("classified_failures", 4), ("classified_failures", 3.0),
            ("secret", "custom"),
        ):
            obj = copy.deepcopy(valid)
            obj["rows"][0][key] = bad
            malformed.append(obj)
        malformed.extend(({}, {**valid, "date": "2026-12-19"}, {**valid, "rows": []},
                          {**valid, "rows": valid["rows"] * 2}))
        for obj in malformed:
            with self.subTest(obj=obj), self.assertRaises(ValueError):
                aggregate.validate_public(obj)
        with self.assertRaises(ValueError):
            aggregate.decode_public(aggregate._encode(valid) + b" ")

    def test_classification_uses_all_issues_but_counts_only_failed_plates(self):
        records = rows()
        for i in (0, 1, 2, 7):
            records[i].update(reason=None, failure_layer=None, issue_entries=[
                {"issues": ["other"], "layer": 8},
                {"issues": ["warp", "shift"], "layer": 42},
            ])
        public = self.publish(records).read_bytes()
        material = aggregate.decode_public(public)["rows"][0]
        self.assertEqual((material["plates"], material["failed"], material["classified_failures"]), (20, 6, 3))
        self.assertNotIn(b"issue_entries", public)
        self.assertNotIn(b"warp", public)

    def test_training_validation_and_ledger_location(self):
        for key, value in (("sample", "invalid"), ("target", True), ("reason", "custom"),
                           ("device", "bad"), ("contributor", None),
                           ("features", {"materials": [123]})):
            records = rows()
            records[0][key] = value
            with self.assertRaises(ValueError):
                self.publish(records)
        records = rows()
        with self.assertRaises(ValueError):
            self.publish(records + [records[0]])
        with self.assertRaises(ValueError):
            self.publish(records, self.root / "private.sqlite")


if __name__ == "__main__":
    unittest.main()
