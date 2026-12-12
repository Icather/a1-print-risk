"""Local receiver, client delivery and maintainer commands."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .bambuddy import NoRedirect
from .contributions import HEX, MAX_BYTES, canonical, init, receive, received_rows, utc, validate
from .store import open_store


def endpoint(url):
    if not isinstance(url, str):
        raise ValueError("请填写接收端地址")
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("接收端地址格式无效")
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname == "127.0.0.1"):
        raise ValueError("远程贡献需使用 HTTPS，HTTP 仅允许本机 127.0.0.1")
    return url


def deliver(store, url, bundle):
    url = endpoint(url)
    validate(bundle)
    data = canonical(bundle)
    request = Request(url + "/v1/contributions", data=data, headers={"Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            ack = json.loads(response.read(8192))
    except HTTPError as exc:
        if exc.code == 403:
            raise ValueError("请先让接收方添加本机贡献公钥") from exc
        raise ValueError(f"接收端返回 HTTP {exc.code}，本批未记为送达") from exc
    if not isinstance(ack, dict) or ack.get("receipt") != hashlib.sha256(data).hexdigest():
        raise ValueError("回执校验失败，可重试")
    with store.db:
        store.db.executemany(
            """INSERT INTO deliveries VALUES(?,?,?,?)
                ON CONFLICT(endpoint,sample) DO UPDATE SET rev=excluded.rev,sent_at=excluded.sent_at
                WHERE excluded.rev > deliveries.rev""",
            [(url, r["sample"], r["rev"], utc()) for r in bundle["records"]],
        )
    return ack


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/contributions":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BYTES or self.headers.get_content_type() != "application/json":
                return self.send_error(400)
            self.connection.settimeout(15)
            body = json.loads(self.rfile.read(size))
            with open_store(self.server.root) as store:
                reply = canonical(receive(store, body))
        except PermissionError:
            return self.send_error(403)
        except (ValueError, TypeError, RecursionError, OverflowError):
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


def server(root, port):
    with open_store(root) as store:
        init(store)
    service = ThreadingHTTPServer(("127.0.0.1", port), Receiver)
    service.root = root
    return service


def export_received(store, include_vision):
    dest = store.root / ("候选贡献样本.jsonl" if include_vision else "已复核贡献样本.jsonl")
    handle = tempfile.NamedTemporaryFile(dir=store.root, delete=False)
    count = 0
    try:
        with handle:
            for row in received_rows(store, include_vision):
                handle.write(canonical(row) + b"\n")
                count += 1
        os.replace(handle.name, dest)
    finally:
        Path(handle.name).unlink(missing_ok=True)
    return {"samples": count, "file": str(dest.resolve())}


def main():
    app = argparse.ArgumentParser(description="A1 数据接收端")
    app.add_argument("--data", default="运行数据/接收库")
    commands = app.add_subparsers(dest="command", required=True)
    commands.add_parser("serve").add_argument("--port", type=int, default=8791)
    for name in ("allow", "block"):
        commands.add_parser(name).add_argument("author")
    commands.add_parser("import").add_argument("file", type=Path)
    commands.add_parser("export").add_argument("--include-vision", action="store_true")
    commands.add_parser("status")
    args = app.parse_args()
    if args.command == "serve":
        with server(args.data, args.port) as receiver:
            print("http://127.0.0.1:" + str(receiver.server_port), flush=True)
            receiver.serve_forever()
        return
    with open_store(args.data) as store:
        init(store)
        if args.command in ("allow", "block"):
            if not HEX.fullmatch(args.author):
                app.error("请输入完整的 64 位十六进制公钥")
            with store.db:
                if args.command == "allow":
                    store.db.execute("INSERT OR IGNORE INTO allowed_authors VALUES(?)", (args.author,))
                else:
                    store.db.execute("DELETE FROM allowed_authors WHERE author=?", (args.author,))
            result = {args.command: args.author}
        elif args.command == "import":
            if args.file.stat().st_size > MAX_BYTES:
                app.error("贡献包超过 2 MiB")
            result = receive(store, json.loads(args.file.read_bytes()), trusted_file=True)
        elif args.command == "export":
            result = export_received(store, args.include_vision)
        else:
            result = {
                "active": store.db.execute(
                    "SELECT COUNT(*) FROM inbox WHERE payload IS NOT NULL"
                ).fetchone()[0],
                "reviewed_after_dedup": sum(1 for _ in received_rows(store)),
                "with_vision_after_dedup": sum(1 for _ in received_rows(store, True)),
            }
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RecursionError, OverflowError) as error:
        sys.exit(str(error))
