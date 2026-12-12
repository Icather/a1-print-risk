"""User-initiated Bambu account login and passive per-device MQTT monitoring."""

import argparse
import hashlib
import json
import os
import queue
import re
import ssl
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import layer_stats, privacy
from .acceptance import ACTIVE, TERMINAL, now, record, save
from .store import open_store

SESSION = "拓竹账号.dpapi"
HOSTS = {
    "cn": ("https://api.bambulab.cn", "cn.mqtt.bambulab.com"),
    "global": ("https://api.bambulab.com", "us.mqtt.bambulab.com"),
}
LOGIN = "/v1/user-service/user/login"
EMAIL = "/v1/user-service/user/sendemail/code"
SMS = "https://bambulab.cn/api/v1/user-service/user/sendsmscode"
PROFILE = "/v1/design-user-service/my/preference"
DEVICES = "/v1/iot-service/api/user/bind"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(region, endpoint, *, body=None, token=None):
    if region not in HOSTS or endpoint not in (LOGIN, EMAIL, SMS, PROFILE, DEVICES):
        raise ValueError("不支持的账号区域或请求")
    url = SMS if endpoint == SMS else HOSTS[region][0] + endpoint
    headers = {
        "User-Agent": "a1-print-risk/0.6.0 (+https://github.com/Icather/a1-print-risk)",
        "X-BBL-Client-Name": "a1-print-risk",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        req = Request(url, headers=headers, data=json.dumps(body).encode() if body is not None else None)
        with build_opener(NoRedirect).open(req, timeout=18) as response:
            data = json.loads(response.read(2 * 1024 * 1024))
    except HTTPError as exc:
        raise ValueError(
            {
                401: "登录已失效或验证码错误，请核对账号和地区",
                403: "拓竹拒绝访问或需要额外验证，请在官方客户端核对账号。也可使用局域网。",
                429: "请求过于频繁，请稍后再试",
            }.get(exc.code, "拓竹请求未完成，请核对地区、账号和验证码")
        ) from None
    except (OSError, ValueError):
        raise ValueError("拓竹服务未返回有效响应，请检查网络和账号地区") from None
    if (
        not isinstance(data, dict)
        or data.get("success") is False
        or data.get("code") not in (None, 0, "0", 200, "200")
    ):
        raise ValueError("拓竹未接受请求，请核对账号、地区或验证码")
    return data


def validate_account(region, account):
    if region not in HOSTS:
        raise ValueError("请选择账号地区")
    if re.fullmatch(r"[^\s@]{1,100}@[^\s@]{1,120}\.[^\s@]{2,20}", account):
        return "email"
    if region == "cn" and re.fullmatch(r"(?:\+86)?1\d{10}", account):
        return "phone"
    raise ValueError("请填写邮箱，或选择中国大陆并填写 11 位手机号")


def send_code(region, account):
    field = validate_account(region, account)
    request(region, SMS if field == "phone" else EMAIL, body={field: account, "type": "codeLogin"})


def login(region, account, code):
    validate_account(region, account)
    if not re.fullmatch("[0-9]{4,8}", code):
        raise ValueError("请填写本次收到的验证码")
    result = request(region, LOGIN, body={"account": account, "code": code})
    token = result.get("accessToken")
    if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
        raise ValueError("未取得拓竹登录授权，可能需要额外验证。可改用局域网连接。")
    return devices(region, token)


def devices(region, token):
    uid = str(request(region, PROFILE, token=token).get("uid", ""))
    if not re.fullmatch(r"[0-9]{1,24}", uid):
        raise ValueError("未能核对拓竹账号身份")
    data = request(region, DEVICES, token=token)
    if not isinstance(data.get("devices"), list):
        raise ValueError("未能读取绑定设备列表")  # noqa: TRY004 - remote schema failure
    result = []
    for d in data["devices"]:
        serial = d.get("dev_id") if isinstance(d, dict) else None
        if not isinstance(serial, str) or not re.fullmatch(r"039[A-Za-z0-9]{12}", serial):
            continue
        name = str(d.get("name") or d.get("dev_name") or "A1")[:48]
        session = {"region": region, "token": token, "user": "u_" + uid, "serial": serial}
        result.append((name, d.get("online") is True, session))
    if not result:
        raise ValueError("此区域的账号中没有可用的 A1，请检查绑定情况和账号地区")
    return result


def source(serial):
    return "studio-" + hashlib.sha256(serial.encode()).hexdigest()[:12]


def attach(root, session):
    """Keep only the explicitly selected device's encrypted session, never login codes."""
    import win32crypt

    from . import desktop

    identity = source(session["serial"])
    with desktop.pairing_lock(root):
        path = next(
            (p for p in desktop.profiles(root) if desktop.state(p).get("source") == identity), None
        )
        if path is None:
            path = desktop.home(root) / "多机" / ("云端A1-" + identity[7:])
            if path.resolve() != path:
                raise ValueError("不支持链接目录")
            path.mkdir(parents=True, exist_ok=True)
        if desktop.discover(path)["running"]:
            raise ValueError("此 A1 已在记录，请先在对应窗口关闭记录再切换连接方式")
        state = desktop.state(path)
        if state.get("source", identity) != identity:
            raise ValueError("设备与已有记录不匹配")
        blob = win32crypt.CryptProtectData(json.dumps(session).encode(), "A1 Cloud", None, None, None, 1)
        pending = path / (SESSION + ".new")
        pending.write_bytes(blob)
        privacy.pause(path)
        state.update(source=identity, cloud_label="云端 A1 · " + session["serial"][-4:])
        save(path / "连续采集.json", state)
        pending.replace(path / SESSION)
        return path


def credentials(root):
    import win32crypt

    try:
        data = (root / SESSION).read_bytes()
        raw = win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]
        session = json.loads(raw)
        if session["region"] in HOSTS and re.fullmatch(r"039[A-Za-z0-9]{12}", session["serial"]):
            return session
    except Exception:  # noqa: BLE001 - never log secrets or Windows credential errors
        raise ValueError("无法读取已保存的拓竹登录，请用当前 Windows 账号重新登录") from None
    raise ValueError("无法读取已保存的拓竹登录，请用当前 Windows 账号重新登录")


