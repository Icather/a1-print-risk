"""Explicit local slice association for cloud or incomplete records."""

from pathlib import Path

from .contributions import FINISHED, local_rows
from .dashboard import public_row, rid
from .forecast import plain_gcode
from .slices import inspect_slice


def inspect(path):
    path = Path(path)
    if path.suffix.lower() == ".gcode":
        return {1: plain_gcode(path)[1]}
    if path.suffix.lower() != ".3mf":
        raise ValueError("请选择已切片的 .gcode.3mf 或 .gcode")
    return inspect_slice(path)


def attach(store, *, path, plate, toolpath, selected, version):
    path = Path(path)
    with path.open("rb") as stream:
        key = store.put(stream, path.stat().st_size)
    if path.suffix.lower() == ".gcode":
        import json

        item = plain_gcode(store.object_path(key))[1]
        with store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO plates VALUES(?,?,?,?)",
                (key, 1, item["gcode_sha256"], json.dumps(item["features"])),
            )
        plates = {1: item}
    else:
        plates = store.index_package(key)
    if plate not in plates or plates[plate]["gcode_sha256"] != toolpath:
        raise ValueError("切片或盘号已变化，请重新核对")
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        row = next((r for r in local_rows(store) if rid(r) == selected), None)
        if (
            not row
            or row["state"] not in FINISHED
            or row["toolpath"]
            or public_row(row)["version"] != version
        ):
            raise ValueError("这盘的状态或切片已变化，请刷新后核对")
        # Imported archives use a separate negative range. Never replace an upstream archive.
        slot = store.db.execute(
            "SELECT MIN(0,COALESCE(MIN(archive),0))-1 FROM archives WHERE source=?", (row["source"],)
        ).fetchone()[0]
        store.db.execute("INSERT INTO archives VALUES(?,?,?,NULL)", (row["source"], slot, key))
        store.db.execute(
            "UPDATE runs SET archive=?,chosen_plate=? WHERE source=? AND run=?",
            (slot, plate, row["source"], row["run"]),
        )
    return {"saved": True}
