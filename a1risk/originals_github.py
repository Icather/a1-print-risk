"""Upload a signed, encrypted original batch through the user's GitHub CLI session."""

import base64
import binascii
import hashlib
import re
from pathlib import Path
from urllib.parse import urlencode

from . import github, transfer

MAX_PARTS = 200
MAX_PART_BYTES = 8 * 1024 * 1024 + 16
MAX_MANIFEST_BYTES = 1024 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}")
HEX40 = re.compile(r"[0-9a-f]{40}")


def _blob_sha(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def _manifest(raw, batch, training=False):
    from .originals import verify_manifest

    if training:
        from .originals import TRAINING
        manifest = verify_manifest(raw, kind=TRAINING)
    else:
        manifest = verify_manifest(raw)
    parts = manifest["parts"]
    if (
        manifest["batch"] != batch
        or not HEX64.fullmatch(manifest["author"])
        or not 1 <= len(parts) <= MAX_PARTS
    ):
        raise ValueError("加密数据清单的批次、作者或分块数量不正确")
    expected = {"manifest.json": (len(raw), hashlib.sha256(raw).hexdigest())}
    for index, part in enumerate(parts, 1):
        name = f"{index:06d}.bin"
        if (
            part["name"] != name
            or type(part["size"]) is not int
            or not 16 <= part["size"] <= MAX_PART_BYTES
            or not HEX64.fullmatch(part["sha256"])
        ):
            raise ValueError("加密数据清单的分块名称、长度或摘要不正确")
        expected[name] = (part["size"], part["sha256"])
    return manifest["author"], expected


def _check_bytes(raw, expected):
    if (len(raw), hashlib.sha256(raw).hexdigest()) != expected:
        raise ValueError("加密数据加密文件的长度或摘要与清单不一致")
    return _blob_sha(raw)


def _read_local(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError("加密数据临时目录仅允许普通加密文件")
    with path.open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("加密数据加密文件超过大小限制")
    return raw


def _local_batch(directory, batch, training=False):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("加密数据临时目录无效")
    manifest = _read_local(directory / "manifest.json", MAX_MANIFEST_BYTES)
    author, expected = _manifest(manifest, batch, training)
    if {path.name for path in directory.iterdir()} != set(expected):
        raise ValueError("加密数据临时目录的文件集合与清单不一致")
    for name, specification in expected.items():
        _check_bytes(_read_local(directory / name, specification[0]), specification)
    return author, expected


def _remote_blob(api, repo, sha, limit):
    if not HEX40.fullmatch(sha):
        raise ValueError("GitHub 加密数据对象摘要无效")
    data = api("GET", repo + "/git/blobs/" + sha)
    if (
        data.get("sha") != sha
        or data.get("encoding") != "base64"
        or type(data.get("size")) is not int
        or not 0 <= data["size"] <= limit
    ):
        raise ValueError("GitHub 加密数据对象类型或长度不正确")
    try:
        raw = base64.b64decode("".join(data["content"].splitlines()), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("GitHub 加密数据对象编码不正确") from exc
    if len(raw) != data["size"] or _blob_sha(raw) != sha:
        raise ValueError("GitHub 加密数据对象长度或摘要不正确")
    return raw


def _branch_changes(api, up, base, head, sha, prefix):
    comparison = api("GET", up + "/compare/" + base + "..." + head)
    commits = comparison.get("commits", [])
    files = comparison.get("files", [])
    if (
        comparison.get("ahead_by") != 1
        or len(commits) != 1
        or commits[0].get("sha") != sha
        or len(commits[0].get("parents", [])) != 1
        or commits[0]["parents"][0].get("sha") != comparison.get("merge_base_commit", {}).get("sha")
        or not 2 <= len(files) <= MAX_PARTS + 1
    ):
        raise ValueError("同名加密数据分支的提交差异异常，未改写分支")
    changed = {}
    for file in files:
        path = file["filename"]
        name = path.removeprefix(prefix)
        if (
            not path.startswith(prefix)
            or not (name == "manifest.json" or re.fullmatch(r"[0-9]{6}\.bin", name))
            or name in changed
            or file["status"] != "added"
            or not HEX40.fullmatch(file["sha"])
        ):
            raise ValueError("同名加密数据分支包含其他改动，未改写分支")
        changed[name] = file["sha"]
    return changed, commits[0]["commit"]["tree"]["sha"]


def _check_existing(api, repo, tree, prefix, changed, batch, author, training=False):
    # Git diffs omit the file mode. Verify the immutable subtree as ordinary files.
    for segment in prefix.rstrip("/").split("/"):
        listing = api("GET", repo + "/git/trees/" + tree)
        nodes = [entry for entry in listing["tree"] if entry["path"] == segment]
        if listing.get("truncated") or len(nodes) != 1 or nodes[0]["type"] != "tree":
            raise ValueError("同名加密数据分支的目录结构异常")
        tree = nodes[0]["sha"]
    listing = api("GET", repo + "/git/trees/" + tree)
    if (
        listing.get("truncated")
        or len(listing["tree"]) != len(changed)
        or any(entry["mode"] != "100644" or entry["type"] != "blob" for entry in listing["tree"])
        or {entry["path"]: entry["sha"] for entry in listing["tree"]} != changed
        or "manifest.json" not in changed
    ):
        raise ValueError("同名加密数据分支的文件集合或类型异常")
    raw = _remote_blob(api, repo, changed["manifest.json"], MAX_MANIFEST_BYTES)
    remote_author, expected = _manifest(raw, batch, training)
    if remote_author != author or set(expected) != set(changed):
        raise ValueError("同名加密数据分支的签名作者或文件集合与当前批次不符")
    for name, specification in expected.items():
        if name != "manifest.json":
            raw = _remote_blob(api, repo, changed[name], specification[0])
        _check_bytes(raw, specification)


def _existing_pr(api, up, query):
    prs = api("GET", up + "/pulls?" + query)
    if len(prs) > 1:
        raise ValueError("同名加密数据分支关联多个 PR，请核对")
    return prs[0] if prs else None


def _pr_link(pr, login, branch, sha):
    head = pr.get("head", {})
    base = pr.get("base", {})
    if (
        head.get("ref") != branch
        or head.get("sha") != sha
        or (head.get("repo") or {}).get("full_name", "").lower() != f"{login}/{github.NAME}".lower()
        or base.get("ref") != "main"
        or (base.get("repo") or {}).get("id") != github.UPSTREAM_ID
        or type(pr.get("number")) is not int
        or pr["number"] <= 0
    ):
        raise ValueError("加密数据 PR 的分支或目标仓库与已核对提交不一致")
    return github.WEB + "/pull/" + str(pr["number"])


def submit(directory: Path, batch: str, identity, api=github.request, *, training=False, progress=None) -> str:
    if not isinstance(batch, str) or not HEX64.fullmatch(batch):
        raise ValueError("加密数据批次标识无效")
    directory = Path(directory)
    if progress:
        progress.update("正在核对加密分块、账号与已有 PR")
    author, expected = _local_batch(directory, batch, training)
    if github.account(api) != identity:
        raise ValueError("当前 GitHub 账号已变化，请重新登录并确认")
    login, uid = identity
    up = "/repos/" + github.REPO
    project = api("GET", up)
    if project["id"] != github.UPSTREAM_ID or project["default_branch"] != "main" or project["private"]:
        raise ValueError("上游仓库身份或默认分支已变化")
    channel = "training" if training else "originals"
    title = f"贡献 A1 加密{'训练表' if training else '原件'} · {batch[:10]}"
    branch = f"a1-{channel}-" + batch[:24]
    prefix = f"dataset/{channel}/{batch}/"
    query = urlencode({"state": "all", "head": f"{login}:{branch}", "base": "main"})
    pr = _existing_pr(api, up, query)
    repo = github.fork(api, login, up)
    if repo != up and api("GET", repo).get("private") is not False:
        raise ValueError("加密数据提交要求公开的项目 fork")
    head = branch if repo == up else f"{login}:{branch}"
    ref = repo + "/git/ref/heads/" + branch
    base = api("GET", up + "/git/ref/heads/main")["object"]["sha"]
    existing = github.optional(api, ref)
    if pr and not existing:
        raise ValueError("加密数据 PR 的分支已移除，请核对原 PR")
    uploaded = None
    if not existing:
        if github.optional(api, up + "/contents/" + prefix.rstrip("/") + "?ref=" + base):
            raise ValueError("上游已存在本批次加密数据目录，请先核对")
        tree = api("GET", up + "/git/commits/" + base)["tree"]["sha"]
        entries = []
        uploaded = {}
        total = sum(transfer.body_size(size) for size, _ in expected.values())
        for i, (name, specification) in enumerate(expected.items(), 1):
            raw = _read_local(directory / name, specification[0])
            sha = _check_bytes(raw, specification)
            if progress:
                progress.update(f"正在上传 {i}/{len(expected)}", total)
            if progress and api is github.request:
                obj = transfer.upload(repo, raw, login, progress)
            else:
                obj = api("POST", repo + "/git/blobs", transfer.payload(raw))
            if obj["sha"] != sha:
                raise ValueError("GitHub 返回的加密数据对象摘要与本地不一致")
            uploaded[name] = sha
            entries.append({"path": prefix + name, "mode": "100644", "type": "blob", "sha": sha})
        if progress:
            progress.update("上传完毕，等待 GitHub 确认分支与 PR")
        new_tree = api("POST", repo + "/git/trees", {"base_tree": tree, "tree": entries})["sha"]
        actor = {"name": login, "email": f"{uid}+{login}@users.noreply.github.com"}
        commit = api("POST", repo + "/git/commits", {
            "message": title, "tree": new_tree, "parents": [base], "author": actor, "committer": actor,
        })["sha"]
        try:
            api("POST", repo + "/git/refs", {"ref": "refs/heads/" + branch, "sha": commit})
        except github.ApiError as exc:
            if exc.status != 422:
                raise
            uploaded = None  # A simultaneous submission may have won the branch name.
        existing = github.optional(api, ref)
        if not existing or (uploaded is not None and existing["object"]["sha"] != commit):
            raise ValueError("GitHub 尚未显示本批次分支，请稍后重试")
    if progress and uploaded is None:
        progress.update("已找到同批分支，正在核对文件与 PR")
    sha = existing["object"]["sha"]
    changed, tree = _branch_changes(api, up, base, head, sha, prefix)
    if uploaded is None:
        _check_existing(api, repo, tree, prefix, changed, batch, author, training)
    elif changed != uploaded:
        raise ValueError("加密数据分支的实际差异与待提交文件不一致")
    pr = _existing_pr(api, up, query)
    if not pr:
        try:
            pr = api("POST", up + "/pulls", {
                "title": title, "base": "main", "head": head,
                "body": "本批已授权用于项目研究与训练。请维护者核对来源后离线接收，完成后关闭 PR，请勿合并至 main。",
            })
        except github.ApiError as exc:
            if exc.status != 422:
                raise
            pr = _existing_pr(api, up, query)
            if not pr:
                raise
    return _pr_link(pr, login, branch, sha)