def subscribe(session, events):
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="a1risk-" + os.urandom(8).hex())
    client.username_pw_set(session["user"], session["token"])
    client.tls_set_context(ssl.create_default_context())
    client.reconnect_delay_set(min_delay=10, max_delay=300)
    topic = "device/" + session["serial"] + "/report"

    def connected(c, data, flags, reason, props):
        if reason.is_failure:
            events.put({"error": "云端登录已失效或被拒绝，请重新登录"})
        else:
            c.subscribe(topic)

    def subscribed(c, data, mid, reasons, props):
        if not reasons or any(reason.is_failure for reason in reasons):
            events.put({"error": "账号无权读取此设备，请核对绑定"})
        else:
            events.put({"connected": True})

    def received(c, data, message):
        if message.topic != topic or message.retain or len(message.payload) > 1024 * 1024:
            return
        try:
            status = json.loads(message.payload)["print"]
        except (KeyError, TypeError, ValueError):
            return
        if not isinstance(status, dict):
            return
        update = {}
        machine = status.get("gcode_state")
        if isinstance(machine, str) and machine in (*ACTIVE, *TERMINAL, "IDLE"):
            update["gcode_state"] = machine
        update.update(layer_stats.fields(status))
        task = str(status.get("subtask_id", ""))
        if task.isdigit() and task != "0":
            update["task_hash"] = hashlib.sha256(task.encode()).hexdigest()[:16]
        if update:
            events.put(layer_stats.Report(update))

    client.on_connect = connected
    client.on_subscribe = subscribed
    client.on_message = received
    client.on_disconnect = lambda *_: events.put({"connected": False})
    client.on_connect_fail = lambda *_: events.put({"connected": False})
    client.connect_async(HOSTS[session["region"]][1], 8883, keepalive=60)
    client.loop_start()
    return client


def update(store, state, event):
    if privacy.paused(store.root):
        return
    if "connected" in event:
        state.pop("layer_status", None)
        state["report"] = {}
        if event["connected"]:
            state.pop("last_error", None)
            state["stage"] = "printing" if "run" in state else "ready"
        else:
            state["last_error"] = "云端连接中断，正在等待重连"
        return
    state["report"].update({k: v for k, v in event.items() if k in ("gcode_state", "mc_percent")})
    machine = state["report"].get("gcode_state")
    task = event.get("task_hash")
    if machine in ACTIVE and task and state.get("task_hash") not in (None, task) and "run" in state:
        state.update(outcome="interrupted", ended=now())
        record(store, state)
        state.pop("run")
    if machine in ACTIVE and "run" not in state:
        state.pop("outcome", None)
        state.pop("ended", None)
        state.update(stage="printing", run=time.time_ns() // 1000, started=now(), task_hash=task)
        record(store, state)
    if "run" not in state:
        return
    if task and not state.get("task_hash"):
        state["task_hash"] = task
    layer_stats.observe(store, state, event)
    if machine in TERMINAL or machine == "IDLE":
        if task and state.get("task_hash") and task != state["task_hash"]:
            return
        state.update(ended=now(), outcome=TERMINAL.get(machine, "interrupted"))
        record(store, state)
        for k in ("run", "task_hash", "outcome", "started", "ended", "layer_status"):
            state.pop(k, None)
        state["stage"] = "ready"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--data", type=Path, required=True)
    root = parser.parse_args().data.resolve()
    import msvcrt

    with (root / "设备采集.lock").open("a+b") as lock, open_store(root) as store:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        if privacy.paused(root):
            return
        path = root / "连续采集.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        session = credentials(root)
        if source(session["serial"]) != state["source"]:
            raise ValueError("登录与设备不匹配")
        state.update(stage="pairing", report={})
        state.pop("layer_status", None)
        save(path, state)
        events = queue.Queue()
        client = subscribe(session, events)
        try:
            while not privacy.paused(root):
                try:
                    event = events.get(timeout=0.7)
                except queue.Empty:
                    continue
                if privacy.paused(root):
                    break
                if event.get("error"):
                    state["last_error"] = event["error"]
                    save(path, state)
                    break
                update(store, state, event)
                save(path, state)
        finally:
            client.disconnect()
            client.loop_stop()


if __name__ == "__main__":
    main()
