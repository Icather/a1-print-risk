"""Sync one verified LAN device from the current user's installed Bambu Studio."""

import json
import os
import re
from pathlib import Path

from . import recorder_recovery

AUTO = "启动前同步Studio配对"


def enabled(root, source):
    if not source:
        return False
    try:
        return (root / AUTO).read_text("ascii") == source
    except (OSError, UnicodeError):
        return False


def set_enabled(root, source, checked):
    if checked:
        if not re.fullmatch(r"studio-[a-f0-9]{12}", source or ""):
            raise ValueError("请先为这台设备完成一次手动配对。")
        (root / AUTO).write_text(source, encoding="ascii")
    else:
        (root / AUTO).unlink(missing_ok=True)


def paired_setting(serial, source):
    """Only called after TLS verification and comparison with the selected local profile."""
    if not re.fullmatch(r"039[A-Za-z0-9]{12}", serial) or recorder_recovery.source_id(serial) != source:
        raise ValueError("设备身份与所选档案不符，未同步。")
    folder = os.getenv("APPDATA")
    if not folder:
        raise ValueError("当前 Windows 用户未找到 Bambu Studio 配置。")
    config = Path(folder) / "BambuStudio" / "BambuStudio.conf"
    try:
        # Studio may append its own footer to the top-level JSON object.
        settings, _ = json.JSONDecoder().raw_decode(config.read_text("utf-8-sig").lstrip())
        value = (settings.get("user_access_code", {}).get(serial)
                 or settings.get("access_code", {}).get(serial))
    except (OSError, ValueError, AttributeError, TypeError):
        raise ValueError("无法读取当前用户的 Studio 配对设置，请在 Studio 完成配对并保存后再试。") from None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Za-z]{8}", value):
        raise ValueError("Studio 没有保存这台设备可用的配对码，请在 Studio 重新配对，或手动填写 8 位配对码。")
    return value


def address_hint(root, info, source):
    """Use only Studio's connected peers or a matching broadcast as address hints."""
    from . import desktop

    if not info.get("paired_lan") or not source:
        raise ValueError("请先打开所选设备完成局域网配对。")
    old = info["host"]
    peers = set(info.get("choices", ()))
    if old in peers:
        return old
    # Skip addresses already assigned to other profiles. Never submit credentials here.
    occupied = {desktop.state(p).get("host") or desktop.profile_host(p)
                for p in desktop.profiles(root) if p != root}
    for candidate in sorted(peers - occupied):
        try:
            address = desktop.address(candidate)
            serial, _ = desktop.identity(address, info["ca"])
            if recorder_recovery.source_id(serial) == source:
                return address
        except (OSError, ValueError, StopIteration):
            continue
    try:
        return desktop.address(recorder_recovery.listen(source, timeout=8))
    except ValueError:
        # The saved address is only a hint. It must pass the same TLS and live status checks.
        return old
