"""JSON lines and MCP stdio clients for the in-process desktop tool registry."""
import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
from pathlib import Path

CATALOG_REVISION = ".ai-catalog-revision"
MAX_CALL = 1024 * 1024
MAX_REPLY = 16 * MAX_CALL
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def endpoint(root):
    if os.name == "nt":
        import ctypes
        # Desktop launchers and MCP clients need not inherit USERNAME or USER.
        buf = ctypes.create_unicode_buffer(257)
        size = ctypes.c_ulong(len(buf))
        user = buf.value if ctypes.windll.advapi32.GetUserNameW(buf, ctypes.byref(size)) else ""
    else:
        user = str(os.getuid())
    scope = user + "\n" + os.path.normcase(str(Path(root).resolve()))
    return "a1-suite-" + hashlib.sha256(scope.encode()).hexdigest()[:32]


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def validate(value, schema, depth=0):
    """Fail closed on unrecognised types. Keyword subset documented in AI接口.md."""
    if depth > 24:
        raise ValueError("参数嵌套过深")
    if "anyOf" in schema:
        for choice in schema["anyOf"]:
            try:
                validate(value, choice, depth + 1)
                break
            except ValueError:
                continue
        else:
            raise ValueError("参数不符合可选格式")
    kind = schema.get("type")
    valid = {"object": dict, "array": list, "string": str, "boolean": bool,
             "integer": int, "number": (int, float), "null": type(None)}
    if kind is not None and (kind not in valid or not isinstance(value, valid[kind])
                             or (kind in ("number", "integer") and type(value) is bool)):
        raise ValueError("参数类型不符")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("不在可选范围")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        if set(schema.get("required", ())) - value.keys():
            raise ValueError("缺少必要参数")
        for k, v in value.items():
            sub = props.get(k, schema.get("additionalProperties", False))
            if sub is False:
                if "properties" not in schema and "anyOf" in schema:
                    continue
                raise ValueError("未声明的参数")
            if sub is not True:
                validate(v, sub, depth + 1)
    elif isinstance(value, list):
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            raise ValueError("列表不允许重复")
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_CALL):
            raise ValueError("列表长度超限")
        for v in value:
            validate(v, schema.get("items", {}), depth + 1)
    elif isinstance(value, str):
        if "\0" in value or not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_CALL):
            raise ValueError("字符串不合法")
        if "pattern" in schema:
            import re
            if not re.search(schema["pattern"], value):
                raise ValueError("字符串格式不符")
    elif type(value) in (float, int):
        if not math.isfinite(value) or not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise ValueError("数字超出范围")


def catalog_changed(root):
    """Publish a per-library generation, without caching any plugin data or credentials."""
    import tempfile
    import secrets

    temp = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=root, delete=False) as out:
            temp = Path(out.name)
            out.write(secrets.token_hex(16).encode("ascii"))
        os.replace(temp, root / CATALOG_REVISION)
    except OSError:
        # A read-only profile should still allow a direct tools/list.
        if temp:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class CatalogWatch:
    """An idle stdio connection observes only a tiny local revision marker."""
    def __init__(self, root, send):
        self.root = root
        self.send = send
        self.done = threading.Event()
        self.last = self.revision()
        self.thread = threading.Thread(target=self.run, daemon=True, name="mcp-tool-changes")

    def revision(self):
        try:
            if (self.root / ".ai-disabled").is_file():
                return b"disabled"
            path = self.root / CATALOG_REVISION
            if path.is_symlink():
                return None
            with path.open("rb") as f:
                return f.read(32)
        except OSError:
            return None

    def run(self):
        while not self.done.wait(.45):
            revision = self.revision()
            if revision is None or revision == self.last:
                continue
            self.last = revision
            try:
                self.send(encode({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}))
            except (OSError, ValueError):
                return

    def close(self):
        self.done.set()
        self.thread.join(timeout=1)


def connect_desktop(socket, root, timeout):
    """Only reconnect before writing. Once bytes have been sent the outcome may be unknown."""
    name = endpoint(root)
    end = time.monotonic() + timeout
    delay = .05
    while True:
        if (root / ".ai-disabled").exists():
            return False
        socket.connectToServer(name)
        if socket.waitForConnected(1200):
            return True
        socket.abort()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, delay))
        delay = min(.35, delay * 2)


