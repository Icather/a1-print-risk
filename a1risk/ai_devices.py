"""Device and recorder operations for the local suite AI bridge."""

import re
import sys
import time
from copy import deepcopy

from PySide6.QtWidgets import QApplication

from . import bambu_cloud, desktop, fleet_recorders, layer_stats, privacy, recorder_recovery, studio_pairing, updates
from .bambu_ui import Account
from .idle_camera import unavailable
from .pairing_ui import edit_pairing


def _device_id(path):
    return "main" if desktop.home(path) == path else path.name


def _device_path(root, args):
    device_id = args.get("device_id")
    if device_id is None:
        return root
    for path in desktop.profiles(root):
        if _device_id(path) == device_id:
            return path
    raise ValueError("设备已变化，请重新列出本机设备。")


def _device_name(path):
    return desktop.profile_alias(path) or desktop.profile_host(path) or "主库"


def _percent(value):
    return layer_stats.fields({"mc_percent": value}).get("mc_percent")


def _stage(stage):
    return stage if stage in ("pairing", "ready", "printing", "collecting", "ambiguous") else None


def _flags(path, live):
    cloud = (path / bambu_cloud.SESSION).is_file()
    return {
        "cloud_connected": cloud,
        "stopped": fleet_recorders.stopped(path),
        "auto_retry": fleet_recorders.configured(path),
        "auto_studio_sync": not cloud and studio_pairing.enabled(path, live.get("source")),
    }


def _camera_hint(path, running, stage):
    if running and stage == "printing":
        return {"mode": "recorded_preview", "hint": "在目标设备的结果标注页看已有跟拍。"}
    if running and stage in ("collecting", "ambiguous"):
        return {"mode": "wait", "hint": "请等待归档或重新确认设备状态。"}
    return {"mode": "idle_stream", "next_tool": "camera.status",
            "arguments": {"device_id": _device_id(path)}}


def _list(window, _args):
    root = window.root
    result = desktop.discover(root, fleet=True)
    return {"devices": [{
        "device_id": _device_id(path),
        "name": _device_name(path),
        "current": path == root,
        "address_or_label": host or None,
        "running": running,
        "camera": _camera_hint(path, running, stage),
        "stage": _stage(stage),
        "progress_percent": _percent(percent),
        "progress_text": progress,
        "has_error": error,
        **_flags(path, desktop.state(path)),
    } for path, host, running, stage, percent, error, progress in result["fleet"]]}


def _get(window, args):
    path = _device_path(window.root, args)
    live = desktop.state(path)
    rec = desktop.discover(path, live=live)
    return {
        "device_id": _device_id(path),
        "name": _device_name(path),
        "current": path == window.root,
        "address_or_label": rec["host"] or None,
        "running": rec["running"],
        "recorder_version": rec["recorder_version"] or None,
        "camera": _camera_hint(path, rec["running"], rec["stage"]),
        "stage": _stage(rec["stage"]),
        "progress_percent": _percent(rec["progress"]),
        "progress_text": rec["progress_text"],
        "has_error": bool(rec["error"]),
        "stopped_reason": None if rec["running"] else recorder_recovery.stopped_reason(path, rec),
        "paired_lan": rec["paired_lan"],
        "has_trusted_ca": bool(rec["ca"]),
        "record_video": rec["video_enabled"],
        "watch_slices": rec["watch"] and not rec["cloud"],
        **_flags(path, live),
    }


def _add(window, args):
    path = desktop.new_profile(window.root, args["ipv4"])
    window.refresh()
    return {"device_id": _device_id(path), "address": desktop.profile_host(path)}


def _rename(window, args):
    path = _device_path(window.root, args)
    desktop.rename_profile(path, args["name"])
    if path == window.root:
        window.update_identity()
    viewer = window.cameras.windows.get(path)
    if viewer is not None:
        viewer.set_name()
    return {"device_id": _device_id(path), "name": _device_name(path)}


def _open(window, args):
    _available(window)
    path = _device_path(window.root, args)
    if not window.switch_printer(path):
        raise ValueError("请先完成套件当前操作。")
    window.restore()
    return {"device_id": _device_id(path), "requested": True}


def _available(window):
    if window.busy or window.exiting or QApplication.activeModalWidget() is not None:
        raise ValueError("请先完成套件当前操作。")


def _recorder_available(window, path):
    _available(window)
    if path in window.recorders.pending or path in window.recorders.editing:
        raise ValueError("设备正在启动或修改配对，请稍后重试。")


