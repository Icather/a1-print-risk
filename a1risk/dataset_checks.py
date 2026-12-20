"""Review dataset boundary changes using trusted code and Git objects only."""

import argparse
import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple

from . import aggregate, contributions, originals, public_data

STATISTICS = re.compile(r"dataset/statistics/([0-9]{6})\.json")
DELIVERY = re.compile(r"dataset/(training|originals)/([0-9a-f]{64})/(manifest\.json|[0-9]{6}\.bin)")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_STATISTICS_BYTES = 16 * 1024
MAX_README_BYTES = 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024


class Change(NamedTuple):
    old_mode: str
    new_mode: str
    old_sha: str
    new_sha: str
    status: str
    path: bytes


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), *args])


def _changes(repository, base):
    require(SHA.fullmatch(base), "无效基线提交")
    raw = _git(repository, "diff", "--raw", "-z", "--no-renames", "--no-abbrev",
               "--no-ext-diff", "--no-textconv", base, "HEAD", "--")
    fields = raw.split(b"\0")
    require(fields.pop() == b"" and len(fields) % 2 == 0, "Git差异格式无效")
    result = []
    for header, path in zip(fields[::2], fields[1::2]):
        match = re.fullmatch(rb":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])", header)
        require(match is not None, "Git差异类型无效")
        result.append(Change(*(field.decode("ascii") for field in match.groups()), path))
    return result


def _tree(repository, revision, prefix):
    result = {}
    raw = _git(repository, "ls-tree", "-r", "-z", "--full-tree", revision, "--", prefix)
    for item in raw.split(b"\0")[:-1]:
        header, path = item.split(b"\t", 1)
        mode, kind, sha = header.decode("ascii").split()
        result[path] = (mode, kind, sha)
    return result


def _added(change):
    require(change.status == "A" and change.old_mode == "000000" and change.old_sha == "0" * 40
            and change.new_mode == "100644", "数据仅允许新增普通文件，禁止修改、删除及链接")


def _blob(repository, sha, limit):
    require(SHA.fullmatch(sha), "Git对象摘要无效")
    require(int(_git(repository, "cat-file", "-s", sha)) <= limit, "数据文件超过大小限制")
    return _git(repository, "cat-file", "blob", sha)


def _path(value):
    try:
        return value.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("数据目录包含未知路径") from exc


def _statistics_number(path):
    match = STATISTICS.fullmatch(path)
    require(match is not None, "未知公开统计文件路径")
    number = int(match[1])
    require(number > 0, "公开统计版号从000001开始")
    return number


def _continuous(numbers):
    require(sorted(numbers) == list(range(1, len(numbers) + 1)), "公开统计版号须连续且唯一")


def _base_statistics(repository, base):
    numbers = []
    for path, (mode, kind, sha) in _tree(repository, base, "dataset/statistics").items():
        require(mode == "100644" and kind == "blob", "历史统计包含非普通文件")
        numbers.append(_statistics_number(_path(path)))
        aggregate.decode_public(_blob(repository, sha, MAX_STATISTICS_BYTES))
    _continuous(numbers)
    return numbers


def _review_statistics(repository, base, changes):
    numbers = _base_statistics(repository, base)
    for change in changes:
        _added(change)
        numbers.append(_statistics_number(_path(change.path)))
        aggregate.decode_public(_blob(repository, change.new_sha, MAX_STATISTICS_BYTES))
    _continuous(numbers)


def _review_readme(repository, change):
    if change.status == "D":
        require(change.old_mode == "100644", "数据说明文件类型异常")
        return
    require(change.status in ("A", "M") and change.new_mode == "100644", "数据说明必须为普通文本文件")
    raw = _blob(repository, change.new_sha, MAX_README_BYTES)
    require(b"\0" not in raw, "数据说明必须为UTF-8文本")
    raw.decode("utf-8")


def _review_withdrawal(repository, base):
    packet = public_data.review(base, repository)
    public_data.require_withdrawal(packet)
    # Only a revision of a genuinely historical sample may enter this legacy area.
    revisions = set()
    latest = {}
    for path, (mode, kind, sha) in _tree(repository, base, "dataset/contributions").items():
        require(mode == "100644" and kind == "blob", "历史样本包含非普通文件")
        bundle = public_data.decode(_path(path), _blob(repository, sha, public_data.MAX_BYTES))
        for row in bundle["records"]:
            key = (bundle["author"], row["sample"])
            version = (*key, row["rev"])
            require(version not in revisions, "历史样本版本重复")
            revisions.add(version)
            latest[key] = max(latest.get(key, 0), row["rev"])
    for row in packet["records"]:
        previous = latest.get((packet["author"], row["sample"]))
        require(previous is not None and row["rev"] > previous, "撤回仅适用于历史已发布样本的更高修订")


