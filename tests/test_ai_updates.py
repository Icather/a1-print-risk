"""Offline tests for the portable desktop's background update contract."""
import importlib.util
import json
import os
import sys
import time
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
from PySide6.QtWidgets import QApplication, QWidget

from a1risk import ai_updates, portable, privacy, updates
from a1risk.ai_host import Host

LEGACY = "0.12.1"
CURRENT = "0.12.2"
NEW = "0.12.3"
LIBRARY = Path("_internal") / "library.bin"


def build(folder, version):
    (folder / LIBRARY.parent).mkdir(parents=True)
    executable = folder / updates.EXE
    executable.write_bytes(f"test executable {version}".encode())
    (folder / LIBRARY).write_bytes(b"test library")
    (folder / updates.MANIFEST).write_text(
        json.dumps(updates.manifest(folder, version)), encoding="utf8"
    )
    return executable


class DesktopFixture(QWidget):
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.busy = self.exiting = False
        self._background_update = None
        self.extensions = SimpleNamespace(
            entries={}, active="", opened={}, containers={}, _changing=False, _closing=False, manager=None
        )
        self.recorders = SimpleNamespace(pending=set(), editing=set())
        self.cameras = SimpleNamespace(windows={})
        self.predict_tab = SimpleNamespace(isChecked=lambda: False)
        self.restore = Mock(side_effect=AssertionError("unexpected foreground activation"))
        self.upgrade_dialog = Mock(side_effect=AssertionError("unexpected upgrade dialog"))
        self.ai = Host(self)
        self.close_for_upgrade = Mock(side_effect=self.finish_handoff)

    def finish_handoff(self, ready):
        self.exiting = ready
        self.ai.stop()


