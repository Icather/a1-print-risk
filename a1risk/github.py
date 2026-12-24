"""GitHub account and fork helpers for encrypted training tables and originals."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = "Icather/a1-print-risk"
UPSTREAM_ID = 1492136561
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