def _pairing(window, args, *, sync=False):
    path = _device_path(window.root, args)
    _recorder_available(window, path)
    rec = desktop.discover(path)
    if rec["running"]:
        raise ValueError("请先停止这台设备的本机采集。")
    if rec["cloud"] or desktop.profile_host(path).startswith("云端A1-"):
        raise ValueError("此档案使用拓竹账号接入。")
    if sync and not rec["paired_lan"]:
        raise ValueError("请先在套件确认此设备的局域网身份。")
    host = edit_pairing(window, window.recorders, path, _device_name(path), rec["host"], sync=sync)
    window.refresh()
    return {"device_id": _device_id(path), "updated": host is not None, "address": host}


def _sync(window, args):
    return _pairing(window, args, sync=True)


def _find_address(window, args):
    path = _device_path(window.root, args)
    return {"device_id": _device_id(path), "suggested_address": desktop.find_address(path)}


def _auto_sync(window, args):
    path = _device_path(window.root, args)
    enabled = args["enabled"]
    live = desktop.state(path)
    if enabled and ((path / bambu_cloud.SESSION).exists() or not live.get("host")):
        raise ValueError("只可为已配对的局域网设备开启此项。")
    studio_pairing.set_enabled(path, live.get("source"), enabled)
    window.recorders.reset(path)
    window.recorders.changed.emit()
    return {"device_id": _device_id(path), "enabled": enabled}


def _collector_status(window, args):
    path = _device_path(window.root, args)
    recorders = window.recorders
    return {
        "device_id": _device_id(path),
        "starting": path in recorders.pending,
        "editing_pairing": path in recorders.editing,
        "current_window_busy": path == window.root and window.busy,
        "last_start_error": (getattr(window, "start_error", "") or None) if path == window.root else None,
        "retry_status": recorders.status(path),
        **_flags(path, desktop.state(path)),
    }


def _start(window, args):
    from .portable import confirm

    path = _device_path(window.root, args)
    _recorder_available(window, path)
    rec = desktop.discover(path)
    if rec["running"]:
        return {"device_id": _device_id(path), "running": True, "submitted": False}
    if not rec["cloud"] and not (rec["paired_lan"] and rec["ca"]):
        raise ValueError("请先完成局域网配对并核对证书，或在套件内关联拓竹账号。")
    paused = fleet_recorders.stopped(path)
    if paused or rec["cloud"]:
        detail = ("仅订阅拓竹云端的状态，不获取切片或录像。" if rec["cloud"] else
                  "沿用此设备的切片监听和录像设置。")
        if not confirm(window, f"确认开启「{_device_name(path)}」的本机记录？{detail}"):
            return {"device_id": _device_id(path), "submitted": False, "cancelled": True}
        _recorder_available(window, path)
        current = desktop.discover(path)
        if current["running"] or paused != fleet_recorders.stopped(path) or any(
            current[field] != rec[field] for field in ("host", "cloud", "paired_lan", "ca", "video_enabled", "watch")
        ):
            raise ValueError("设备状态或配对已变化，请刷新后重试。")
    window.recorders.request(path, resume=paused)
    return {"device_id": _device_id(path), "submitted": path in window.recorders.pending}


def _stop(window, args):
    path = _device_path(window.root, args)
    _recorder_available(window, path)
    privacy.pause(path)
    viewer = window.cameras.windows.get(path)
    if viewer is not None:
        viewer.close()
    window.recorders.reset(path)
    window.recorders.changed.emit()
    window.refresh()
    return {"device_id": _device_id(path), "stop_requested": True}


def _auto_retry(window, args):
    path = _device_path(window.root, args)
    fleet_recorders.configure(path, args["enabled"])
    window.recorders.reset(path)
    window.recorders.changed.emit()
    return {"device_id": _device_id(path), "enabled": args["enabled"]}


def _recording_options(window, args):
    path = window.root
    _recorder_available(window, path)
    if not window.info:
        raise ValueError("窗口正在加载设备，请稍后重试。")
    rec = desktop.discover(path)
    displayed = window.info["recorder"]
    if any(rec[k] != displayed.get(k) for k in ("running", "host", "cloud", "paused", "paired_lan", "ca")):
        window.refresh()
        raise ValueError("设备状态已更新，请等待窗口刷新。")
    if rec["running"]:
        raise ValueError("请先停止此设备的本机采集。")
    if rec["cloud"] or desktop.profile_host(path).startswith("云端A1-"):
        raise ValueError("此设备使用拓竹账号，请打开拓竹账号窗口或沿用原设置启动采集。")
    suggested = desktop.address(args["ipv4"]) if "ipv4" in args else None
    if suggested and not rec["paired_lan"] and desktop.profile_host(path) not in ("", suggested):
        raise ValueError("所填地址与未配对的设备档案不符。")
    window.pair(suggested=suggested)
    return {"device_id": _device_id(path), "dialog_handled": True}


