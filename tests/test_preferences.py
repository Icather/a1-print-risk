from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from a1risk import preferences


class PreferencesTests(unittest.TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.local)}))
        self.file = self.local / "A1PrintRisk" / "界面偏好.json"

    def test_missing_file_returns_frozen_defaults_without_creating_directories(self):
        self.assertEqual(preferences.path(), self.file)
        defaults = preferences.load()
        self.assertEqual(defaults, preferences.Preferences("system", 0, True, False, "auto"))
        with self.assertRaises(FrozenInstanceError):
            defaults.rail = "wide"
        self.assertFalse(self.file.parent.exists())

    def test_round_trip_uses_only_the_user_preferences_file(self):
        value = preferences.Preferences("off", 165, False, True, "wide")
        preferences.save(value)

        self.assertEqual(preferences.load(), value)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), {
            "mode": "off", "cap": 165, "smooth": False, "meter": True, "rail": "wide",
        })
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_load_preserves_valid_fields_and_ignores_unknown_or_invalid_fields(self):
        self.file.parent.mkdir()
        self.file.write_text(json.dumps({
            "mode": "full", "cap": True, "smooth": 0, "meter": True,
            "rail": "unknown", "other": "ignored",
        }), encoding="utf-8-sig")

        self.assertEqual(preferences.load(), preferences.Preferences("full", 0, True, True, "auto"))

    def test_missing_fields_keep_defaults(self):
        self.file.parent.mkdir()
        self.file.write_text('{"rail": "compact"}', encoding="utf-8")
        self.assertEqual(preferences.load(), preferences.Preferences(rail="compact"))

    def test_corrupt_files_and_invalid_document_types_return_defaults(self):
        self.file.parent.mkdir()
        for raw in (b"{", b"\xff", b"null", b"[]", b"144"):
            with self.subTest(raw=raw):
                self.file.write_bytes(raw)
                self.assertEqual(preferences.load(), preferences.Preferences())

    def test_all_supported_frame_caps_are_preserved(self):
        for cap in (0, 60, 90, 120, 144, 165, 240):
            with self.subTest(cap=cap):
                preferences.save(preferences.Preferences(cap=cap))
                self.assertEqual(preferences.load().cap, cap)

    def test_invalid_saves_leave_the_existing_file_unchanged(self):
        defaults = preferences.Preferences()
        preferences.save(defaults)
        previous = self.file.read_bytes()
        for changes in (
            {"mode": []}, {"cap": False}, {"cap": 60.0}, {"cap": 75},
            {"smooth": 1}, {"meter": 0}, {"rail": ""},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                preferences.save(replace(defaults, **changes))
        with self.assertRaises(ValueError):
            preferences.save({})
        self.assertEqual(self.file.read_bytes(), previous)

    def test_failed_atomic_replace_preserves_old_file_and_cleans_up(self):
        value = preferences.Preferences(cap=90)
        preferences.save(value)

        with patch.object(Path, "replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                preferences.save(preferences.Preferences(cap=240))

        self.assertEqual(preferences.load(), value)
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