def exchange(root, request, *, reconnect=0):
    from PySide6.QtNetwork import QLocalSocket
    from time import monotonic
    socket = QLocalSocket()
    try:
        data = encode(request)
        if len(data) > MAX_CALL:
            return {"error": "request_too_large"}
        if not connect_desktop(socket, Path(root), reconnect):
            return {"error": "desktop_offline", "message": "请启动同一数据目录的套件，并检查「AI 接口」开关。"}
        socket.write(data)
        socket.flush()
        end = monotonic() + 12
        parts = bytearray()
        while monotonic() < end:
            if socket.bytesAvailable() or socket.waitForReadyRead(300):
                parts.extend(bytes(socket.readAll()))
                if len(parts) > MAX_REPLY:
                    return {"error": "response_too_large"}
                if parts.endswith(b"\n"):
                    return json.loads(parts)
            elif socket.state() == QLocalSocket.UnconnectedState:
                break
        return {"error": "outcome_unknown", "message": "界面暂未返回。请核实实际状态，勿重复执行写操作。"}
    finally:
        socket.abort()


# Only these read endpoints can be polled. Input tools are always submitted exactly once.
_WAITABLE = {"app.request_status", "camera.status", "queue.operation", "orders.operation",
             "queue.preflight", "queue.jobs", "queue.devices", "queue.refresh_devices", "queue.runs"}


def _catalog(result, params, mcp):
    if "tools" not in result:
        return result
    if not mcp:
        prefix = params.get("prefix", "")
        names_only = params.get("names_only", False)
        if (not isinstance(prefix, str) or len(prefix) > 120 or type(names_only) is not bool
                or set(params) - {"prefix", "names_only"}):
            return {"error": "invalid_arguments"}
        selected = [t for t in result["tools"] if t["name"].startswith(prefix)]
        if names_only:
            return {"tools": [t["name"] for t in selected]}
    else:
        selected = result["tools"]
    tools = []
    for t in selected:
        # Client-only option. The desktop and third-party plugins keep their original strict schemas.
        if t["name"] in _WAITABLE and "inputSchema" in t:
            schema = t["inputSchema"]
            props = schema.get("properties", {})
            if "wait_ms" not in props:
                wait = {"type": "integer", "minimum": 0, "maximum": 30000,
                        "description": "客户端最多等候的毫秒数。仅查询回执或相机状态，不重发。"}
                t = {**t, "inputSchema": {**schema, "properties": {**props, "wait_ms": wait}}}
        tools.append(t)
    return {**result, "tools": tools}


def _call_once(request, send):
    name = request.get("name")
    args = request.get("arguments", {})
    if not isinstance(name, str) or not isinstance(args, dict):
        return {"error": "invalid_arguments"}
    if name in _WAITABLE and "wait_ms" in args:
        if "wait_ms" in request:
            return {"error": "invalid_arguments"}
        args = dict(args)
        wait = args.pop("wait_ms")
        request = {**request, "arguments": args, "wait_ms": wait}
    if "wait_ms" not in request:
        return send(request)
    original = dict(request)
    wait = original.pop("wait_ms")
    if type(wait) is not int or not 0 <= wait <= 30000:
        return {"error": "invalid_arguments"}
    end = time.monotonic() + wait / 1000
    reply = send(original)
    interval = 0.12
    while wait and isinstance(reply, dict) and "error" not in reply:
        target = None
        status = reply.get("status")
        if name == "camera.status" and any(
            isinstance(row, dict) and row.get("preview_open") and row.get("stream_state") in ("connecting", "stale")
            for row in reply.get("items", [reply])
        ):
            target = {"name": name, "arguments": args}
        elif status == "running" and isinstance(reply.get("request_id"), str):
            target = {"name": "app.request_status", "arguments": {"request_id": reply["request_id"]}}
        elif status in ("running", "accepted") and isinstance(reply.get("operation_id"), str):
            prefix = name.partition(".")[0]
            if prefix in ("queue", "orders"):
                target = {"name": prefix + ".operation", "arguments": {"operation_id": reply["operation_id"]}}
        if not target:
            break
        remaining = end - time.monotonic()
        if remaining <= interval:
            break
        time.sleep(interval)
        result = send(target)
        if not isinstance(result, dict) or "error" in result or result.get("status") == "not_found":
            # Keep the last trustworthy ID when the app closes or changes versions mid-poll.
            return {**reply, "poll_error": "请核实原回执，勿重发"}
        reply = result
        interval = min(0.8, interval * 1.6)
    return reply


