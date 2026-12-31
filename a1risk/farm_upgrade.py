"""Apply verified local farm updates or retire the replaced pages before creating the UI."""
from __future__ import annotations

import json
from pathlib import Path

from . import plugins

PAIR = ("a1_print_queue", "a1_print_orders")


def _pending(registry):
    # Keep staging outside both the live plugin watcher and imported data libraries.
    return registry.root.parent / "farm-update.pending.json"


def _pair(folder, approved):
    if set(approved) != set(PAIR):
        raise ValueError("需要完整的队列和下单插件")
    result = {}
    for key in PAIR:
        package = plugins.inspect_package(Path(folder) / (key + ".a1plugin"))
        if (package.key != key or package.digest != approved[key]
                or package.manifest["api"] != 2 or package.manifest["version"] != "2.6.1"):
            raise ValueError("随包插件与指定版本或校验值不符")
        result[key] = package
    return result


def stage(home, data_home, bundled, approved, *, registry=None):
    """Stage metadata only. Never change a live registry or request a restart."""
    reg = registry or plugins.Registry()
    _pair(bundled, approved)
    previous = {}
    for key in PAIR:
        pkg, enabled = reg.read(key)
        if not enabled or pkg.manifest["version"] != "2.6.0":
            raise ValueError("仅适用于两款已启用的 2.6.0 农场插件")
        previous[key] = pkg.digest
    plan = dict(home=str(Path(home).resolve()), data_home=str(Path(data_home).resolve()),
                previous=previous, approved=approved)
    path = _pending(reg)
    if path.exists() and json.loads(path.read_bytes()) != plan:
        raise ValueError("已有不同的插件升级待处理")
    plugins._atomic(path, json.dumps(plan).encode())
    return plan


def _apply_pair(reg, plan, folder):
    target = _pair(folder, plan["approved"])
    if not set(PAIR).issubset(reg.keys()):
        return "changed"
    prior = {}
    for key in PAIR:
        current, enabled = reg.read(key)
        if not enabled:
            return "disabled"
        if current.digest == target[key].digest:
            continue  # Resume if the desktop exited between the two installations.
        if current.digest != plan["previous"][key] or current.manifest["version"] != "2.6.0":
            return "changed"
        prior[key] = current

    changed = []
    try:
        for key in prior:
            changed.append(key)
            reg.install(target[key], target[key].digest)
        for key in PAIR:
            actual, enabled = reg.read(key)
            if not enabled or actual.digest != target[key].digest:
                raise ValueError("安装后复核未通过")
    except Exception:
        for key in reversed(changed):
            reg.install(prior[key], prior[key].digest)
        raise
    return "installed"


def apply_pending(home, data_home, *, registry=None, bundled=None):
    """Only called under the desktop instance lock, before loading the farm."""
    reg = registry or plugins.Registry()
    path = _pending(reg)
    if not path.is_file():
        return "none"
    try:
        plan = json.loads(path.read_bytes())
        if Path(plan["home"]) != Path(home).resolve():
            return "other_home"
        data_home = Path(data_home).resolve()
        if Path(plan["data_home"]) != data_home:
            return "other_library"
        folder = bundled if bundled is not None else Path(__file__).parent / "bundled"
        # Other device windows can use the same library and the same plugin directory.
        from PySide6.QtCore import QLockFile
        farm = data_home / "插件数据" / "a1_local_farm"
        if farm.resolve() != farm:
            return "invalid_farm"
        farm.mkdir(parents=True, exist_ok=True)
        lock_path = farm / "管理会话.lock"
        if lock_path.exists():
            return "busy"
        lock = QLockFile(str(lock_path))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return "busy"
        try:
            status = _apply_pair(reg, plan, folder)
        finally:
            lock.unlock()
    except Exception:
        status = "failed"
    try:
        receipt = path.with_name("farm-update.result.json")
        plugins._atomic(receipt, json.dumps(dict(status=status, version="2.6.1")).encode())
        # Keep an interrupted install retryable. A changed or disabled pair cancels it.
        if status != "failed":
            path.unlink(missing_ok=True)
    except OSError:
        pass  # Receipt problems must never prevent desktop startup.
    return status


BOARD = "a1_print_board"


def _board_ticket(reg):
    return reg.root.parent / "board-transition.pending.json"


def _known_legacy(key, package):
    version = package.manifest["version"]
    return version in ("2.6.0", "2.6.1") or (key == "a1_print_queue" and version == "2.6.2")


def stage_board(home, data_home, board_digest, *, registry=None):
    """Stage retirement of exactly the old farm pages replaced by a verified live board."""
    reg = registry or plugins.Registry()
    board, enabled = reg.read(BOARD)
    if not enabled or board.digest != board_digest or board.manifest["version"] != "3.0.0":
        raise ValueError("请先核对已经启用的打印看板")
    previous = {}
    for key in PAIR:
        if key not in reg.keys():
            continue
        pkg, enabled = reg.read(key)
        if enabled:
            if not _known_legacy(key, pkg):
                raise ValueError("检测到不同版本的旧农场，请先核对")
            previous[key] = pkg.digest
    if _pending(reg).exists():
        raise ValueError("另有旧插件更新待办，请先核对")
    plan = dict(home=str(Path(home).resolve()), data_home=str(Path(data_home).resolve()),
                previous=previous, approved=board_digest)
    path = _board_ticket(reg)
    if path.exists() and json.loads(path.read_bytes()) != plan:
        raise ValueError("已有不同的看板过渡计划")
    plugins._atomic(path, json.dumps(plan).encode())
    return plan


def _retire(reg, plan):
    board, enabled = reg.read(BOARD)
    if (not enabled or board.digest != plan["approved"] or board.manifest["version"] != "3.0.0"
            or not set(plan["previous"]).issubset(PAIR)):
        return "changed"
    todo = []
    for key, digest in plan["previous"].items():
        if key not in reg.keys():
            return "changed"
        pkg, on = reg.read(key)
        if pkg.digest != digest or not _known_legacy(key, pkg):
            return "changed"
        if on:
            todo.append(key)
    touched = []
    try:
        for key in todo:
            reg.enable(key, False)
            touched.append(key)
        for key in plan["previous"]:
            if reg.read(key)[1]:
                raise ValueError("旧农场入口仍启用")
    except Exception:
        for key in reversed(touched):
            reg.enable(key, True)
        raise
    return "installed"


def apply_board(home, data_home, *, registry=None):
    """At cold start only. Never touch printers, active workspaces or legacy queue rows."""
    reg = registry or plugins.Registry()
    path = _board_ticket(reg)
    if not path.is_file():
        return "none"
    try:
        from PySide6.QtCore import QLockFile
        plan = json.loads(path.read_bytes())
        if Path(plan["home"]) != Path(home).resolve() or Path(plan["data_home"]) != Path(data_home).resolve():
            return "other_library"
        if _pending(reg).exists():
            return "other_plan"
        farm = Path(data_home).resolve() / "插件数据" / "a1_local_farm"
        if farm.resolve() != farm:
            return "invalid_farm"
        farm.mkdir(parents=True, exist_ok=True)
        owner = farm / "管理会话.lock"
        if owner.exists():
            return "busy"
        lock = QLockFile(str(owner))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return "busy"
        try:
            status = _retire(reg, plan)
        finally:
            lock.unlock()
    except Exception:
        status = "failed"
    try:
        plugins._atomic(path.with_name("board-transition.result.json"),
                        json.dumps({"status": status, "version":"3.0.0"}).encode())
        if status in ("installed","changed"):
            path.unlink(missing_ok=True)
    except OSError:
        pass
    return status
