"""Format used by desktop contributions, local checks, AI submissions and PR checks."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

from .contributions import MAX_BYTES, canonical, init, receive, received_rows, validate
from .store import open_store

REPO = "Icather/a1-print-risk"
UPSTREAM_ID = 1492136561
PREFIX = "dataset/contributions/"
PATH = re.compile(PREFIX + r"[a-f0-9]{64}/[a-f0-9]{64}\.json")


def encode(bundle):
    validate(bundle)
    if any(row["data"] and row["data"]["origin"] != "human" for row in bundle["records"]):
        raise ValueError("公开库只接收人工复核记录或撤回")
    for row in bundle["records"]:
        data = row["data"]
        if data and data["recording"] is None and data.get("confirmed_without_video") is not True:
            raise ValueError("无录像记录缺少本人准确性确认，请在新版套件中重新复核")
    raw = canonical(bundle)
    digest = hashlib.sha256(raw).hexdigest()
    path = f"{PREFIX}{bundle['author']}/{digest}.json"
    return path, raw


def decode(path, raw):
    if len(raw) > MAX_BYTES or not PATH.fullmatch(path):
        raise ValueError("贡献路径或大小不正确")
    obj = json.loads(raw)
    if encode(obj) != (path, raw):
        raise ValueError("请保持签名包原始字节和内容寻址路径")
    return obj


def batches(root):
    base = root / PREFIX
    if base.is_symlink():
        raise ValueError("禁止符号链接")
    for p in sorted(base.rglob("*")):
        if p.is_symlink():
            raise ValueError("禁止符号链接")
        if p.is_dir():
            continue
        with p.open("rb") as f:
            yield decode(p.relative_to(root).as_posix(), f.read(MAX_BYTES + 1))


def collect(root, addition=None, export=None):
    seen = set()
    latest = {}
    with tempfile.TemporaryDirectory() as tmp, open_store(tmp) as store:
        init(store)

        def accept(bundle, new):
            for row in bundle["records"]:
                key = bundle["author"], row["sample"]
                rev = row["rev"]
                if (*key, rev) in seen or (new and latest.get(key, 0) >= rev):
                    raise ValueError("样本版本重复或已被取代")
                seen.add((*key, rev))
                latest[key] = max(latest.get(key, 0), rev)
            receive(store, bundle, trusted_file=True)

        for bundle in batches(root):
            accept(bundle, False)
        if addition is not None:
            accept(addition, True)
        if export:
            with export.open("xb") as f:
                for row in received_rows(store):
                    f.write(canonical(row) + b"\n")
        return len(seen)


def review(base, candidate):
    # Run with trusted main code. Never run or import the PR tree.
    def git(*args):
        return subprocess.check_output(["git", "-C", str(candidate), *args])

    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("无效基线")
    diff = git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, "HEAD", "--").split(b"\0")
    if len(diff) != 3 or diff[-1]:
        raise ValueError("数据 PR 只能新增一个 JSON 文件")
    mode, path, _ = diff
    match = re.fullmatch(rb":000000 100644 0{40} ([0-9a-f]{40}) A", mode)
    if not match or not PATH.fullmatch(path.decode("ascii")):
        raise ValueError("只允许新增常规数据文件")
    sha = match[1].decode()
    if int(git("cat-file", "-s", sha)) > MAX_BYTES:
        raise ValueError("签名包超过 2 MiB")
    return decode(path.decode(), git("cat-file", "blob", sha))


def require_withdrawal(packet):
    if any(r["data"] is not None for r in packet["records"]):
        raise ValueError("已停止公开逐盘数据，仅接收历史撤回，请使用加密训练表")


def main():
    parser = argparse.ArgumentParser(description="公开样本库校验与训练数据导出")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    stage = commands.add_parser("stage")
    stage.add_argument("packet", type=Path)
    export = commands.add_parser("export")
    export.add_argument("output", type=Path)
    pr = commands.add_parser("review")
    pr.add_argument("base")
    pr.add_argument("candidate", type=Path)
    args = parser.parse_args()
    root = Path.cwd()
    if args.command == "stage":
        with args.packet.open("rb") as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("签名包超过 2 MiB")
        obj = json.loads(raw)
        path, data = encode(obj)
        require_withdrawal(obj)
        if data != raw:
            raise ValueError("需要套件原始签名文件")
        collect(root, addition=obj)
        dest = root / path
        if dest.resolve() != dest:
            raise ValueError("禁止重定向贡献目录")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as f:
            f.write(data)
        print(path)
        return
    addition = review(args.base, args.candidate) if args.command == "review" else None
    if addition is not None:
        require_withdrawal(addition)
    print("已校验样本版本数", collect(root, addition, getattr(args, "output", None)))


if __name__ == "__main__":
    main()
