"""Local device observations. Camera frames and public contributions are independent."""

import time

from . import privacy

# Device deltas are untrusted. A speed level is not a percentage.
LIMITS = {
    "layer_num": (0, 50000),
    "total_layer_num": (0, 50000),  # A zero count is evidence for built-in calibration.
    "spd_mag": (1, 1000),
    "spd_lvl": (1, 4),
    "nozzle_temper": (0, 500),
    "nozzle_target_temper": (0, 500),
    "bed_temper": (0, 200),
    "bed_target_temper": (0, 200),
    "mc_percent": (0, 100),
    "mc_remaining_time": (0, 1000000),
}
IMMEDIATE = ("layer_num", "spd_mag", "spd_lvl", "nozzle_target_temper", "bed_target_temper")


class Report(dict):
    """Timestamp receipt before an FTP transfer can delay the consumer."""

    def __init__(self, values):
        super().__init__(values)
        self.received_ms = time.time_ns() // 1_000_000


def fields(report):
    result = {}
    for name, (lo, hi) in LIMITS.items():
        value = report.get(name)
        if type(value) is int or (name.endswith("_temper") and type(value) is float):
            if lo <= value <= hi:
                result[name] = value
    return result


def merge_speed(status, event):
    # Do not show an old multiplier during a mode change split across two deltas.
    if "spd_lvl" in event and event["spd_lvl"] != status.get("spd_lvl"):
        status.pop("spd_mag", None)
    for name in ("spd_mag", "spd_lvl"):
        if name in event:
            status[name] = event[name]


def observe(store, state, event):
    """Store layer, speed, pause and target changes immediately, other samples at 15 s."""
    machine = state["report"].get("gcode_state")
    if (state.get("stage") != "printing" or machine not in ("RUNNING", "PAUSE", "PREPARE", "SLICING")
            or not event or privacy.paused(store.root)):
        return
    run = state["run"]
    prev = state.get("layer_status", {})
    if prev.get("run") != run:
        prev = {}
    delta = fields(event)
    current = {**prev, "run": run, "state": machine}
    merge_speed(current, delta)
    current.update(delta)
    state["layer_status"] = current
    if machine in ("PREPARE", "SLICING"):
        current.pop("layer_num", None)
        return
    n = current.get("layer_num")
    if not n or n > (current.get("total_layer_num") or 50000):
        return
    stamp = getattr(event, "received_ms", None) or time.time_ns() // 1_000_000
    changed = machine != prev.get("state") or any(current.get(k) != prev.get(k) for k in IMMEDIATE)
    if not changed and "saved_ms" in prev and 0 <= stamp - prev["saved_ms"] < 15000:
        return
    with store.db:
        store.db.execute(
            """INSERT INTO layer_events
               (source,run,received_ms,layer,state,speed_pct,speed_level,nozzle_c,nozzle_target_c,
                bed_c,bed_target_c,progress_pct,remaining_min)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (state["source"], run, stamp, n, machine, current.get("spd_mag"),
             current.get("spd_lvl"), current.get("nozzle_temper"), current.get("nozzle_target_temper"),
             current.get("bed_temper"), current.get("bed_target_temper"), current.get("mc_percent"),
             current.get("mc_remaining_time")),
        )
    current["saved_ms"] = stamp


def history(store, key):
    from .dashboard import rid

    row = next((r for r in store.db.execute("SELECT source,run FROM runs") if rid(r) == key), None)
    if row is None:
        raise ValueError("未找到本盘记录")
    return [dict(r) for r in store.db.execute(
        """SELECT layer,received_ms,state,speed_pct,speed_level,nozzle_c,nozzle_target_c,
                  bed_c,bed_target_c,progress_pct,remaining_min
           FROM layer_events WHERE source=? AND run=? ORDER BY id""", tuple(row)
    )]