def _start_with_options(window, args):
    path = window.root
    _recorder_available(window, path)
    rec = desktop.discover(path)
    if rec["running"] or rec["cloud"] or not (rec["paired_lan"] and rec["ca"]):
        raise ValueError("请选用当前窗口中已配对且已停止采集的局域网设备。")

    # Same command as the interactive connection form with a preserved address
    # and the already stored credential. No access code or certificate path is accepted.
    use_studio = studio_pairing.enabled(path, desktop.state(path).get("source"))
    opts = {"host": rec["host"], "previous_host": rec["host"], "code": "",
            "certificate": rec["ca"], "watch": args["watch_slices"], "video": args["record_video"],
            "use_studio": use_studio}
    viewer = window.cameras.windows.get(path)
    if viewer is not None:
        viewer.close()
    window.start_error = ""
    window.dispatch("connect", opts, lambda _: window.refresh(), "正在核对设备身份并启动采集器…")
    return {"device_id": _device_id(path), "submitted": True}


def _versions(_window, _args):
    current = updates.version_of()
    recorder = updates.version_of(updates.recorder_executable())
    return {"interface_version": current, "next_recorder_version": recorder,
            "portable_build": bool(getattr(sys, "frozen", False))}


def _set_version(_window, args):
    if not getattr(sys, "frozen", False):
        raise ValueError("请在 Windows 便携版中设置独立采集器版本。")
    home = updates.suite_home()
    version = args["version"]
    exe = updates.resolve_version(home, version)
    updates.select(home, updates.WORKER, exe)
    return {"next_recorder_version": version}


def _camera_running(window, path):
    return path in window.recorders.pending or path in window.recorders.editing or window.busy or window.exiting


def _camera_path(root, args):
    if "queue_device_id" not in args:
        return _device_path(root, args)
    key = args["queue_device_id"]
    if "device_id" in args or not re.fullmatch(r"studio-[0-9a-f]{12}", key):
        raise ValueError("请只传一个有效的主程序设备编号或队列设备编号。")
    matches = [p for p in desktop.profiles(root) if desktop.state(p).get("source") == key]
    if len(matches) != 1:
        raise ValueError("队列设备没有唯一对应的主程序设备，请核对本机配对。")
    return matches[0]


# The camera viewer decodes JPEGs on the UI thread. Measure age from receipt on
# the network thread, so a delayed decode cannot make an old frame appear fresh.
FRAME_MAX_AGE_MS = 5000


def _preview_status(window, path):
    viewer = window.cameras.windows.get(path)
    opened = viewer is not None and not viewer.stream.done.is_set()
    live = desktop.state(path)
    rec = desktop.discover(path, live=live)
    reason = ("设备正在启动或修改配对，请稍候。" if _camera_running(window, path) else
              unavailable(path, live, rec["running"]))
    may_open = not reason
    received = getattr(viewer, "frame_received", None) if opened else None
    age = int((time.monotonic() - received) * 1000) if type(received) in (int, float) else None
    ready = not reason and age is not None and 0 <= age <= FRAME_MAX_AGE_MS
    if opened:
        state = "stopping" if reason else ("live" if ready else "connecting" if age is None else "stale")
    elif viewer is not None:
        state = "ended"
        reason = reason or viewer.stream.message
    else:
        state = "blocked" if reason else "closed"
    return {"device_id": _device_id(path), "mode": "idle_stream", "preview_open": opened,
            "may_open": may_open,
            "stream_state": state, "frame_ready": ready, "frame_age_ms": age,
            "next_tool": "camera.status" if state in ("connecting", "stale") else
                         "camera.open" if state == "closed" else None,
            "reason": reason or None}


