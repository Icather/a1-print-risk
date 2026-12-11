"""Watch one Studio job directory and preserve complete sliced packages."""
import argparse
import json
import shutil
import time
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .slices import PLATE
from .store import open_store


def capture(store, root, path, stat):
    stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    if store.db.execute("SELECT 1 FROM studio_packages WHERE file=? AND modified=? AND size=?", stamp).fetchone():
        return
    with ZipFile(path) as z:
        if not any(PLATE.fullmatch(name) for name in z.namelist()):
            return
    if shutil.disk_usage(store.objects).free < stat.st_size + 256 * 1024**2:
        raise OSError("保存切片的磁盘空间不足")
    with path.open("rb") as f:
        key = store.put(f, stat.st_size)
    if path.stat().st_mtime_ns != stat.st_mtime_ns:
        raise ValueError("切片仍在写入")
    plates = store.index_package(key)
    with store.db:
        store.db.execute("INSERT OR IGNORE INTO studio_packages VALUES(?,?,?,?,?,?)",
                         (*stamp, key, str(root), time.time()))
    print(json.dumps({"package": key, "plates": list(plates), "bytes": stat.st_size}), flush=True)


def run(store, root):
    store.db.execute("""CREATE TABLE IF NOT EXISTS studio_packages(
        file TEXT, modified INTEGER, size INTEGER, package TEXT, folder TEXT, captured REAL,
        PRIMARY KEY(file,modified,size))""")
    seen = {}
    # Studio creates a sibling job directory when a new instance opens a part.
    spool = next((p for p in root.parents if p.name == "bamboo_model"), None)
    cutoff = time.time() - 600
    print("watching", root, flush=True)
    while not (store.root / "停止切片监听").exists():
        dirs = {root}
        if spool:
            dirs.update(d for d in spool.glob("*/*/Metadata") if d.is_dir() and d.stat().st_mtime >= cutoff)
        for path in (p for d in dirs for p in d.glob("*.3mf")):
            if path.name.endswith("_config.3mf"):
                continue
            try:
                st = path.stat()
                generation = (st.st_size, st.st_mtime_ns)
                if seen.get(path) == generation:
                    continue
                capture(store, path.parent, path, st)
                seen[path] = generation
            except (OSError, BadZipFile, ValueError):
                continue
        time.sleep(0.6)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("metadata", type=Path)
    cli.add_argument("--data", default="运行数据")
    args = cli.parse_args()
    if not args.metadata.is_dir() and not any(p.name == "bamboo_model" and p.is_dir() for p in args.metadata.parents):
        cli.error("Studio 作业的 Metadata 目录不存在")
    with open_store(args.data) as store:
        run(store, args.metadata.resolve())