class BackgroundUpdates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.base / "portable"
        self.legacy = build(self.home, LEGACY)
        self.current = build(self.home / updates.VERSIONS / CURRENT, CURRENT)
        self.target = self.home / updates.VERSIONS / NEW / updates.EXE
        self.root = self.home / "运行数据"
        self.root.mkdir()
        updates.select(self.home, updates.UI, self.current)
        updates.select(self.home, updates.WORKER, self.legacy)

        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.enterContext(patch.object(sys, "executable", str(self.current)))
        self.child = SimpleNamespace(pid=43210, poll=Mock(return_value=None))
        self.start_interface = self.enterContext(
            patch.object(updates, "start_interface", return_value=self.child)
        )
        self.window = self.new_window()

    def new_window(self):
        window = DesktopFixture(self.root)
        self.addCleanup(self.close_window, window)
        self.assertTrue(window.ai.server.isListening())
        return window

    def close_window(self, window):
        QThreadPool.globalInstance().waitForDone()
        window.ai.stop()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def package(self, *, corrupt_manifest=False):
        name = f"{updates.APP}_便携版_v{NEW}"
        source = self.base / name
        build(source, NEW)
        if corrupt_manifest:
            (source / LIBRARY).write_bytes(b"tampered library")
        archive = self.base / "安装包.zip"
        with zipfile.ZipFile(archive, "w") as out:
            for path in source.rglob("*"):
                if path.is_file():
                    out.write(path, path.relative_to(source.parent))
        return archive

    def dispatch(self, name, window=None, **arguments):
        host = (window or self.window).ai
        return host.dispatch({"name": name, "arguments": arguments})

    def request(self, name, **arguments):
        result = self.dispatch(name, **arguments)
        self.assertEqual(result.get("status"), "running", result)
        self.assertEqual(result.get("phase"), "verifying", result)
        self.assertEqual(result.get("name"), name, result)
        self.assertRegex(result.get("request_id", ""), r"^[0-9a-f]{32}$")
        return result["request_id"]

    def status(self, request_id, *, window=None):
        return self.dispatch("app.request_status", window=window, request_id=request_id)

    def wait_for(self, read, predicate):
        deadline = time.monotonic() + 5
        while True:
            self.app.processEvents()
            result = read()
            if predicate(result):
                return result
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for background update state: {result!r}")
            time.sleep(0.005)

    def finish(self, request_id):
        return self.wait_for(
            lambda: self.status(request_id),
            lambda row: row.get("status") in ("completed", "failed"),
        )

    def assert_no_manual_ui(self, *, visible=False):
        self.assertIsNone(QApplication.activeModalWidget())
        self.assertIsNone(self.window.ai.dialog)
        self.assertEqual(self.window.isVisible(), visible)
        self.window.restore.assert_not_called()
        self.window.upgrade_dialog.assert_not_called()
        self.assertFalse((self.root / "显示贡献中心").exists())

    def farm_session(self):
        row = dict(id="task1", job="plate", marker="A1-01", state="printing", heating=0,
                   sent=125, seen=130, ended=None)
        store = SimpleNamespace(active=Mock(return_value={"a": row}), manual=Mock(return_value=set()))
        farm = SimpleNamespace(store=store, authorized={"a", "b"}, release={"b": object()}, progress={})
        page = SimpleNamespace(can_close=Mock(return_value=True))
        ext = self.window.extensions
        ext.opened["a1_print_queue"] = page
        ext.containers["a1_print_queue"] = object()
        ext.services = {ai_updates.FARM_SERVICE: SimpleNamespace(exclusive=False,
                        pages=ext.opened, farm=farm)}
        return farm, row

    def test_path_only_upgrade_reattaches_confirmed_job_without_ui(self):
        farm, row = self.farm_session()
        archive = self.package()
        archive.with_suffix(".zip.sha256").write_text(updates.digest(archive), encoding="utf8")
        before = dict(row)
        key = self.request("app.upgrade", path=str(archive))
        self.wait_for(lambda: self.status(key), lambda r: r.get("phase") == "handoff")
        self.start_interface.assert_called_once_with(self.target, self.root, os.getpid())
        state = ai_updates.resume_state(self.root, os.getpid(), self.target)
        self.assertEqual(state["layout"]["opened"], ["a1_print_queue"])
        self.assertEqual(state["layout"]["closed_controls"], 2)
        self.assertNotIn("task1", json.dumps(state))
        (self.home / f".界面就绪-{self.child.pid}").write_text("ready", encoding="ascii")
        self.wait_for(lambda: self.window.exiting, bool)
        self.window.close_for_upgrade.assert_called_once_with(True)
        self.assertGreaterEqual(farm.store.active.call_count, 3)
        self.assertEqual(row, before)
        self.assertEqual(farm.authorized, {"a", "b"})  # the updater never issues device commands
        self.assertEqual(updates.selected(self.home, updates.WORKER), self.legacy)
        ai_updates.finish_resume(self.root, state, True)
        result = ai_updates.last(self.root, key)["result"]
        self.assertEqual((result["version"], result["status"], result["closed_controls"]), (NEW, "active", 2))
        self.assert_no_manual_ui()

    def test_confirmed_jobs_do_not_weaken_plugin_or_downgrade_guards(self):
        farm, row = self.farm_session()
        for state in ("printing", "paused", "finished", "failed"):
            row.update(state=state, ended=155 if state in ("finished", "failed") else None)
            with self.subTest(state=state):
                self.assertFalse(ai_updates.busy_reason(self.window, desktop_restart=True))
                self.assertEqual(ai_updates.farm_change_block(self.window.extensions, "a1_print_queue"),
                                 "farm_device_session_active")
                self.assertEqual(self.dispatch("app.switch_version", version=LEGACY),
                                 {"error": "farm_device_session_active"})
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_inflight_unknown_or_heating_never_restarts(self):
        farm, row = self.farm_session()
        for change in ({"state": "uploading"}, {"state": "accepted"}, {"state": "unknown"},
                       {"state": "preparing"}, {"state": "unexpected"}, {"state": "finished"},
                       {"state": "failed"}, {"seen": None}, {"marker": ""}, {"sent": None},
                       {"heating": 1}):
            with self.subTest(change=change), patch.dict(row, change):
                response = self.dispatch("app.upgrade", path="never-read.zip")
                self.assertEqual(response["error"], "farm_heating_active" if "heating" in change
                                 else "farm_unconfirmed_run")
        farm.store.manual.return_value = {"a"}
        self.assertEqual(self.dispatch("app.restart"), {"error": "farm_heating_active"})
        farm.store.manual.return_value = set()
        farm.progress["a"] = (10, 20)
        self.assertEqual(self.dispatch("app.restart"), {"error": "farm_transfer_in_progress"})
        farm.progress.clear()
        farm.store.active.side_effect = OSError("unavailable")
        self.assertEqual(self.dispatch("app.restart"), {"error": "farm_state_unavailable"})
        self.assertIsNone(self.window._background_update)
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_farm_activity_rechecked_before_closing_current_window(self):
        farm, row = self.farm_session()
        build(self.target.parent, NEW)
        key = self.request("app.switch_version", version=NEW)
        self.wait_for(lambda: self.status(key), lambda r: r.get("phase") == "handoff")
        row["state"] = "unknown"
        (self.home / f".界面就绪-{self.child.pid}").write_text("ready", encoding="ascii")
        self.assertEqual(self.finish(key)["result"], {"error": "farm_unconfirmed_run"})
        self.assertFalse(self.window.exiting)
        self.assertEqual(updates.selected(self.home, updates.UI), self.current)
        self.assertEqual(farm.authorized, {"a", "b"})
        self.assert_no_manual_ui()

    def test_conflicting_sidecars_rejected_without_dialog(self):
        archive = self.package()
        archive.with_suffix(".sha256").write_text(updates.digest(archive), encoding="utf8")
        archive.with_suffix(".zip.sha256").write_text("0" * 64, encoding="utf8")
        self.assert_verification_failed(self.request("app.upgrade", path=str(archive)))

    def test_minimized_window_stays_minimized_after_background_restart(self):
        w = self.window
        ai_updates.restore(w, {"layout": {"visible": True, "minimized": True}})
        self.app.processEvents()
        self.assertTrue(w.isMinimized())
        self.assertTrue(ai_updates.layout(w)["minimized"])
        self.assertTrue(self.dispatch("app.status")["minimized"])
        self.assertEqual(w.windowOpacity(), 1)
        self.assert_no_manual_ui(visible=True)
        if ai_updates._native_windows():
            from ctypes import windll, wintypes
            self.assertTrue(windll.user32.IsIconic(wintypes.HWND(int(w.winId()))))

    def test_tray_handoff_does_not_show_even_a_minimized_window(self):
        w = self.window
        ai_updates.restore(w, {"layout": {"visible": False, "minimized": True}})
        self.assertFalse(w.isVisible())
        self.assertFalse(self.dispatch("app.status")["visible"])
        self.assert_no_manual_ui()

    def test_handoff_keeps_printer_without_following_unregistered_paths(self):
        root = self.root
        printer = root / "多机" / "A1-192.168.4.12"
        printer.mkdir(parents=True)
        index = printer / "index.sqlite3"
        index.touch()
        w = self.window
        w.app_root, w.root = root, printer
        state = {"layout": ai_updates.layout(w)}
        self.assertEqual(state["layout"]["review_printer"], printer.name)
        self.assertEqual(ai_updates.review_profile(root, state), printer)
        self.assertEqual(ai_updates.review_profile(root, None), root)
        for key in ("../", str(printer), "A1-192.168.4.99", 7):
            self.assertEqual(ai_updates.review_profile(root, {"layout": {"review_printer": key}}), root)
        index.unlink()
        self.assertEqual(ai_updates.review_profile(root, state), root)
        self.assertFalse(index.exists())

    def test_upgrade_is_discoverable_in_ai_panel_and_schema(self):
        from a1risk.ai_host import Inspector

        inspector = Inspector(self.window.ai)
        self.addCleanup(inspector.deleteLater)
        inspector.reload()
        for term in ("后台升级", "app.upgrade"):
            inspector.search.setText(term)
            self.assertEqual(inspector.filtered[0].spec["name"], "app.upgrade")
            self.assertEqual(inspector.listing.currentRow(), 0)
        self.assertIn('"path": "D:/发布/套件便携版.zip"', inspector.detail.toPlainText())
        self.assertIn("app.request_status", inspector.detail.toPlainText())
        public = self.window.ai.bindings()["app.upgrade"].public()
        self.assertEqual(public["inputSchema"]["required"], ["path"])
        self.assertIn("完整路径", public["inputSchema"]["properties"]["path"]["description"])
        self.assert_no_manual_ui()

    def test_path_only_input_errors_are_actionable_and_do_not_leak_paths(self):
        archive = self.package()
        for path, hint in ((archive, "sha256"), (archive.with_name("not there.zip"), "绝对路径")):
            key = self.request("app.upgrade", path=str(path))
            error = self.finish(key)["result"]
            self.assertEqual(error["error"], "verification_failed")
            self.assertIn(hint, error["message"])
            self.assertNotIn(str(archive.parent), error["message"])
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_rejects_archive_that_does_not_match_explicit_digest(self):
        archive = self.package()
        expected = updates.digest(archive)
        with archive.open("ab") as out:
            out.write(b"extra data after the ZIP")
        key = self.request("app.upgrade", path=str(archive), sha256=expected)
        self.assert_verification_failed(key)

    def test_rejects_changed_library_even_with_matching_archive_digest(self):
        archive = self.package(corrupt_manifest=True)
        key = self.request("app.upgrade", path=str(archive), sha256=updates.digest(archive))
        self.assert_verification_failed(key)

    def assert_verification_failed(self, key):
        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"]["error"], "verification_failed")
        self.assertFalse(self.target.exists())
        self.assertEqual(updates.selected(self.home, updates.UI), self.current)
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_uses_sidecar_and_installs_without_replacing_the_current_files(self):
        archive = self.package()
        archive.with_suffix(".sha256").write_text(
            f"{updates.digest(archive).upper()}  {archive.name}\n", encoding="utf-8-sig"
        )
        old_executable = self.current.read_bytes()
        key = self.request("app.upgrade", path=str(archive), when="next_launch")
        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(
            receipt["result"], {"version": NEW, "previous": CURRENT, "status": "next_launch"}
        )
        self.assertEqual(updates.check_folder(self.target.parent, full=True), NEW)
        self.assertEqual(self.current.read_bytes(), old_executable)
        status = ai_updates.inventory(self.root)
        self.assertEqual(status["current"], CURRENT)
        self.assertEqual(status["next_launch"], NEW)
        self.assertEqual(status["next_recorder"], LEGACY)
        self.assertEqual(
            status["installed"],
            [
                {"version": NEW, "background": True},
                {"version": CURRENT, "background": True},
                {"version": LEGACY, "background": False},
            ],
        )
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_rejects_mismatched_sidecar_without_explicit_digest(self):
        archive = self.package()
        archive.with_suffix(".sha256").write_text(f"{'0' * 64}  {archive.name}\n", encoding="utf8")
        key = self.request("app.upgrade", path=str(archive))
        self.assert_verification_failed(key)

    def test_legacy_switch_requires_next_launch_and_base_launcher_uses_it(self):
        version = "0.12.0"
        legacy = build(self.home / updates.VERSIONS / version, version)
        key = self.request("app.switch_version", version=version)
        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(
            receipt["result"], {"error": "use_next_launch_for_legacy", "version": version}
        )
        self.assertEqual(updates.selected(self.home, updates.UI), self.current)
        self.start_interface.assert_not_called()

        key = self.request("app.switch_version", version=version, when="next_launch")
        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["result"]["status"], "next_launch")
        self.assertEqual(updates.selected(self.home, updates.UI), legacy)
        self.assertEqual(updates.version_of(), CURRENT)
        self.assertFalse(self.window.exiting)
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

        with (
            patch.object(sys, "executable", str(self.legacy)),
            patch.object(sys, "argv", [str(self.legacy), "--data", str(self.root)]),
            patch.object(portable, "QApplication", side_effect=AssertionError("unexpected GUI startup")),
        ):
            portable.main()
        self.start_interface.assert_called_once_with(legacy, self.root)

    def test_selecting_current_version_twice_is_idempotent(self):
        keys = set()
        for _ in range(2):
            key = self.request("app.switch_version", version=CURRENT)
            keys.add(key)
            receipt = self.finish(key)
            self.assertEqual(receipt["status"], "completed")
            self.assertEqual(
                receipt["result"], {"version": CURRENT, "previous": CURRENT, "status": "active"}
            )
            self.assertEqual(updates.selected(self.home, updates.UI), self.current)
        self.assertEqual(len(keys), 2)
        self.start_interface.assert_not_called()
        self.window.close_for_upgrade.assert_not_called()
        self.assert_no_manual_ui()

    def test_restart_has_no_arguments_and_respects_busy_state(self):
        self.assertEqual(self.dispatch("app.restart", when="next_launch")["error"], "invalid_arguments")
        self.assertEqual(self.dispatch("app.restart", command="test")["error"], "invalid_arguments")
        self.window.recorders.pending.add("device")
        self.assertEqual(self.dispatch("app.restart"), {"error": "device_busy"})
        self.assertEqual(ai_updates.last(self.root), {})
        self.start_interface.assert_not_called()
        self.window.close_for_upgrade.assert_not_called()

    def test_failed_restart_leaves_old_host_running(self):
        self.child.poll.return_value = 1
        key = self.request("app.restart")
        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"], {"error": "new_desktop_not_ready"})
        self.start_interface.assert_called_once_with(self.current, self.root, os.getpid())
        self.window.close_for_upgrade.assert_not_called()
        self.assertTrue(self.window.ai.server.isListening())
        self.assertIsNone(ai_updates.resume_state(self.root, os.getpid(), self.current))
        self.assert_no_manual_ui()

    def test_restart_restores_workspaces_and_preserves_next_launch_selection(self):
        build(self.target.parent, NEW)
        switch = self.request("app.switch_version", version=NEW, when="next_launch")
        self.assertEqual(self.finish(switch)["result"]["status"], "next_launch")
        ui_pointer = self.home / (updates.UI + ".txt")
        worker_pointer = self.home / (updates.WORKER + ".txt")
        before = (ui_pointer.read_bytes(), worker_pointer.read_bytes())
        self.window.extensions.containers = {key: object() for key in ("queue", "orders", "disabled", "legacy")}
        self.window.extensions.active = "orders"

        key = self.request("app.restart")
        self.wait_for(lambda: self.status(key), lambda row: row.get("phase") == "handoff")
        self.start_interface.assert_called_once_with(self.current, self.root, os.getpid())
        (self.home / f".界面就绪-{self.child.pid}").write_text("ready", encoding="ascii")
        self.wait_for(lambda: self.window.exiting, bool)
        self.window.close_for_upgrade.assert_called_once_with(True)
        self.assertFalse(self.window.ai.server.isListening())

        replacement = self.new_window()
        replacement.ai.stop()
        ext = replacement.extensions
        ext.entries = {
            "queue": ({"api": 2}, True, ""), "orders": ({"api": 2}, True, ""),
            "disabled": ({"api": 2}, False, ""), "legacy": ({"api": 1}, True, ""),
        }
        ext.available = lambda page: ext.entries[page][1]

        def open_page(page, *, background):
            ext.containers[page] = object()
            return True

        ext.launch = Mock(side_effect=open_page)
        ext._select = Mock()
        argv = [str(self.current), "--data", str(self.root), "--wait-ui", str(os.getpid())]
        with (
            patch.object(sys, "argv", argv),
            patch.object(portable, "QApplication"),
            patch.object(portable, "QTranslator"),
            patch.object(portable, "single_instance") as single,
            patch.object(portable, "Window", return_value=replacement),
            patch.object(portable, "open_store"),
            patch.object(portable, "init"),
            patch.object(portable.threading, "Thread"),
            patch.object(updates, "handoff") as handoff,
            patch.object(replacement, "show") as show,
        ):
            single.return_value.__enter__.return_value = True
            portable.main()
            handoff.assert_called_once_with(os.getpid(), self.home, self.current, background_root=self.root)
            show.assert_not_called()

        self.assertTrue(replacement.ai.server.isListening())
        self.assertEqual(list(ext.containers), ["queue", "orders"])
        self.assertEqual(ext.launch.call_count, 2)
        ext.launch.assert_any_call("queue", background=True)
        ext.launch.assert_any_call("orders", background=True)
        ext._select.assert_called_once_with("orders", ext.containers["orders"])
        receipt = self.status(key, window=replacement)
        self.assertEqual(receipt["name"], "app.restart")
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["result"], {"version": CURRENT, "status": "restarted"})
        self.assertEqual((ui_pointer.read_bytes(), worker_pointer.read_bytes()), before)
        self.assertEqual(updates.selected(self.home, updates.UI), self.target)
        self.assertEqual(updates.version_of(), CURRENT)
        self.assertEqual(updates.recorder_executable(), str(self.legacy))

    def test_reports_structured_reason_for_busy_devices_and_plugin_drafts(self):
        self.window.recorders.pending.add("device")
        self.assertEqual(
            self.dispatch("app.switch_version", version=NEW), {"error": "device_busy"}
        )
        self.window.recorders.pending.clear()
        self.window.extensions.opened["print_orders"] = SimpleNamespace(cart=["draft"])
        self.assertEqual(
            self.dispatch("app.switch_version", version=NEW), {"error": "draft_open"}
        )
        self.assertEqual(ai_updates.last(self.root), {})
        self.start_interface.assert_not_called()
        self.assert_no_manual_ui()

    def test_handoff_rechecks_busy_reason_before_closing_old_interface(self):
        build(self.target.parent, NEW)
        key = self.request("app.switch_version", version=NEW)
        self.wait_for(lambda: self.status(key), lambda row: row.get("phase") == "handoff")
        self.window.extensions.opened["print_orders"] = SimpleNamespace(cart=["draft"])
        (self.home / f".界面就绪-{self.child.pid}").write_text("ready", encoding="ascii")

        receipt = self.finish(key)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["result"], {"error": "draft_open"})
        self.assertEqual(updates.selected(self.home, updates.UI), self.current)
        self.assertFalse(self.window.exiting)
        self.window.close_for_upgrade.assert_not_called()
        self.assertIsNone(ai_updates.resume_state(self.root, os.getpid(), self.target))
        self.assert_no_manual_ui()

    def test_installed_switch_preserves_recorder_and_receipt_across_hosts(self):
        build(self.target.parent, NEW)
        self.window.info = {"recorder": {"running": True, "pid": 97531}}
        record_file = self.root / "设备采集.lock"
        pointer = self.home / (updates.WORKER + ".txt")
        before = pointer.read_bytes()
        with record_file.open("wb") as recorder:
            recorder.write(b"before\n")
            recorder.flush()
            key = self.request("app.switch_version", version=NEW)
            handoff = self.wait_for(
                lambda: self.status(key), lambda row: row.get("phase") == "handoff"
            )
            self.assertEqual(handoff["status"], "running")
            self.start_interface.assert_called_once_with(self.target, self.root, os.getpid())
            self.assertEqual(updates.selected(self.home, updates.UI), self.current)
            self.assertEqual(
                self.dispatch("app.switch_version", version=NEW), {"error": "update_in_progress"}
            )
            self.assert_no_manual_ui()
            self.assertFalse(self.window.exiting)

            (self.home / f".界面就绪-{self.child.pid}").write_text("ready", encoding="ascii")
            self.wait_for(lambda: self.window.exiting, bool)
            self.window.close_for_upgrade.assert_called_once_with(True)
            self.assertFalse(self.window.ai.server.isListening())

            with patch.object(sys, "executable", str(self.target)):
                replacement = self.new_window()
                self.assertEqual(self.status(key, window=replacement), handoff)
                resume = ai_updates.resume_state(self.root, os.getpid(), self.target)
                self.assertIsNotNone(resume)
                self.assertIsNone(ai_updates.resume_state(self.root, os.getpid() + 1, self.target))
                self.assertFalse(resume["layout"]["visible"])
                with patch.object(replacement, "show") as show:
                    ai_updates.restore(replacement, resume)
                    show.assert_not_called()
                updates.select(self.home, updates.UI, self.target)
                ai_updates.finish_resume(self.root, resume, True)
                self.assertEqual(updates.recorder_executable(), str(self.legacy))
                recorder.write(b"after\n")

            receipt = self.status(key, window=replacement)
            self.assertEqual(receipt["status"], "completed")
            self.assertEqual(
                receipt["result"],
                {"version": NEW, "previous": CURRENT, "activation": "now", "status": "active"},
            )
            self.assertNotIn("phase", receipt)
            self.assertEqual(
                self.status("0" * 32, window=replacement), {"error": "unknown_request"}
            )

        self.assertFalse(privacy.paused(self.root))
        self.assertFalse((self.root / privacy.STOP).exists())
        self.assertFalse((self.root / privacy.SPOOL).exists())
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(record_file.read_bytes(), b"before\nafter\n")

