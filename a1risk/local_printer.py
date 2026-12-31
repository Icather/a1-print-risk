"""Authenticated, read-only access to one paired A1's storage and telemetry."""
import ftplib
import json
import posixpath
import shutil
import socket
import ssl

from . import layer_stats
from .pair import target


class PrinterSocket(ssl.SSLSocket):
    def do_handshake(self, *args, **kwargs):
        super().do_handshake(*args, **kwargs)
        names = [value for group in self.getpeercert()["subject"] for field, value in group if field == "commonName"]
        if self.context.serial not in names:
            self.close()
            raise ssl.SSLCertVerificationError("打印机证书与已配对设备不一致")


class PrinterTLS(ssl.SSLContext):
    sslsocket_class = PrinterSocket


def identity(host, ca):
    discovery = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    discovery.check_hostname = False
    discovery.load_verify_locations(cafile=str(ca))
    with socket.create_connection((host,990),8) as conn, discovery.wrap_socket(conn,server_hostname=host) as tls:
        serial = next(v for group in tls.getpeercert()["subject"] for k,v in group if k=="commonName")
    if not (serial.startswith("039") and len(serial)==15):
        raise ValueError("配对地址的证书未标识为受支持的 A1")
    ctx = PrinterTLS(ssl.PROTOCOL_TLS_CLIENT)
    ctx.serial = serial
    ctx.check_hostname = False  # Identified by certified serial, not by its DHCP address.
    ctx.load_verify_locations(cafile=str(ca))
    return serial, ctx


def saved_code(host):
    import win32cred

    record = win32cred.CredRead(target(host), win32cred.CRED_TYPE_GENERIC)
    return record["CredentialBlob"].decode("utf-16-le")


def credentials(host, ca, supplied=None):
    serial, ctx = identity(host, ca)
    return serial, supplied or saved_code(host), ctx


class Storage(ftplib.FTP_TLS):
    def __init__(self, host, code, ctx):
        super().__init__(context=ctx, timeout=20)
        self.host = host
        raw = socket.create_connection((host, 990), self.timeout)
        try:
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
            self.af = self.sock.family
            self.file = self.sock.makefile("r", encoding=self.encoding)
            self.welcome = self.getresp()
            ftplib.FTP.login(self, "bblp", code)
            self.prot_p()
        except BaseException:
            raw.close()
            self.close()
            raise

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        return self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session), size

    def listing(self, folder):
        self.cwd(folder)
        conn = self.transfercmd("LIST")
        with conn, conn.makefile("rb") as f:
            lines = f.read().decode("utf-8", "replace").splitlines()
        self.voidresp()
        files = {}
        for line in lines:
            cols = line.split(maxsplit=8)
            if len(cols) == 9 and cols[0][:1] in ("-", "d") and cols[4].isdigit():
                files[cols[8]] = int(cols[4]) if cols[0][0] == "-" else None
            elif line.strip() and not line.startswith("total "):
                raise ValueError("无法识别 SD 卡目录格式")
        return files

    def timelapses(self):
        root = self.listing("/")
        if "timelapse" in root:
            folder = "/timelapse"
        elif "sdcard" in root and "timelapse" in self.listing("/sdcard"):
            folder = "/sdcard/timelapse"
        else:
            return {}
        return {posixpath.join(folder, name): size for name, size in self.listing(folder).items()
                if size is not None and name.lower().endswith((".avi", ".mp4", ".mkv"))}

    def blob(self, store, path, size):
        if any(c in path for c in "\r\n\x00"):
            raise ValueError("文件名包含无效字符")
        if shutil.disk_usage(store.objects).free < size + 256 * 1024**2:
            raise OSError("归档空间不足，保留 SD 卡文件以便重试")
        self.voidcmd("TYPE I")
        with self.transfercmd("RETR " + path) as sock, sock.makefile("rb") as f:
            digest = store.put(f, size, recording=True)
        self.voidresp()
        return digest


def request_status(client, serial):
    """Request the same read-only status snapshot used on initial subscription."""
    if client.is_connected():
        client.publish(f"device/{serial}/request", json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))


def telemetry(host, serial, code, ctx, events):
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set("bblp", code)
    client.tls_set_context(ctx)
    client.tls_insecure_set(True)  # PrinterTLS still validates the CA chain and serial.
    def connected(c, data, flags, reason, props):
        if reason.is_failure:
            events.put({"connection": str(reason)})
            return
        c.subscribe(f"device/{serial}/report")
    def subscribed(c, data, mid, reasons, props):
        if any(reason.is_failure for reason in reasons):
            events.put({"connection": "状态订阅被拒绝"})
            return
        request_status(c, serial)
    def received(c, data, message):
        try:
            report = json.loads(message.payload).get("print", {})
            if not isinstance(report, dict) or message.retain:
                return
            keep = {k: report[k] for k in ("gcode_state", "gcode_file", "subtask_name", "task_id",
                    "subtask_id", "gcode_start_time", "plate_idx") if k in report}
            keep.update(layer_stats.fields(report))
            if keep:
                events.put(layer_stats.Report(keep))
        except (AttributeError, ValueError):
            pass
    client.on_connect, client.on_subscribe, client.on_message = connected, subscribed, received
    client.on_disconnect = lambda *_: events.put({"_metrics_reset": True})
    client.connect(host, 8883, 45)
    client.loop_start()
    return client
