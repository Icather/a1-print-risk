import gc
import importlib.util
import json
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from a1risk.annotations import validate_model

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
HAS_UI = HAS_NUMPY and all(importlib.util.find_spec(s) for s in ("PySide6", "moderngl"))
CODE = b"""G90
M83
G1 X1 Y0 Z0.1 E1
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; layer num/total_layer_count: 1/3
G1 X0 Y0
G1 X10 E1
G1 Y10 E1
G1 X0 E1
G1 Y0 E1
; CHANGE_LAYER
; Z_HEIGHT: 0.4
; layer num/total_layer_count: 2/3
G1 X10 E1
G1 Y10 E1
G1 X0 E1
G1 Y0 E1
; CHANGE_LAYER
; Z_HEIGHT: 0.6
; layer num/total_layer_count: 3/3
G1 X10 E1
G1 Y10 E1
G1 X0 E1
G1 Y0 E1
"""


class AnnotationSchema(unittest.TestCase):
    def test_model_mm_and_layer_bounds(self):
        value = {
            "ref": {"kind": "gcode", "plate": 1, "blob": "b" * 64},
            "strokes": [{"diameter": 1.2, "layer": 10, "points": [[1, 2, 3]]}],
        }
        self.assertIs(validate_model(value), value)
        for invalid in (
            {"layer": 0},
            {"layer": None},
            {"points": [[1, 2]]},
            {"points": [[0, 0, float("nan")]]},
            {"diameter": -1},
            {"frame_pct": 95},
        ):
            with self.assertRaises(ValueError):
                validate_model(
                    {**value, "strokes": [{**value["strokes"][0], **invalid}]}
                )


