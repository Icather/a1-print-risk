"""Command line entry point for the print-risk data pipeline."""
import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

from .bambuddy import Client, READ_ERRORS, sync
from .baseline import evaluate, reference_groups, score
from .slices import inspect_slice
from .store import LABELS, open_store
from .vision import Ollama, analyze


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parser():
    app = argparse.ArgumentParser(prog="a1risk", description="A1 切片、打印记录与录像证据")
    app.add_argument("--data", type=Path, default=Path("运行数据"), help="本地样本库目录")
    commands = app.add_subparsers(dest="command", required=True)
    for name, description in [("inspect", "查看各盘切片参数"), ("import", "归档一份切片文件")]:
        sub = commands.add_parser(name, help=description)
        sub.add_argument("file", type=Path)
    collect = commands.add_parser("sync", help="从 Bambuddy 同步 A1 运行记录和附件")
    collect.add_argument("--url", required=True, help="Bambuddy 服务根地址")
    collect.add_argument("--source", required=True, help="该服务的稳定名称")
    collect.add_argument("--printer", required=True, type=int, help="A1 在该服务中的打印机 ID")
    collect.add_argument("--watch", metavar="SECONDS", type=int, help="每轮同步结束后的等待秒数")
    collect.add_argument("--refresh", action="store_true", help="重新下载源端已修复的归档和录像")
    collect.add_argument("--vision-model", help="每轮同步后用本机 Ollama 视觉模型生成候选标签")
    vision = commands.add_parser("vision", help="分析指定来源的待处理录像")
    vision.add_argument("--source", required=True)
    vision.add_argument("--model", required=True)
    commands.add_parser("status", help="查看数据覆盖率")
    commands.add_parser("evaluate", help="按 G-code 分组留出，评估近邻基线")
    preflight = commands.add_parser("score", help="打印前查询同刀路历史和探索性基线")
    preflight.add_argument("file", type=Path)
    preflight.add_argument("--plate", type=int, help="包内盘号，多盘包必填")
    runs = commands.add_parser("runs", help="查看最近同步的运行及附件")
    runs.add_argument("--source", required=True)
    runs.add_argument("--limit", type=int, default=20)
    show = commands.add_parser("show", help="查看一次运行的录像路径、标签和证据")
    review = commands.add_parser("review", help="为抽查的运行记录或纠正人工判断")
    for sub in (review, show):
        sub.add_argument("--source", required=True)
        sub.add_argument("--run", required=True, type=int)
    review.add_argument("label", choices=LABELS, help="填入本盘已核对的人工结果。无录像时请先检查实物，无法核实填 unknown")
    review.add_argument("--confirm-accuracy", action="store_true", help="兼容旧脚本。明确的人工结果已包含本次核对")
    export = commands.add_parser("export", help="导出可用于打印前训练的 JSONL")
    export.add_argument("--include-vision", action="store_true", help="含视觉候选，人工判断优先")
    return app


def export_dataset(store, include_vision):
    dest = store.root / ("含视觉候选样本.jsonl" if include_vision else "已复核样本.jsonl")
    count = 0
    handle = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=store.root, delete=False)
    try:
        with handle:
            for row in store.dataset(include_vision):
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        os.replace(handle.name, dest)
    finally:
        Path(handle.name).unlink(missing_ok=True)
    return {"samples": count, "file": str(dest.resolve())}


def collect(store, args):
    if args.watch is not None and args.watch < 1:
        raise ValueError("同步间隔须大于零")
    client = Client(args.url, os.environ.get("BAMBUDDY_API_KEY"))
    while True:
        try:
            result = sync(store, client, args.source, args.printer, args.refresh)
            if args.vision_model:
                result.update(analyze(store, args.source, Ollama(args.vision_model)))
            emit(result)
            code = int(bool(result["attachment_errors"] or result.get("vision_errors")))
        except (*READ_ERRORS, KeyError) as exc:
            if args.watch is None:
                raise
            print(f"本轮采集失败，下轮重试。{exc}", file=sys.stderr, flush=True)
            code = 1
        if args.watch is None:
            return code
        time.sleep(args.watch)


def execute(args):
    if args.command == "inspect":
        emit(inspect_slice(args.file))
        return 0
    with open_store(args.data) as store:
        if args.command == "import":
            with args.file.open("rb") as handle:
                key = store.put(handle)
            emit({"package_sha256": key, "plates": store.index_package(key)})
        elif args.command == "sync":
            return collect(store, args)
        elif args.command == "status":
            emit(store.stats())
        elif args.command == "evaluate":
            emit(evaluate(reference_groups(store.dataset())))
        elif args.command == "score":
            plates = inspect_slice(args.file)
            plate = args.plate
            if plate is None and len(plates) == 1:
                plate = next(iter(plates))
            if plate not in plates:
                raise ValueError(f"请用 --plate 选择包内盘号 {sorted(plates)}")
            emit({"plate": plate, **score(reference_groups(store.dataset()), plates[plate])})
        elif args.command == "vision":
            result = analyze(store, args.source, Ollama(args.model))
            emit(result)
            return int(bool(result["vision_errors"]))
        elif args.command == "runs":
            if args.limit <= 0:
                raise ValueError("条数须大于零")
            rows = store.db.execute("""SELECT run,state,archive,chosen_plate,video,upstream_verdict
                FROM runs WHERE source=? ORDER BY run DESC LIMIT ?""", (args.source, args.limit))
            emit([dict(row) for row in rows])
        elif args.command == "show":
            row = store.db.execute("SELECT * FROM runs WHERE source=? AND run=?", (args.source, args.run)).fetchone()
            if row is None:
                raise ValueError("未找到这一次打印记录")
            obs = store.db.execute("""SELECT origin,method,label,video,evidence,recorded_at FROM observations
                WHERE source=? AND run=? ORDER BY id""", (args.source, args.run))
            emit({**dict(row), "video_file": str(store.object_path(row["video"]).resolve()) if row["video"] and not store.released(args.source, args.run) else None,
                  "observations": [{**dict(o), "evidence": json.loads(o["evidence"])} for o in obs]})
        elif args.command == "review":
            # The manual review command takes a human conclusion, just like records.review.
            row = store.db.execute("SELECT video FROM runs WHERE source=? AND run=?",
                                   (args.source, args.run)).fetchone()
            missing = row is not None and (not row["video"] or store.released(args.source, args.run))
            store.observe(args.source, args.run, "human", "manual-v1", args.label,
                          evidence={"confirmed_without_video": missing and args.label != "unknown"})
            emit({"run": args.run, "review": args.label})
        elif args.command == "export":
            emit(export_dataset(store, args.include_vision))
    return 0


def main():
    try:
        return execute(parser().parse_args())
    except KeyboardInterrupt:
        return 130
    except (*READ_ERRORS, sqlite3.Error, KeyError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
