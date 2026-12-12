import io
import tempfile
import unittest
from pathlib import Path

from a1risk.acceptance import match_package, match_video, close_live_run
from a1risk.studio_capture import capture
from a1risk.store import open_store
from test_pipeline import sliced


class Card:
    def __init__(self, data):
        self.data = data

    def listing(self, folder):
        if folder == "/cache":
            return {"example.gcode.3mf": len(self.data)}
        return {}

    def blob(self, store, path, size):
        return store.put(io.BytesIO(self.data), size)


class FirstPrintTests(unittest.TestCase):
    def test_sent_plate_requires_same_toolpath_as_printer(self):
        with tempfile.TemporaryDirectory() as tmp, open_store(tmp) as store:
            root = Path(tmp)
            path = root / ".123.0.3mf"
            path.write_bytes(sliced((4,)))
            capture(store,root,path,path.stat())
            state = {"source":"test","run":1,"report":{"subtask_name":"example"},"before_packages":{}}
            match_package(store,Card(sliced((3,))),state,str(root))
            self.assertNotIn("package",state)
            state.pop("checked")
            match_package(store,Card(sliced((4,))),state,str(root))
            self.assertEqual(state["plate"],4)

    def test_multiple_new_videos_are_not_claimed(self):
        class MultipleVideos:
            def timelapses(self):
                return {"old.mp4":4, "a.mp4":6, "b.mp4":9}
        state = {"before_video":{"old.mp4":4}}
        for _ in range(2):
            match_video(None,MultipleVideos(),state)
        self.assertNotIn("video",state)

    def test_missing_recording_leaves_a_record_and_arms_for_next_print(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"source":"lab","run":9,"folder":"example","host":"host",
                     "report":{"gcode_state":"FINISH"},"package":"first"}
            fresh = close_live_run(Path(tmp),state,"video missing")
            self.assertTrue((Path(tmp)/"实打_9.json").exists())
            self.assertEqual(fresh["stage"],"pairing")
            self.assertNotIn("package",fresh)
            self.assertNotIn("run",fresh)
