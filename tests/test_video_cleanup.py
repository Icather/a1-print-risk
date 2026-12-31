import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1risk import bambuddy, contributions, dashboard, video_cleanup as clean
from a1risk.store import open_store


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "运行数据"
        self.store = self.enterContext(open_store(self.root))
        contributions.init(self.store)
        self.digest = self.add(self.store, 1)
        self.path = self.store.object_path(self.digest)
        self.store.observe("s", 1, "human", "review-v2", "visibly_complete", self.digest, {"reason": None})

    def add(self, store, n, data=b"video", state="completed"):
        key = store.put(io.BytesIO(data))
        with store.db as db:
            db.execute("INSERT INTO runs(source,run,state,video,video_ref) VALUES('s',?,?,?,'passive-v1')",
                       (n, state, key))
            db.execute("INSERT INTO camera_timelines VALUES('s',?,?,?)", (n, key, "[]"))
            db.execute("INSERT INTO layer_events(source,run,received_ms,layer,state) VALUES('s',?,0,1,'RUNNING')", (n,))
        return key

    def test_release_preserves_review_events_slice_and_history(self):
        package = self.store.put(io.BytesIO(b"slice"))
        with self.store.db as db:
            db.execute("INSERT INTO archives VALUES ('s',1,?,NULL)", (package,))
            db.execute("UPDATE runs SET archive=1,chosen_plate=1")
            db.execute("INSERT INTO plates VALUES (?,1,?,?)", (package, "a"*64, json.dumps(
                {"printer_model":"Bambu Lab A1","layer_count":3,"filament_type":["PETG"]})))
        def snapshot():
            return [[tuple(r) for r in self.store.db.execute("SELECT * FROM "+t)]
                    for t in ("runs","observations","layer_events","camera_timelines","plates")]
        def row():
            return contributions.local_rows(self.store)[0]
        before = snapshot()
        old = dashboard.public_row(row())
        original = contributions.candidate(row())
        videos = clean.scan(self.root)
        self.assertEqual(len(videos), 1)
        self.assertEqual(clean.release(self.root, videos), (videos, []))
        self.assertFalse(self.path.exists())
        self.assertTrue(self.store.object_path(package).exists())
        self.assertEqual(snapshot(), before)
        self.assertEqual(original, contributions.candidate(row()))
        item = dashboard.public_row(row())
        self.assertNotEqual(item["version"], old["version"])
        self.assertFalse(item["video"])
        self.assertTrue(item["video_released"])
        self.assertFalse(clean.scan(self.root))
        self.assertEqual(dashboard.api(self.store, "frames", item), {"frames":[]})
        self.assertEqual(self.store.stats()["runs_with_video"], 0)
        with self.assertRaises(ValueError):
            self.store.observe("s", 1, "human", "review-v2", "visible_failure", self.digest)
        client = Mock()
        bambuddy.sync_video(self.store, client, "s", {"id":1, "archive_id":1, "timelapse_path":"v"}, False)
        client.blob.assert_not_called()

    def test_shared_directory_and_non_video_digest(self):
        other = self.root / "多机" / "A1-192.168.1.2"
        other.mkdir(parents=True)
        (other/"附件存储位置.txt").write_text(str(self.store.objects), encoding="utf8")
        with open_store(other) as second:
            self.add(second, 2)
            key = self.add(second, 3, b"other")
            self.assertEqual([v.run for v in clean.scan(other)], [3])
            with self.store.db as db:
                db.execute("INSERT INTO archives VALUES('s',2,?,NULL)", (key,))
            self.assertEqual(clean.scan(self.root), [])

    def test_active_staging_stale_selection_corruption_and_locked_file(self):
        self.add(self.store, 2, b"live", "printing")
        self.add(self.store, 3, b"pending", "interrupted")
        self.add(self.store, 4, b"archive")
        (self.root/"连续采集.json").write_text(json.dumps({"stage":"collecting","run":4}),encoding="utf8")
        v = clean.scan(self.root)
        self.assertEqual([x.run for x in v], [1])
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(len(clean.release(self.root, v)[1]), 1)
        self.assertFalse(self.store.released("s",1))
        self.store.observe("s", 1, "human", "review-v2", "visible_failure", self.digest)
        self.assertFalse(clean.release(self.root, v)[0])
        self.path.write_bytes(b"wrong")
        self.assertFalse(clean.release(self.root, clean.scan(self.root))[0])
        self.assertTrue(self.path.exists())

    def test_defects_are_not_quick_selected_as_success(self):
        self.store.observe("s", 1, "human", "review-v2", "visibly_complete", self.digest,
                           {"annotation": {"issues": ["other"], "layer": 3, "regions": []}})
        self.assertEqual(clean.scan(self.root)[0].verdict, "defect")

    def test_legacy_database_and_fleet(self):
        with self.store.db as db:
            db.execute("DROP TABLE released_videos")
            db.execute("DROP TABLE contribution_receipts")
        self.assertFalse(contributions.local_rows(self.store)[0]["released"])
        self.assertEqual(len(clean.release(self.root, clean.scan(self.root))[0]),1)
        self.assertTrue(self.store.released("s",1))

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("PySide6"), "desktop only")
    def test_quick_select_contributed_uses_each_library_and_keeps_confirmation(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
        from a1risk.github import WEB
        from a1risk.video_cleanup_ui import Cleanup

        app = QApplication.instance() or QApplication([])
        second_video = self.add(self.store, 2, b"contributed failure", state="failed")
        record = contributions.rid({"source": "s", "run": 2})
        contributions.save_receipts(self.store, [record], "originals", "1" * 64, WEB + "/pull/11")
        other = self.root / "多机" / "A1-192.168.1.2"
        with open_store(other) as store:
            other_video = self.add(store, 2, b"same run number, other device")
            # This library predates encrypted receipts and has a legacy GitHub delivery.
            self.add(store, 3, b"legacy")
            with store.db as db:
                db.execute("CREATE TABLE exchange (source TEXT, run INT, sample TEXT)")
                db.execute("CREATE TABLE deliveries (endpoint TEXT, sample TEXT, rev INT)")
                db.execute("INSERT INTO exchange VALUES ('s', 3, 'sample')")
                db.execute("INSERT INTO deliveries VALUES ('github://Icather/a1-print-risk','sample',1)")
            other_path = store.object_path(other_video)
        popup = Cleanup(None, clean.scan(self.root))
        self.assertFalse(popup.chosen)
        popup.mark("all")
        next(b for b in popup.findChildren(QPushButton) if b.text() == "只选已贡献").click()
        self.assertEqual({(v.root, v.run) for v in popup.chosen}, {(self.root, 2), (other, 3)})
        self.assertTrue(popup.remove.isEnabled())
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No) as warning:
            popup.ask()
        warning.assert_called_once()
        self.assertFalse(popup.result())
        for path in (self.path, self.store.object_path(second_video), other_path):
            self.assertTrue(path.exists())
        popup.reject()
        app.processEvents()

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("PySide6"), "desktop only")
    def test_native_cleanup_cancel_and_confirm(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox
        from a1risk.video_cleanup_ui import Cleanup, clean_videos
        app = QApplication.instance() or QApplication([])
        self.add(self.store, 2, b"keep")
        popup = Cleanup(None, clean.scan(self.root))
        self.assertFalse(popup.chosen)
        popup.mark("good")
        self.assertEqual([v.run for v in popup.chosen], [1])
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No):
            popup.ask()
        self.assertFalse(popup.result())
        self.assertTrue(self.path.exists())
        def select():
            window = app.activeModalWidget()
            window.mark("good")
            window.ask()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes), patch.object(
                QMessageBox, "information") as done:
            QTimer.singleShot(60, select)
            clean_videos(self.root)
            done.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertEqual([v.run for v in clean.scan(self.root)], [2])