def _camera_many(window, handler, args):
    keys = args["queue_device_ids"]
    if (set(args) != {"queue_device_ids"} or not 1 <= len(keys) <= 4
            or any(not isinstance(k, str) or not re.fullmatch(r"studio-[0-9a-f]{12}", k) for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("请只提供一到四台互不重复的队列设备。")
    # Resolve all bindings before causing any side effect, then let each stream freshly check idle.
    paths = [_camera_path(window.root, {"queue_device_id": k}) for k in keys]
    if len(set(paths)) != len(keys):
        raise ValueError("多台设备指向了同一个配对目录。")
    rows = []
    for key, path in zip(keys, paths):
        try:
            if handler is _camera_open and _camera_path(window.root, {"queue_device_id": key}) != path:
                raise ValueError("设备已变化。")
            result = handler(window, {"queue_device_id": key})
        except (ValueError, OSError, RuntimeError):
            result = {"frame_ready": False, "stream_state": "blocked",
                      "reason": "请核对配对、设备占用和当前操作。"}
        rows.append({"queue_device_id": key, **result})
    return {"items": rows}


def _camera_status(window, args):
    return _preview_status(window, _camera_path(window.root, args))


def _camera_open(window, args):
    path = _camera_path(window.root, args)
    _recorder_available(window, path)
    viewer = window.cameras.windows.get(path)
    if viewer is None or viewer.stream.done.is_set():
        rec = desktop.discover(path)
        reason = unavailable(path, desktop.state(path), rec["running"])
        if reason:
            raise ValueError(reason)
        window.cameras.toggle(window, path, rec["running"], interactive=False)
    return _preview_status(window, path)


def _camera_close(window, args):
    path = _camera_path(window.root, args)
    viewer = window.cameras.windows.get(path)
    if viewer is not None:
        viewer.close()
    return {"device_id": _device_id(path), "preview_open": False, "frame_ready": False, "stream_state": "closed"}


def _account_status(window, args):
    path = _device_path(window.root, args)
    return {"device_id": _device_id(path), "cloud_connected": (path / bambu_cloud.SESSION).is_file()}


def _account_open(window, _args):
    _available(window)
    dialog = Account(window)
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()
    return {"device_id": _device_id(window.root), "dialog_handled": True}


def _account_remove(window, _args):
    path = window.root
    _recorder_available(window, path)
    session = path / bambu_cloud.SESSION
    if not session.is_file():
        return {"device_id": _device_id(path), "removed": False}
    if desktop.discover(path)["running"]:
        raise ValueError("请先停止本机记录并等待采集进程退出。")
    dialog = Account(window)
    try:
        dialog.remove()
    finally:
        dialog.deleteLater()
    return {"device_id": _device_id(path), "removed": not session.is_file()}


def _tool(handler, description, mode="read", *, device=False, properties=None, required=(), worker=False):
    inputs = dict(properties or {})
    if device:
        inputs["device_id"] = {"type": "string", "maxLength": 40,
                               "description": "devices.list 返回的设备标识，省略时使用当前窗口的设备。"}
    if handler in (_camera_status, _camera_open, _camera_close):
        inputs["device_id"]["description"] = "宿主 devices.list 的标识。与 queue_device_id 二选一，均省略指当前设备。"
        inputs["queue_device_id"] = {"type": "string", "minLength": 19, "maxLength": 19,
                                     "description": "主程序已配对的 queue.devices 设备 id。不可同时传 device_id。"}
        inputs["queue_device_ids"] = {"type": "array", "minItems": 1, "maxItems": 4, "uniqueItems": True,
                                      "items": {"type": "string", "pattern": "^studio-[0-9a-f]{12}$"},
                                      "description": "同时核对最多四台空闲设备，只传此列表，不与单机编号混用。"}
    spec = {
        "description": description,
        "mode": mode,
        "inputSchema": {"type": "object", "properties": inputs, "required": list(required),
                        "additionalProperties": False},
    }
    if worker:
        spec["worker"] = True
    return spec, handler


_ENABLED = {"enabled": {"type": "boolean"}}
_IPV4 = {"ipv4": {"type": "string", "minLength": 7, "maxLength": 15, "description": "打印机局域网 IPv4 地址。"}}
_TOOLS = {
    "devices.list": _tool(_list, "列出设备及相机入口。空闲或待取件看盘用 camera.status → camera.open 串流，打印中看已有跟拍。", worker=True),
    "devices.get": _tool(_get, "查看设备的配对、打印进度、记录设置和相机入口。", device=True, worker=True),
    "devices.add": _tool(_add, "按局域网 IPv4 为另一台 A1 创建本机档案。", "write",
                         properties=_IPV4, required=("ipv4",)),
    "devices.rename": _tool(_rename, "更改本机设备显示名称，空字符串恢复默认名称。", "write", device=True,
                            properties={"name": {"type": "string", "maxLength": 24}}, required=("name",)),
    "devices.open": _tool(_open, "在现有结果标注页切换打印机。用 devices.list 的 current 核实切换结果。", "write", device=True),
    "devices.edit_pairing": _tool(_pairing, "打开所选设备的 IP 和配对设置。访问码由用户在本机窗口填写。",
                                  "confirm", device=True),
    "devices.sync_studio_pairing": _tool(_sync, "从本机 Studio 同步所选 A1 的配对。完成身份及状态核对后保存。",
                                         "confirm", device=True),
    "devices.find_address": _tool(_find_address, "监听已配对 A1 的局域网广播，返回候选新地址。",
                                  device=True, worker=True),
    "devices.set_auto_studio_sync": _tool(_auto_sync, "设置所选设备下次启动采集前是否自动同步本机 Studio 配对。",
                                           "confirm", device=True, properties=_ENABLED, required=("enabled",)),
    "collector.status": _tool(_collector_status, "查看当前窗口调度器的启动、配对编辑、停止与重试状态。",
                               device=True),
    "collector.start": _tool(_start, "用所选设备保存的配对和记录设置启动采集。拓竹模式将订阅拓竹云端状态。",
                              "confirm", device=True),
    "collector.stop": _tool(_stop, "停止所选设备的本机采集，保留历史，打印机会继续打印。归档可能中断。",
                             "confirm", device=True),
    "collector.set_auto_retry": _tool(_auto_retry, "设置套件运行时是否自动重试启动所选设备的本机采集。",
                                       "confirm", device=True, properties=_ENABLED, required=("enabled",)),
    "collector.open_options": _tool(_recording_options, "为当前窗口的局域网设备打开原生初配和采集设置。"
                                                        "可选择可信证书、监听切片和录像，并确认启动采集。",
                                     "confirm", properties=_IPV4),
    "collector.start_with_options": _tool(_start_with_options, "用指定的切片监听与录像选项启动当前窗口已配对的"
                                                               "局域网设备。使用本机保存的凭据。",
                                           "confirm", properties={
                                               "watch_slices": {"type": "boolean"},
                                               "record_video": {"type": "boolean"},
                                           }, required=("watch_slices", "record_video")),
    "collector.versions": _tool(_versions, "查看桌面界面和下次启动采集器的版本。", worker=True),
    "collector.set_next_version": _tool(_set_version, "指定此 Windows 便携套件下次启动采集器时使用的已安装版本。",
                                        "confirm", properties={"version": {"type": "string", "maxLength": 17}},
                                        required=("version",), worker=True),
    "camera.status": _tool(_camera_status, "空闲或待取件看盘先查此项，允许时用 camera.open。preview_open 只表示串流窗口已开，frame_ready 表示本机有新帧，清盘须另行核实。", device=True),
    "camera.open": _tool(_camera_open, "空闲或待取件看盘用本机实时串流。调用后查 camera.status，frame_ready 时查看本机窗口，用完 camera.close。打印中只看已有跟拍。", "write", device=True),
    "camera.close": _tool(_camera_close, "查看完热床后关闭指定设备的空闲相机串流。", "write", device=True),
    "bambu.account_status": _tool(_account_status, "查看所选设备是否已保存拓竹登录。", device=True, worker=True),
    "bambu.open_account": _tool(_account_open, "打开拓竹账号窗口，由用户填写账号和验证码并选择 A1。",
                                "confirm"),
    "bambu.remove_local_session": _tool(_account_remove, "移除当前设备套件内的加密拓竹登录，保留历史和账号绑定。",
                                        "confirm"),
}


def ai_tools():
    return [dict(name=name, **deepcopy(spec)) for name, (spec, _) in _TOOLS.items()]


def ai_call(window, name, args):
    entry = _TOOLS.get(name)
    if entry is None:
        raise ValueError("未知的设备接口。")
    spec, handler = entry
    schema = spec["inputSchema"]
    properties = schema["properties"]
    if not isinstance(args, dict) or args.keys() - properties.keys() or set(schema["required"]) - args.keys():
        raise ValueError("设备接口参数无效。")
    types = {"string": str, "boolean": bool, "array": list}
    if any(type(value) is not types[properties[key]["type"]] for key, value in args.items()):
        raise ValueError("设备接口参数无效。")
    if "queue_device_ids" in args:
        return _camera_many(window, handler, args)
    return handler(window, args)