def route(req, send, mcp=True):
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    method = req.get("method")
    if not mcp and "name" in req and not method:
        return _call_once(req, send)
    base = {"jsonrpc": "2.0", "id": req.get("id")}
    if mcp and "id" not in req:
        return None
    params = req.get("params", {})
    if not isinstance(params, dict) or (mcp and req.get("jsonrpc") != "2.0"):
        return {**base, "error": {"code": -32600, "message": "Invalid request"}}
    if method == "initialize":
        v = params.get("protocolVersion")
        result = {"protocolVersion": v if v in VERSIONS else VERSIONS[0],
                  "serverInfo": {"name": "a1-suite", "version": "1.2.0"},
                  "capabilities": {"tools": {"listChanged": True}},
                  "instructions": ("查机选盘优先用可用的 queue.preflight。空闲或待取件用 queue.camera 或 camera.status → camera.open 空闲串流，"
                                   "打开后查 camera.status 的 frame_ready，用完 camera.close。"
                                   "打印中看已有跟拍，状态不明先刷新。开窗或收到帧均不代表清盘。"
                                   "按指定设备调用 queue.authorize。核实取件和空板后再调用 queue.clear_beds。派单和直接打印会立即请求开打。换版与插件更新在后台执行。"
                                   "支持 wait_ms 的查询可等候回执。其余用 app.request_status 或插件的 operation，切勿重发。")}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = _catalog(send({"method": method}), params, mcp)
        if "error" in result and mcp:
            return {**base, "error": {"code": -32001, "message": result.get("message", result["error"])}}
    elif method == "tools/call":
        reply = _call_once({"name": params.get("name"), "arguments": params.get("arguments", {})}, send)
        if not mcp:
            return reply
        result = {"content": [{"type": "text", "text": encode(reply).decode().strip()}],
                  "isError": isinstance(reply, dict) and ("error" in reply or reply.get("status") == "failed")}
    else:
        return {**base, "error": {"code": -32601, "message": "Method not found"}}
    return {**base, "result": result} if mcp else result


def stream(number, io):
    if io is not None:
        return io.buffer
    # Windows GUI executables have no Python console streams, even with inherited pipes.
    import ctypes
    import msvcrt
    import _winapi
    get = ctypes.windll.kernel32.GetStdHandle
    get.restype = ctypes.c_void_p
    proc = _winapi.GetCurrentProcess()
    handle = _winapi.DuplicateHandle(proc, get(number), proc, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
    read = number == -10
    fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDONLY if read else os.O_WRONLY))
    return os.fdopen(fd, "rb" if read else "wb", buffering=65536)


def main():
    from PySide6.QtCore import QCoreApplication
    from .updates import suite_home
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path)
    parser.add_argument("--ai", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--mcp", action="store_true")
    opts = parser.parse_args()
    app = QCoreApplication([sys.argv[0]])
    root = opts.data or (suite_home() if getattr(sys, "frozen", False) else Path.cwd()) / "运行数据"
    watcher = None
    try:
        out = stream(-11, sys.stdout)
        lock = threading.Lock()

        def write(data):
            with lock:
                out.write(data)
                out.flush()

        def relay(request):
            # A short gap is expected while the previous GUI releases the library.
            listing = request.get("method") == "tools/list"
            result = exchange(root, request, reconnect=6 if opts.mcp else 0)
            if opts.mcp and listing and result.get("error") == "desktop_offline":
                # Keep stdio connected. The next successful startup publishes a fresh generation.
                return {"tools": []}
            return result

        if opts.list and not opts.mcp:
            write(encode(_catalog(relay({"method": "tools/list"}), {}, False)))
            return
        inp = stream(-10, sys.stdin)
        initialized = False
        while line := inp.readline(MAX_CALL + 1):
            try:
                if len(line) > MAX_CALL:
                    while line and not line.endswith(b"\n"):
                        line = inp.readline(MAX_CALL + 1)
                    raise ValueError()
                req = json.loads(line.decode("utf-8-sig"))
                result = route(req, relay, opts.mcp)
                if opts.mcp and isinstance(req, dict) and req.get("jsonrpc") == "2.0":
                    if req.get("method") == "initialize" and result and "result" in result:
                        initialized = True
                    elif initialized and not watcher and (req.get("method") in ("notifications/initialized", "tools/list")):
                        watcher = CatalogWatch(root, write)
                        watcher.thread.start()
                if result is None:
                    continue
                data = encode(result)
            except (ValueError, OverflowError, TypeError, RecursionError):
                data = encode({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
            write(data)
    except (OSError, TypeError):
        return
    finally:
        if watcher:
            watcher.close()
