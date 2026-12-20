import io
import math
import unittest

from a1risk.toolpath_stats import KEYS, extract


def stats(text):
    return extract(io.BytesIO(text.encode()))


class ToolpathTests(unittest.TestCase):
    def test_layers_features_and_retraction(self):
        result = stats("""M83
G1 X90 Y90 E10 F600
; FEATURE: Custom
G1 X100 Y100 E10
; CHANGE_LAYER
; Z_HEIGHT: 0.20
; LAYER_HEIGHT: 0.20
G1 X10 Y10 F600
; start printing object, PRIVATE
; FEATURE: Outer wall
; LINE_WIDTH: 0.5
G1 X20 Y10 E1
G1 E-1
; WIPE_START
G1 X20 Y20 E0.1
; WIPE_END
G1 E0.9
G92 E0
; FEATURE: Support
G1 X30 Y20 E1
; FEATURE: Skirt
G1 X40 Y20 E1
; stop printing object, PRIVATE
; CHANGE_LAYER
; Z_HEIGHT: 0.4
; LAYER_HEIGHT: 0.2
G1 X10 Y10
; start printing object, PRIVATE
; FEATURE: Bridge
M106 S128
G1 X20 Y10 E1
; stop printing object, PRIVATE
; FEATURE: Custom
G1 X255 Y255 E1
""")
        self.assertTrue(set(result) <= KEYS)
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(result["toolpath_layer_count"], 2)
        self.assertAlmostEqual(result["model_extrusion_length_mm"], 20)
        self.assertAlmostEqual(result["support_extrusion_length_mm"], 10)
        self.assertAlmostEqual(result["adhesion_extrusion_length_mm"], 10)
        self.assertAlmostEqual(result["bridge_extrusion_fraction"], .5)
        self.assertAlmostEqual(result["max_bridge_run_mm"], 10)
        self.assertAlmostEqual(result["first_layer_model_area_mm2"], 5, delta=.4)
        self.assertEqual(result["first_layer_model_island_count"], 1)
        self.assertAlmostEqual(result["model_unsupported_area_fraction"], 0)
        self.assertIn("min_object_centroid_support_margin", result)

    def test_absolute_extrusion_coordinate_reset_and_arc(self):
        result=stats("""G90
M82
G1 X10 Y10 F600
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; FEATURE: Outer wall
; LINE_WIDTH: 0.4
G3 X20 Y10 I5 J0 E1
G92 E0 X0
G91
G1 X2 E1
G90
G1 X4 E2
""")
        self.assertAlmostEqual(result["model_extrusion_length_mm"], 5*math.pi+4)
        self.assertGreater(result["first_layer_model_area_mm2"], 0)

    def test_unknown_width_later_layer_preserves_first(self):
        result=stats("""M83
G1 X10 Y10 F600
; CHANGE_LAYER
; Z_HEIGHT: .2
; FEATURE: Outer wall
; LINE_WIDTH: .5
G1 X20 E1
; CHANGE_LAYER
; Z_HEIGHT: .4
; FEATURE: Outer wall
; LINE_WIDTH: invalid
G1 X10 E1
""")
        self.assertIn("first_layer_model_area_mm2", result)
        self.assertNotIn("model_unsupported_area_fraction", result)
        self.assertEqual(result["model_extrusion_length_mm"], 20)

    def test_no_slicer_annotations(self):
        self.assertEqual(stats("G1 X10 Y20 Z.2 E1 F600"), {})


if __name__ == "__main__":
    unittest.main()
