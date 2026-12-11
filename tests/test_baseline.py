import unittest

from a1risk.baseline import evaluate, reference_groups, score


def sample(key, height, outcome, origin="human"):
    return {"group_gcode_sha256": key, "target": outcome, "label_origin": origin,
            "features": {"printer_model": "Bambu Lab A1", "max_z_mm": height, "estimated_grams": 10}}


class BaselineTests(unittest.TestCase):
    def test_no_score_until_both_classes_have_independent_groups(self):
        rows = [sample("a", 5, 0), sample("a", 5, 0), sample("b", 20, 1), sample("c", 30, 1, "vision")]
        groups = reference_groups(rows)
        self.assertEqual(evaluate(groups)["status"], "insufficient_data")
        result = score(groups, {"gcode_sha256": "a", "features": rows[0]["features"]})
        self.assertEqual(result["same_toolpath_runs"], 2)
        self.assertNotIn("neighbor_failure_fraction", result)

    def test_leave_whole_toolpath_out_and_compare_with_constant(self):
        rows = [sample("a", 1, 0), sample("b", 2, 0), sample("c", 3, 0),
                sample("d", 90, 1), sample("e", 95, 1), sample("f", 100, 1)]
        groups = reference_groups(rows + [rows[-1]] * 10)
        metrics = evaluate(groups)
        self.assertEqual(metrics["toolpath_groups"], 6)
        self.assertLess(metrics["group_balanced_brier"], metrics["constant_group_balanced_brier"])
        self.assertEqual(metrics, evaluate(reference_groups(rows)))
        result = score(groups, {"gcode_sha256": "f", "features": rows[-1]["features"]})
        self.assertEqual(result["same_toolpath_runs"], 11)
        self.assertEqual(result["neighbor_groups"], 3)
        self.assertAlmostEqual(result["neighbor_failure_fraction"], 2/3)
