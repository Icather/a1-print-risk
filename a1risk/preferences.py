"""Interface preferences shared by this Windows user's desktop windows."""

from dataclasses import dataclass
import json
from pathlib import Path

from . import plugins


@dataclass(frozen=True)
class Preferences:
    mode: str = "system"
    cap: int = 0
    smooth: bool = True
    meter: bool = False
    rail: str = "auto"


_ALLOWED = {
    "mode": ("system", "full", "off"),
    "cap": (0, 60, 90, 120, 144, 165, 240),
    "smooth": (False, True),
    "meter": (False, True),
    "rail": ("auto", "wide", "compact"),
}


def path() -> Path:
    return plugins.user_plugins().parent / "界面偏好.json"


def _valid(name, value):
    choices = _ALLOWED[name]
    return type(value) is type(choices[0]) and value in choices


def load() -> Preferences:
    try:
        data = json.loads(path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return Preferences()
    if not isinstance(data, dict):
        return Preferences()
    return Preferences(**{
        name: value for name, value in data.items() if name in _ALLOWED and _valid(name, value)
    })


def save(value: Preferences) -> None:
    if type(value) is not Preferences:
        raise ValueError("界面偏好类型无效")

    data = {}
    for name in _ALLOWED:
        setting = getattr(value, name)
        if not _valid(name, setting):
            raise ValueError(f"界面偏好字段无效：{name}")
        data[name] = setting

    contents = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    plugins._atomic(path(), contents.encode("utf-8"))