def _review_delivery(repository, base, changes):
    require(len(changes) >= 2, "加密传递必须包含清单和完整分块")
    batches = set()
    blobs = {}
    for change in changes:
        _added(change)
        match = DELIVERY.fullmatch(_path(change.path))
        require(match is not None, "加密传递分支只能包含单一批次加密文件")
        folder, batch, name = match.groups()
        batches.add((folder, batch))
        require(name not in blobs, "加密传递分块重复")
        blobs[name] = change.new_sha
    require(len(batches) == 1 and "manifest.json" in blobs, "加密传递只允许一个批次及其清单")
    folder, batch = batches.pop()
    require(not _tree(repository, base, f"dataset/{folder}/{batch}"), "加密批次目录已存在")
    kind = originals.TRAINING if folder == "training" else originals.FORMAT
    raw = _blob(repository, blobs["manifest.json"], MAX_MANIFEST_BYTES)
    manifest = originals.verify_manifest(raw, kind=kind)
    require(manifest["batch"] == batch and raw == contributions.canonical(manifest), "加密清单批次或规范字节不匹配")
    require(re.fullmatch(r"[0-9a-f]{768}", manifest["wrapped"])
            and re.fullmatch(r"[0-9a-f]{128}", manifest["signature"]), "加密密钥或签名编码无效")
    parts = manifest["parts"]
    require(set(blobs) == {"manifest.json", *(part["name"] for part in parts)}, "加密分块集合与清单不匹配")
    if folder == "training":
        require(sum(part["size"] for part in parts) <= 17 * 1024**2, "加密训练表超过大小限制")
    for part in parts:
        data = _blob(repository, blobs[part["name"]], part["size"])
        require(len(data) == part["size"] and hashlib.sha256(data).hexdigest() == part["sha256"],
                "加密分块长度或摘要与清单不匹配")
    return "delivery-" + folder


def review(base, repository):
    """Return the validated change category. The candidate is never imported."""
    changes = _changes(repository, base)
    for change in changes:
        path = change.path.lower().replace(b"\\", b"/")
        if path == b"dataset" or path.startswith(b"dataset/"):
            require(change.path == b"dataset" or change.path.startswith(b"dataset/"), "数据目录路径大小写或分隔符无效")
    dataset = [c for c in changes if c.path == b"dataset" or c.path.startswith(b"dataset/")]
    for change in dataset:
        if change.path == b"dataset/README.md":
            _review_readme(repository, change)
    data = [c for c in dataset if c.path != b"dataset/README.md"]
    if not data:
        return "documentation" if dataset else "other"
    if all(c.path.startswith(b"dataset/statistics/") for c in data):
        _review_statistics(repository, base, data)
        return "statistics"
    if all(c.path.startswith(b"dataset/contributions/") for c in data):
        _review_withdrawal(repository, base)
        return "withdrawal"
    if all(c.path.startswith((b"dataset/training/", b"dataset/originals/")) for c in data):
        require(len(data) == len(changes), "加密传递必须使用独立分支")
        return _review_delivery(repository, base, changes)
    raise ValueError("数据目录包含未知文件、逐行数据或混合数据类型")


def check_statistics(root):
    """Validate the existing main statistics directory in a local checkout."""
    base = Path(root).resolve() / "dataset" / "statistics"
    require(base.resolve() == base, "公开统计目录不得重定向")
    numbers = []
    if base.exists():
        require(base.is_dir(), "公开统计目录必须是目录")
        for path in base.iterdir():
            require(path.is_file() and not path.is_symlink(), "公开统计目录仅允许普通文件")
            numbers.append(_statistics_number("dataset/statistics/" + path.name))
            require(path.stat().st_size <= MAX_STATISTICS_BYTES, "公开统计文件过大")
            aggregate.decode_public(path.read_bytes())
    _continuous(numbers)
    return len(numbers)


def check_main(root):
    """Validate published files and reject accidental delivery merges."""
    root = Path(root).resolve()
    dataset = root / "dataset"
    require(dataset.resolve() == dataset, "公开数据目录不得重定向")
    if dataset.exists():
        require(dataset.is_dir(), "公开数据目录必须是目录")
        for path in dataset.iterdir():
            require(path.name in ("README.md", "statistics", "contributions") and not path.is_symlink(),
                    "主库数据目录含未知文件或加密传递文件")
            if path.name == "README.md":
                require(path.is_file() and path.stat().st_size <= MAX_README_BYTES, "数据说明文件无效")
                raw = path.read_bytes()
                require(b"\0" not in raw, "数据说明必须为UTF-8文本")
                raw.decode("utf-8")
            else:
                require(path.is_dir(), "数据目录结构无效")
        if (dataset / "contributions").exists():
            public_data.collect(root)
    return check_statistics(root)


MESSAGES = {
    "other": "普通代码变更，未新增数据文件。",
    "documentation": "数据说明文本校验通过。",
    "statistics": "公开统计格式、阈值、连续版号与历史文件保护校验通过。",
    "withdrawal": "历史样本签名撤回校验通过。",
    "delivery-training": "加密训练表传递完整性与签名校验通过。等待维护者接收，无需合并；本校验不代表公开统计或明文内容审核。",
    "delivery-originals": "加密原件传递完整性与签名校验通过。等待维护者接收，无需合并；本校验不代表公开统计或明文内容审核。",
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="维护者公开数据目录边界校验")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="检查本地已发布统计")
    check.add_argument("--root", type=Path, default=Path.cwd())
    pr = commands.add_parser("review", help="从可信代码校验候选Git对象")
    pr.add_argument("base")
    pr.add_argument("candidate", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        print("已校验公开统计版本数", check_main(args.root))
        return
    category = review(args.base, args.candidate)
    message = MESSAGES[category]
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(message + "\n")


if __name__ == "__main__":
    main()
