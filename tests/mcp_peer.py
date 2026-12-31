"""A single initialized stdio client for offline release checks."""
from __future__ import annotations

from pathlib import Path
import json
import queue
import subprocess
import threading
import time


class Client:
    def __init__(self, exe: Path, data: Path):
        self.exe, self.data = exe, data
        self.lines = queue.Queue()
        self.notices = 0
        self.key = 0

    def __enter__(self):
        self.bridge = subprocess.Popen([str(self.exe), "--data", str(self.data), "--mcp"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.reader = threading.Thread(target=self.receive, daemon=True)
        self.reader.start()
        try:
            hello = self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                           "clientInfo": {"name": "A1 release check", "version": "1"}})
            assert hello["capabilities"]["tools"]["listChanged"]
            self.write({"method": "notifications/initialized"})
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def receive(self):
        try:
            for line in self.bridge.stdout:
                self.lines.put(json.loads(line))
        finally:
            self.lines.put(None)

    def write(self, row):
        self.bridge.stdin.write(json.dumps(dict(row, jsonrpc="2.0")).encode() + b"\n")
        self.bridge.stdin.flush()

    def next(self, deadline):
        row = self.lines.get(timeout=max(.01, deadline - time.monotonic()))
        if row is None:
            raise RuntimeError("stdio closed")
        if "method" in row:
            assert row["method"] == "notifications/tools/list_changed" and "id" not in row, row
            self.notices += 1
            return None
        return row

    def rpc(self, method, params):
        self.key += 1
        self.write({"id": self.key, "method": method, "params": params})
        deadline = time.monotonic() + 26
        while time.monotonic() < deadline:
            row = self.next(deadline)
            if row is not None:
                assert row["id"] == self.key and "error" not in row, row.get("error")
                return row["result"]
        raise TimeoutError(method)

    def changed(self, previous):
        deadline = time.monotonic() + 16
        while self.notices <= previous and time.monotonic() < deadline:
            assert self.next(deadline) is None
        assert self.notices > previous

    def catalog(self):
        return {item["name"]: item for item in self.rpc("tools/list", {})["tools"]}

    def call(self, name, /, **args):
        return json.loads(self.rpc("tools/call", {"name": name, "arguments": args})["content"][0]["text"])

    def __exit__(self, *_):
        self.bridge.stdin.close()
        try:
            self.bridge.wait(6)
        except subprocess.TimeoutExpired:
            self.bridge.terminate()
            self.bridge.wait(5)
            raise
        self.reader.join(timeout=1)
        self.bridge.stdout.close()
        self.bridge.stderr.close()
