"""Public contributions via the user's own GitHub CLI session. No Git checkout required."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

from .contributions import init, local_rows, prepare, utc
from .dashboard import rid
from .public_data import REPO, UPSTREAM_ID, encode

ENDPOINT = "github://" + REPO
WEB = "https://github.com/" + REPO
LOGIN_ARGS = [
    "auth",
    "login",
    "--hostname",
    "github.com",
    "--web",
    "--git-protocol",
    "https",
    "--skip-ssh-key",
]
OWNER, NAME = REPO.split("/")


def cli():
    if getattr(sys, "frozen", False):
        path = Path(sys._MEIPASS) / "github" / "gh.exe"
        if path.is_file():
            return str(path)
    else:
        path = shutil.which("gh")
        if path:
            return path
    raise ValueError("找不到 GitHub CLI，请重新完整解压便携包")


def environment():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GH_", "GITHUB_"))}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1", GIT_TERMINAL_PROMPT="0")
    return env


class ApiError(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(
            {
                401: "GitHub 登录已失效，请重新登录",
                403: "GitHub 拒绝访问，请检查权限或稍后重试",
                404: "GitHub 找不到目标仓库或分支",
                422: "GitHub 未接受该分支或 PR，请检查同名分支和已有 PR 后重试",
            }.get(status, "GitHub 请求未完成，请核对登录和网络后重试")
        )


def run(args, payload=None):
    try:
        process = subprocess.run(
            [cli(), *args],
            input=json.dumps(payload).encode() if payload is not None else b"",
            capture_output=True,
            check=False,
            env=environment(),
            timeout=300 if any("/git/blobs" in arg for arg in args) else 45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("无法连接 GitHub 或等待超时。已公开的步骤不会回滚，可重试同一批次。") from exc
    if process.returncode:
        status = re.search(rb"HTTP (\d{3})\b", process.stderr)
        raise ApiError(int(status[1]) if status else 0)
    return process.stdout


def request(method, path, body=None):
    args = ["api", "--hostname", "github.com", "--method", method, path]
    if body is not None:
        args.extend(["--input", "-"])
    data = run(args, body)
    return json.loads(data) if data else None


def account(api=request):
    user = api("GET", "/user")
    if not re.fullmatch("[a-zA-Z0-9-]{1,39}", user["login"]) or type(user["id"]) is not int:
        raise ValueError("无法确认 GitHub 账号")
    return user["login"], user["id"]


def logout(identity):
    if account() != identity:
        raise ValueError("当前 GitHub 账号已切换，请重新连接")
    run(["auth", "logout", "--hostname", "github.com", "--user", identity[0]])


def preview(store, selected=None):
    init(store)
    only = None
    if selected is not None:
        only = {(r["source"], r["run"]) for r in local_rows(store) if rid(r) == selected}
    return prepare(store, endpoint=ENDPOINT, only=only, public=True)


def branch_for(path):
    return "a1-data-" + Path(path).stem[:24]


def instructions(bundle=None):
    return f"请在桌面端预览并授权加密训练表或原件。不要公开逐盘数据。{WEB}/blob/main/三层数据说明.md"


def optional(api, path):
    try:
        return api("GET", path)
    except ApiError as exc:
        if exc.status != 404:
            raise
        return None


def fork(api, login, upstream):
    if login.lower() == OWNER.lower():
        return upstream
    repo = f"/repos/{login}/{NAME}"
    data = optional(api, repo)
    if not data:
        api("POST", upstream + "/forks", {"default_branch_only": True})
        for _ in range(12):
            time.sleep(2)
            data = optional(api, repo)
            if data and optional(api, repo + "/git/ref/heads/main"):
                break
        else:
            raise ValueError("GitHub 正在准备 fork，请稍后重试同一批次")
    if (
        not data.get("fork")
        or data.get("source", {}).get("id") != UPSTREAM_ID
        or data.get("owner", {}).get("login", "").lower() != login.lower()
    ):
        raise ValueError("账号下的同名仓库不是本项目的 fork，已停止，未改写该仓库")
    return repo


def submit(bundle, identity, api=request):
    path, raw = encode(bundle)
    if any(item["data"] is not None for item in bundle["records"]):
        raise ValueError("旧 GitHub 通道仅支持撤回，请改用加密训练表")
    if account(api) != identity:
        raise ValueError("当前 GitHub 账号已变化，请重新登录并确认")
    login, uid = identity
    up = "/repos/" + REPO
    project = api("GET", up)
    if project["id"] != UPSTREAM_ID or project["default_branch"] != "main" or project["private"]:
        raise ValueError("上游仓库身份或默认分支已变化")
    branch = branch_for(path)
    head = f"{login}:{branch}"
    query = urlencode({"state": "all", "head": head, "base": "main"})
    prs = api("GET", up + "/pulls?" + query)
    if prs:
        pr = prs[0]
        if not pr.get("merged_at") and pr["state"] != "open":
            raise ValueError(f"同一批次的 PR #{int(pr['number'])} 已关闭。请先检查原 PR 或修订记录。")
    else:
        pr = None
    if optional(api, up + "/contents/" + path + "?ref=main"):
        return WEB + "/blob/main/" + path
    if pr and pr.get("merged_at"):
        raise ValueError("历史 PR 已合并但当前主库中没有该文件，请先核对历史")
    target = fork(api, login, up)
    if target == up:
        head = branch
    ref = target + "/git/ref/heads/" + branch
    base = api("GET", up + "/git/ref/heads/main")["object"]["sha"]
    existing = optional(api, ref)
    if pr and not existing:
        raise ValueError("原 PR 的分支已移除，请先核对")
    if not existing:
        api("POST", target + "/git/refs", {"ref": "refs/heads/" + branch, "sha": base})
    blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    comparison = up + "/compare/main..." + head

    def check_branch():
        diff = api("GET", comparison)
        files = diff.get("files", [])
        if not diff["ahead_by"] and not files:
            return False
        if (
            diff["ahead_by"] != 1
            or len(files) != 1
            or files[0]["filename"] != path
            or files[0]["status"] != "added"
            or files[0]["sha"] != blob
        ):
            raise ValueError("同名分支已有其他改动，已停止，未覆盖分支")
        return True

    title = f"撤回历史 A1 数据 · {len(bundle['records'])} 条 · {Path(path).stem[:10]}"
    uploaded = check_branch() if existing else False
    if not uploaded:
        if pr:
            raise ValueError("原 PR 内容已变化，请先检查")
        actor = {"name": login, "email": f"{uid}+{login}@users.noreply.github.com"}
        api(
            "PUT",
            target + "/contents/" + path,
            {
                "message": title,
                "branch": branch,
                "content": base64.b64encode(raw).decode(),
                "author": actor,
                "committer": actor,
            },
        )
        if not check_branch():
            raise ValueError("GitHub 尚未显示本批文件，请稍后重试")
    if not pr:
        pr = api(
            "POST",
            up + "/pulls",
            {
                "title": title,
                "base": "main",
                "head": head,
                "body": "本次仅撤回过往记录。请运行公开库格式与签名校验。",
            },
        )
    return WEB + "/pull/" + str(int(pr["number"]))


def publish(store, selected, bundle, identity, api=request):
    if bundle and any(r["data"] is not None for r in bundle["records"]):
        raise ValueError("请使用加密训练表")
    if not bundle or preview(store, selected) != bundle:
        raise ValueError("待提交记录已变化，请重新预览确认")
    link = submit(bundle, identity, api)
    with store.db:
        store.db.executemany(
            """INSERT INTO deliveries VALUES(?,?,?,?) ON CONFLICT(endpoint,sample)
            DO UPDATE SET rev=excluded.rev,sent_at=excluded.sent_at WHERE excluded.rev>deliveries.rev""",
            [(ENDPOINT, row["sample"], row["rev"], utc()) for row in bundle["records"]],
        )
        store.db.execute("INSERT OR REPLACE INTO preferences VALUES('last_github_pr',?)", (link,))
    return link