@unittest.skipUnless(HAS_NUMPY, "desktop extra")
class GeometryTests(unittest.TestCase):
    def setUp(self):
        from a1risk.contributions import init
        from a1risk.store import open_store

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(open_store(self.root))
        init(self.db)
        self.db.record_run("local", {"id": 1, "status": "completed"})
        self.addCleanup(gc.collect)

    def load(self, file, plate=1):
        from a1risk.geometry import resolve

        return resolve(self.root, {}, None, None, None, (file, plate))[0]

    def test_bound_plate_and_cache(self):
        path = self.root / "demo.gcode.3mf"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("Metadata/plate_1.gcode", b"G1 X30")
            z.writestr("Metadata/plate_2.gcode", CODE)
        geo = self.load(path, 2)
        self.assertEqual(geo.layers, 3)
        self.assertEqual(geo.heights, [0.2, 0.4, 0.6])
        self.assertEqual(geo.span(2), (4, 8))
        self.assertEqual(geo.layer_of(4), 2)
        self.assertEqual(len(geo.data), 12)
        self.assertFalse(geo.cached)
        self.assertTrue(self.load(path, 2).cached)
        with self.assertRaises(ValueError):
            self.load(path, 3)

    def test_absolute_retraction_arc_relative_and_empty_layer(self):
        path = self.root / "arcs.gcode"
        path.write_bytes(
            b";LAYER:0\nM82\nG92 E0\nG0 X0 Y0 Z0.2\nG1 X10 E2\nG1 Y4 E1\n"
            b";LAYER:1\n;LAYER:2\nG91\nG1 Z0.4\nG3 X10 Y0 I5 J0 E3\n"
        )
        geo = self.load(path)
        self.assertEqual(geo.span(1), (0, 1))
        self.assertEqual(geo.span(2), (1, 1))
        self.assertGreater(len(geo.data), 5)
        self.assertAlmostEqual(geo.data[-1][1][0], 20)
        self.assertAlmostEqual(geo.data[-1][1][2], 0.6)

    def test_ascii_and_binary_stl(self):
        file = self.root / "model.stl"
        file.write_bytes(
            b"solid test\nvertex 0 0 0\nvertex 20 0 0\nvertex 0 25 0\nendsolid test\n"
        )
        self.assertEqual(self.load(file).bounds[1].tolist(), [20, 25, 0])
        file.write_bytes(
            b"x" * 80 + struct.pack("<I12fH", 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 2, 0, 0)
        )
        self.assertEqual(self.load(file).bounds[1].tolist(), [1, 2, 0])

    def test_model_marks_are_local_and_independent_of_recording(self):
        from a1risk.dashboard import api, local_rows, public_row
        from a1risk.geometry import resolve

        file = self.root / "segments.gcode"
        file.write_bytes(CODE)
        ref = self.load(file).ref
        row = public_row(next(iter(local_rows(self.db))))
        marks = {
            "ref": ref,
            "strokes": [{"layer": 2, "diameter": 2.0, "points": [[5, 0, 0.4]]}],
        }
        api(
            self.db,
            "review",
            {
                "id": row["id"],
                "version": row["version"],
                "confirmed_without_video": True,
                "label": "visible_failure",
                "annotation": {"issues": ["spaghetti"], "layer": 2, "regions": []},
                "model_marks": marks,
            },
        )
        row = public_row(next(iter(local_rows(self.db))))
        self.assertEqual(row["model_strokes"], 1)
        self.assertNotIn(ref["blob"], json.dumps(row))
        self.assertEqual(resolve(self.root, row, None, None, None)[2], marks["strokes"])

    @unittest.skipUnless(HAS_UI, "OpenGL desktop")
    def test_grouped_model_ink_reopens_and_erase_only_affects_the_selected_entry(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QWidget
        from a1risk.annotation_ui import Review
        from a1risk.dashboard import api, local_rows, public_row
        from a1risk.model_view import context

        app = QApplication.instance() or QApplication([])
        try:
            context()
        except Exception as exc:
            self.skipTest("OpenGL context unavailable: " + type(exc).__name__)
        path = self.root / "ink.gcode"
        path.write_bytes(CODE)
        ref = self.load(path).ref
        parent = QWidget()
        parent.root = self.root
        self.addCleanup(parent.deleteLater)

        def row():
            return public_row(local_rows(self.db)[0])

        def submit(**values):
            before = row()
            api(self.db, "review", dict(id=before["id"], version=before["version"],
                                         confirmed_without_video=True, **values))

        def edit():
            dlg = Review(parent, row(), {}, None)
            self.addCleanup(dlg.deleteLater)
            for _ in range(300):
                if not dlg.model.check.isActive():
                    break
                QTest.qWait(10)
            self.assertIsNotNone(dlg.model.view.geo, dlg.model.note.text())
            return dlg

        strokes = [dict(layer=n, diameter=1, points=[[i, 0, n * .2]]) for i, n in enumerate([1, 3, 3])]
        entries = [dict(issues=[key], layer=stroke["layer"], model_strokes=1)
                   for key, stroke in zip(("warp", "shift", "support"), strokes)]
        entries[1]["layer"] = None
        submit(label="visible_failure", annotation={"entries": entries},
               model_marks={"ref": ref, "strokes": strokes})
        dlg = edit()
        self.assertEqual(dlg.model.view.strokes, strokes[:1])
        dlg.entry_list.setCurrentRow(1)
        self.assertEqual(dlg.model.layer.value(), 3)
        self.assertEqual(dlg.layer.value(), 0)  # Viewing ink must not guess the onset.
        self.assertEqual(dlg.model.view.strokes, strokes[1:2])
        dlg.model.clear.click()
        self.assertEqual(dlg.model.view.strokes, [])
        dlg.entry_list.setCurrentRow(2)
        self.assertEqual(dlg.model.view.strokes, strokes[2:])
        dlg.save()
        self.assertEqual(dlg.values["model_marks"]["strokes"], [strokes[0], strokes[2]])
        submit(**dlg.values)
        self.assertEqual(row()["model_strokes"], 2)
        check = edit()
        for index, expected in enumerate((strokes[:1], [], strokes[2:])):
            check.entry_list.setCurrentRow(index)
            self.assertEqual(check.model.view.strokes, expected)
        check.model.layer.setValue(2)
        self.assertEqual(check.layer.value(), 3)
        self.assertIn("第 2 层", check.add_entry.text())
        check.add_entry.click()
        self.assertEqual((len(check.entries), check.layer.value(), check.onset), (4, 2, None))
        self.assertEqual(check.model.view.strokes, [])
        self.assertEqual(check.entries[2]["strokes"], strokes[2:])
        check.reject()
        app.processEvents()

    @unittest.skipUnless(HAS_UI, "OpenGL desktop")
    def test_orbit_switch_and_paint_after_rotation(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import numpy as np
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from a1risk.model_ui import ModelTools
        from a1risk.model_view import context
        from a1risk.replay_ui import Replay

        app = QApplication.instance() or QApplication([])
        try:
            context()
        except Exception as exc:
            self.skipTest("OpenGL context unavailable: " + type(exc).__name__)
        panel = ModelTools(None, {}, Replay(), 3)
        self.addCleanup(panel.close_session)
        v = panel.view
        v.resize(480, 340)
        path = self.root / "angles.gcode"
        path.write_bytes(CODE)
        v.load(self.load(path), [])
        panel.enable()
        panel.show_layer(2)
        panel.only.click()
        v.show()
        self.addCleanup(v.close)
        app.processEvents()
        v.frame()
        self.assertTrue(panel.rotate.isChecked())
        self.assertFalse(v.painting)
        pixels = v.pixels

        def drag(button, start, end):
            QTest.mousePress(v, button, pos=start)
            QTest.mouseMove(v, end)
            QTest.mouseRelease(v, button, pos=end)
            app.processEvents()

        drag(Qt.LeftButton, QPoint(210, 10), QPoint(210, 320))
        self.assertLess(v.axes[2, 2], -0.9)
        self.assertEqual(v.strokes, [])
        self.assertEqual(v.pixels, pixels)
        self.assertAlmostEqual(v.center[2], 0.4, places=4)
        panel.paint.click()
        self.assertTrue(v.painting)
        old = v.axes.copy()
        drag(Qt.RightButton, QPoint(180, 120), QPoint(220, 160))
        self.assertFalse(np.allclose(old, v.axes))
        self.assertEqual(v.strokes, [])
        v.frame()
        y, x = np.nonzero(v.scene.id_map())
        self.assertGreater(len(x), 0)
        QTest.mouseClick(v, Qt.LeftButton, pos=QPoint(int(x[0]), int(y[0])))
        self.assertEqual(v.strokes[-1]["layer"], 2)
        marks = json.dumps(v.strokes)
        panel.rotate.click()
        drag(Qt.LeftButton, QPoint(int(x[0]), int(y[0])), QPoint(240, 170))
        self.assertEqual(json.dumps(v.strokes), marks)
        self.assertEqual(v.layer, 2)
        for action in panel.views.menu().actions():
            action.trigger()
            np.testing.assert_allclose(v.axes @ v.axes.T, np.eye(3), atol=1e-7)
        panel.fit.click()
        self.assertAlmostEqual(v.axes[2, 2], 1.0)
        self.assertEqual(json.dumps(v.strokes), marks)

    @unittest.skipUnless(HAS_UI, "OpenGL desktop")
    def test_depth_pick_single_layer_and_stl(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import numpy as np
        from PySide6.QtCore import QPointF
        from PySide6.QtWidgets import QApplication

        from a1risk.model_view import ModelView, context

        app = QApplication.instance() or QApplication([])
        try:
            context()
        except Exception as exc:  # noqa: BLE001 - headless GL drivers raise platform-specific errors
            self.skipTest("OpenGL context unavailable: " + type(exc).__name__)
        v = ModelView()
        v.resize(420, 340)
        file = self.root / "part.gcode"
        file.write_bytes(CODE)
        v.load(self.load(file), [])
        v.only = True
        v.fit()
        v.dot_count = 0
        for n in (1, 2, 3):
            v.change_layer(n)
            v.frame()
            ids = v.scene.id_map()
            ys, xs = np.nonzero(ids)
            self.assertGreater(len(xs), 100)
            a, b = v.geo.span(n)
            self.assertTrue(np.all((ids[ys, xs] > a) & (ids[ys, xs] <= b)))
            v.dab(QPointF(int(xs[0]), int(ys[0])))
            self.assertEqual(v.strokes[-1]["layer"], n)
        v.change_layer(2)
        v.erase(True)
        self.assertEqual([s["layer"] for s in v.strokes], [1, 3])
        v.reset()
        file = self.root / "part.stl"
        file.write_text(
            "solid test\nvertex 0 0 0\nvertex 20 0 0\nvertex 0 25 0\nendsolid\n"
        )
        v.load(self.load(file), [])
        v.frame()
        y, x = np.nonzero(v.scene.id_map())
        i = len(x) // 2
        v.dab(QPointF(int(x[i]), int(y[i])))
        self.assertIsNone(v.strokes[-1]["layer"])
        self.assertAlmostEqual(v.strokes[0]["points"][0][-1], 0.0)
        v.rotate(80, 0)
        v.frame()
        v.reset()
        app.processEvents()
