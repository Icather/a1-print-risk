"""Small pre-print reference using only human-reviewed prints and slicer features."""
import math
from statistics import fmean, pstdev


def coordinates(features):
    if features.get("printer_model") != "Bambu Lab A1":
        return None
    try:
        values = [float(features[key]) for key in ("max_z_mm", "estimated_grams")]
    except (TypeError, ValueError, KeyError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in values):
        return None
    return tuple(map(math.log1p, values))


def reference_groups(rows):
    groups = {}
    for row in rows:
        point = coordinates(row["features"])
        if row["label_origin"] != "human" or point is None:
            continue
        group = groups.setdefault(row["group_gcode_sha256"], {"point": point, "runs": 0, "failures": 0})
        group["runs"] += 1
        group["failures"] += row["target"]
    return groups


def rate(group):
    return group["failures"] / group["runs"]


def usable(groups):
    # Every leave-one-toolpath-out training fold needs examples of both outcomes.
    return (len(groups) >= 3
            and sum(group["failures"] > 0 for group in groups.values()) >= 2
            and sum(group["runs"] > group["failures"] for group in groups.values()) >= 2)


def nearest_groups(training, point):
    scales = [pstdev(group["point"][i] for group in training.values()) or 1 for i in range(2)]
    def distance(item):
        key, group = item
        return (sum(((x-y)/s)**2 for x, y, s in zip(point, group["point"], scales)), key)
    return sorted(training.items(), key=distance)[:3]


def neighbors(training, point):
    closest = nearest_groups(training, point)
    return fmean(rate(group) for _, group in closest), len(closest)


def evaluate(groups):
    if not usable(groups):
        return {"status": "insufficient_data", "toolpath_groups": len(groups)}
    baseline_loss = naive_loss = 0
    for held, group in groups.items():
        training = {key: value for key, value in groups.items() if key != held}
        estimated, _ = neighbors(training, group["point"])
        naive = fmean(map(rate, training.values()))
        observed = rate(group)
        # Expected per-run squared error within the held-out toolpath.
        baseline_loss += observed * (1-estimated)**2 + (1-observed) * estimated**2
        naive_loss += observed * (1-naive)**2 + (1-observed) * naive**2
    return {"status": "evaluated", "toolpath_groups": len(groups),
            "group_balanced_brier": baseline_loss / len(groups),
            "constant_group_balanced_brier": naive_loss / len(groups)}


def score(groups, sliced_plate):
    key = sliced_plate["gcode_sha256"]
    previous = groups.get(key, {"runs": 0, "failures": 0})
    answer = {"same_toolpath_runs": previous["runs"], "same_toolpath_failures": previous["failures"]}
    point = coordinates(sliced_plate["features"])
    if point is None:
        return {**answer, "status": "unsupported_or_missing_features"}
    if not usable(groups):
        return {**answer, "status": "insufficient_data", "toolpath_groups": len(groups)}
    training = {k: v for k, v in groups.items() if k != key}
    fraction, count = neighbors(training, point)
    return {**answer, "status": "experimental_baseline", "neighbor_groups": count,
            "neighbor_failure_fraction": fraction}
