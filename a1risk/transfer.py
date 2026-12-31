"""Report actual GitHub request-body writes. No credentials enter the progress state."""

import base64
import http.client
import json
import re
import threading
import time
from collections import deque
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import github


class Transfer:
    def __init__(self):
        self.lock = threading.Lock()
        self.stage = "正在核对并加密本批数据"
        self.sent = self.total = 0
        self.samples = deque()
        self.started = self.ended = None

    def update(self, stage, total=None):
        with self.lock:
            self.stage = stage
            if total is not None:
                self.total = total

    def body(self, data):
        # http.client asks for the next piece only after sendall returns.
        with self.lock:
            now = time.monotonic()
            if self.started is None:
                self.started = now
            self.samples.append((now, self.sent))
        for offset in range(0, len(data), 65536):
            piece = data[offset:offset + 65536]
            yield piece
            with self.lock:
                self.sent += len(piece)
                self.ended = time.monotonic()
                self.samples.append((self.ended, self.sent))
        self.update("等待 GitHub 确认分块")

    def average(self):
        with self.lock:
            if self.ended is None:
                return 0
            return self.sent / max(self.ended - self.started, 0.001)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            while len(self.samples) > 1 and self.samples[1][0] <= now - 2:
                self.samples.popleft()
            speed = 0
            if self.samples:
                start, before = self.samples[0]
                speed = (self.sent - before) / max(now - start, 0.001)
            return self.stage, self.sent, self.total, speed


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def payload(raw):
    return {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}


def body_size(size):
    return len(json.dumps(payload(b""))) + 4 * ((size + 2) // 3)


def upload(repo, raw, login, progress):
    # gh api buffers stdin. Stream only the blob POST to the fixed GitHub host
    # so that reading a local pipe cannot be mistaken for uploading.
    if repo.lower() != f"/repos/{login}/{github.NAME}".lower() or not re.fullmatch("[a-zA-Z0-9-]{1,39}", login):
        raise ValueError("无法确认加密分块的目标仓库")
    data = json.dumps(payload(raw)).encode("ascii")
    token = github.run(["auth", "token", "--hostname", "github.com", "--user", login]).strip()
    if not token or not re.fullmatch(rb"[A-Za-z0-9_.-]+", token):
        raise ValueError("无法读取当前 GitHub 登录状态，请重新登录")
    request = Request("https://api.github.com" + repo + "/git/blobs",
                      data=progress.body(data), method="POST",
                      headers={"Content-Type": "application/json", "Content-Length": str(len(data)),
                               "User-Agent": "a1-print-risk", "Accept": "application/vnd.github+json"})
    request.add_unredirected_header("Authorization", "Bearer " + token.decode("ascii"))
    try:
        with build_opener(_NoRedirect()).open(request, timeout=300) as response:
            return json.loads(response.read(65536))
    except HTTPError as exc:
        exc.close()
        raise github.ApiError(exc.code) from None
    except (OSError, http.client.HTTPException, ValueError):
        raise ValueError("分块上传中断，请检查网络后重试同一批次。") from None
