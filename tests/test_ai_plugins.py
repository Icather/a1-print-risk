"""Offline checks for silent plugin maintenance and shared farm protection."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication, QEvent, QLockFile, QThreadPool
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton, QStackedWidget, QWidget

from a1risk import ai_plugins, plugin_catalog, plugin_ui, plugins


def package(key="local_sample", version="1.0.0"):
    data = io.BytesIO()
    manifest = {"api": 2, "id": key, "name": "临时测试插件", "description": "临时测试",
                "version": version, "ui": {"icon": "puzzle"}}
    with ZipFile(data, "w") as archive:
        archive.writestr("plugin.json", json.dumps(manifest))
        archive.writestr("plugin/__init__.py", "raise RuntimeError('silent installation must not import code')")
    return plugins.parse(data.getvalue())


class SimulatedPage(QWidget):
    def __init__(self):
        super().__init__()
        self.can_close = Mock(return_value=True)
        self.close_events = 0

    def closeEvent(self, event):
        self.close_events += 1
        event.accept()


class SilentPlugins(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.registry = plugins.Registry(self.root / "已安装插件")
        self.window = QWidget()
        self.addCleanup(self.dispose)
        self.window.root = self.root / "临时设备数据"
        self.window.busy = self.window.exiting = False
        self.window.pages = QStackedWidget(self.window)
        self.base_page = QWidget()
        self.window.pages.addWidget(self.base_page)
        self.window.pages.setCurrentWidget(self.base_page)
        self.window.restore = Mock(side_effect=AssertionError("foreground restoration"))
        self.ext = self.window.extensions = plugin_ui.Extensions(
            self.window, QPushButton(self.window), self.registry,
        )
        for owner, name in ((plugin_ui, "question"), (QFileDialog, "getOpenFileNames"),
                            (QMessageBox, "warning"), (QMessageBox, "information")):
            mocked = self.enterContext(patch.object(owner, name, side_effect=AssertionError(name)))
            self.addCleanup(mocked.assert_not_called)

    def dispose(self):
        self.ext.debounce.stop()
        self.window.restore.assert_not_called()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def call(self, name, **args):
        return ai_plugins.ai_call(self.window, "plugins." + name, args)

    def local(self, pkg):
        path = self.root / "本机测试.a1plugin"
        path.write_bytes(pkg.raw)
        return path

    def install_fixture(self, pkg):
        self.registry.install(pkg, pkg.digest)
        self.ext.reload()

    def open_simulated(self, key):
        pane, page = QStackedWidget(), SimulatedPage()
        pane.addWidget(page)
        self.window.pages.addWidget(pane)
        self.ext.opened[key] = page
        self.ext.containers[key] = pane
        return page

    def farm_session(self, pages):
        store = SimpleNamespace(active=Mock(return_value={}), manual=Mock(return_value=set()))
        farm = SimpleNamespace(store=store, authorized=set(), release={})
        session = SimpleNamespace(exclusive=False, pages=pages, farm=farm)
        self.ext.services["a1_local_farm/workspace/2"] = session
        return session

    def test_tools_are_background_writes_with_closed_schemas(self):
        specs = {tool["name"]: tool for tool in ai_plugins.ai_tools()}
        self.assertEqual(set(specs), {"plugins.install", "plugins.install_catalog", "plugins.set_enabled", "plugins.remove"})
        for spec in specs.values():
            self.assertEqual(spec["mode"], "write")
            self.assertTrue(spec["external"])
            self.assertFalse(spec["inputSchema"]["additionalProperties"])
        self.assertTrue(specs["plugins.install"]["worker"])
        self.assertTrue(specs["plugins.install_catalog"]["worker"])
        self.assertEqual(self.call("install_catalog", plugin_id="local_sample", url="https://example.invalid")["error"],
                         "invalid_arguments")
        self.assertEqual(self.call("set_enabled", plugin_id="local_sample", enabled=1)["error"], "invalid_arguments")

    def test_host_completes_worker_install_through_request_status_without_approval(self):
        from a1risk.ai_host import Host

        pkg = package()
        path = self.local(pkg)
        host = Host(self.window)
        self.addCleanup(host.stop)
        self.assertTrue(host.server.isListening())
        request = host.dispatch({"name": "plugins.install", "arguments": {"path": str(path), "sha256": pkg.digest}})
        self.assertEqual(request["status"], "running")
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        outcome = host.dispatch({"name": "app.request_status", "arguments": {"request_id": request["request_id"]}})
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["result"]["sha256"], pkg.digest)
        self.assertIsNone(QApplication.activeModalWidget())
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.registry.read(pkg.key)[0].digest, pkg.digest)

    def test_local_checksum_and_silent_registry_lifecycle(self):
        pkg = package()
        path = self.local(pkg)
        args = {"path": str(path)}
        self.assertEqual(self.call("install", **args)["error"], "checksum_required")
        self.assertEqual(self.call("install", **args, sha256="f" * 64)["error"], "checksum_mismatch")
        for remote in ("https://example.invalid/package.a1plugin", r"\\server\share\package.a1plugin"):
            self.assertEqual(self.call("install", path=remote, sha256=pkg.digest)["error"], "invalid_package_path")
        self.assertFalse(self.registry.keys())

        hashed = path.with_suffix(".a1plugin.sha256")
        hashed.write_text(f"{pkg.digest}  another.a1plugin\n", encoding="utf-8")
        self.assertEqual(self.call("install", **args)["error"], "invalid_checksum")
        hashed.write_text(f"{pkg.digest.upper()} *{path.name}\n", encoding="utf-8-sig")
        path.with_suffix(".sha256").write_text("f" * 64, encoding="utf-8")
        self.assertEqual(self.call("install", **args)["error"], "invalid_checksum")
        path.with_suffix(".sha256").write_text(pkg.digest, encoding="utf-8")
        self.assertTrue(self.call("install", **args)["changed"])
        self.assertFalse(self.call("install", **args, sha256=pkg.digest)["changed"])
        self.assertNotIn(f"_a1ext_{pkg.key}_{pkg.digest}", sys.modules)

        self.assertFalse(self.call("set_enabled", plugin_id=pkg.key, enabled=False)["enabled"])
        self.assertTrue(self.call("set_enabled", plugin_id=pkg.key, enabled=True)["enabled"])
        data = self.window.root / "插件数据" / pkg.key / "草稿.txt"
        data.parent.mkdir(parents=True)
        data.write_text("保留草稿", encoding="utf-8")
        self.assertTrue(self.call("remove", plugin_id=pkg.key)["removed"])
        self.assertFalse(self.call("remove", plugin_id=pkg.key)["removed"])
        self.assertFalse(self.registry.keys())
        self.assertEqual(data.read_text(encoding="utf-8"), "保留草稿")
        self.assertIsNone(self.ext.manager)
        self.assertIs(self.window.pages.currentWidget(), self.base_page)
        self.assertFalse(self.window.isVisible())

    def test_prepare_uses_exact_approved_bytes_and_finish_rechecks_open_page(self):
        pkg = package()
        path = self.local(pkg)
        args = {"path": str(path), "sha256": pkg.digest}
        with ThreadPoolExecutor() as worker:
            task = worker.submit(ai_plugins.prepare, "plugins.install", args).result(timeout=10)
        self.assertFalse(self.registry.keys())
        update = package(version="2.0.0")
        path.write_bytes(update.raw)
        self.assertEqual(ai_plugins.finish(self.window, "plugins.install", args, task)["sha256"], pkg.digest)
        self.assertEqual(self.registry.read(pkg.key)[0].digest, pkg.digest)

        args["sha256"] = update.digest
        update_task = ai_plugins.prepare("plugins.install", args)
        opened = self.open_simulated(pkg.key)
        result = ai_plugins.finish(self.window, "plugins.install", args, update_task)
        self.assertEqual((result["error"], result["reason"]), ("plugin_busy", "workspace_open"))
        self.assertEqual(self.registry.read(pkg.key)[0].digest, pkg.digest)
        self.assertEqual(opened.close_events, 0)
        opened.can_close.assert_not_called()

    def test_catalog_bundle_is_verified_and_keeps_newer_installation(self):
        pkg = package()
        bundled = self.local(pkg)
        release = plugin_catalog.Release(pkg.manifest, "example/project", bundled.name, pkg.digest, bundled)
        with (patch.object(plugin_catalog, "catalog", return_value=[release]),
              patch.object(plugin_catalog, "build_opener") as network):
            result = self.call("install_catalog", plugin_id=pkg.key)
            self.assertEqual((result["source"], result["sha256"]), ("bundled", pkg.digest))
            newer = package(version="2.0.0")
            self.install_fixture(newer)
            result = self.call("install_catalog", plugin_id=pkg.key)
            self.assertEqual((result["reason"], result["changed"]), ("newer_version_installed", False))
            bundled.write_bytes(newer.raw)
            self.assertEqual(self.call("install_catalog", plugin_id=pkg.key)["error"], "catalog_package_unavailable")
        network.assert_not_called()
        self.assertEqual(self.registry.read(pkg.key)[0].digest, newer.digest)

    def test_shared_farm_busy_guards_and_idle_page_close(self):
        queue = package("a1_print_queue")
        order = package("a1_print_orders")
        for pkg in (queue, order):
            self.install_fixture(pkg)
        q, o = self.open_simulated(queue.key), self.open_simulated(order.key)
        q.shared_running = Mock(return_value=False)
        q.sharing = None
        q.monitor = SimpleNamespace(isActive=Mock(return_value=False))
        o.cart = {}
        o.save_timer = SimpleNamespace(isActive=Mock(return_value=False))
        o.draft = self.root / "待保留草稿.json"
        session = self.farm_session({queue.key: q, order.key: o})
        active_pane = self.ext.containers[queue.key]
        self.ext._select(queue.key, active_pane)

        probes = (
            (session, "exclusive", True, "farm_maintenance"),
            (q, "can_close", Mock(return_value=False), "farm_work_in_progress"),
            (q, "shared_running", Mock(return_value=True), "farm_sharing_active"),
            (q, "sharing", SimpleNamespace(isVisible=lambda: True), "farm_sharing_open"),
            (q.monitor, "isActive", Mock(return_value=True), "farm_device_monitoring"),
            (o.save_timer, "isActive", Mock(return_value=True), "order_draft_pending"),
            (o, "cart", {"盘": 2}, "order_draft_open"),
            (session.farm.store, "active", Mock(return_value={"device": {"state": "printing"}}),
             "farm_device_session_active"),
        )
        for obj, attr, value, reason in probes:
            with self.subTest(reason=reason), patch.object(obj, attr, value):
                result = self.call("set_enabled", plugin_id=order.key, enabled=False)
                self.assertEqual((result["error"], result["reason"]), ("plugin_busy", reason))
                self.assertTrue(self.registry.read(order.key)[1])
                self.assertEqual(o.close_events, 0)
        o.draft.write_bytes(b"existing draft")
        self.assertEqual(self.call("remove", plugin_id=queue.key)["reason"], "order_draft_open")
        self.assertEqual(o.draft.read_bytes(), b"existing draft")
        o.draft.unlink()
        self.assertFalse(self.call("set_enabled", plugin_id=order.key, enabled=False)["enabled"])
        self.assertEqual(o.close_events, 1)
        self.assertEqual(q.close_events, 0)
        self.assertIs(self.window.pages.currentWidget(), active_pane)
        self.assertIsNone(self.ext.manager)

    def test_another_library_disabling_orders_preserves_a_draft_until_idle(self):
        order = package("a1_print_orders")
        self.install_fixture(order)
        page = self.open_simulated(order.key)
        self.farm_session({order.key: page})
        page.cart = {"plate": 2}
        self.registry.enable(order.key, False)
        self.ext._changed()
        self.assertIs(self.ext.opened[order.key], page)
        self.assertFalse(self.ext.available(order.key))
        self.assertEqual(page.close_events, 0)
        page.cart.clear()
        self.ext._changed()
        self.assertEqual(page.close_events, 1)
        self.assertNotIn(order.key, self.ext.opened)
        self.assertIsNone(self.ext.manager)

    def test_maintenance_does_not_import_unrelated_plugins(self):
        from a1risk.ai_host import Host

        pkg = package()
        self.install_fixture(pkg)
        host = Host(self.window)
        self.addCleanup(host.stop)
        with patch.object(host, "bindings", side_effect=AssertionError("imported unrelated plugins")):
            response = host.dispatch({"name": "plugins.set_enabled",
                                      "arguments": {"plugin_id": pkg.key, "enabled": False}})
        self.assertFalse(response["enabled"])

    def test_live_farm_lock_allows_same_desktop_and_blocks_unresolved_owner(self):
        pkg = package("a1_print_queue")
        self.install_fixture(pkg)
        farm_dir = self.ext._farm_dir()
        farm_dir.mkdir(parents=True)
        lock_path = farm_dir / "管理会话.lock"
        lock = QLockFile(str(lock_path))
        self.assertTrue(lock.tryLock(0))
        try:
            self.assertEqual(self.ext.background_change_block(pkg.key), "farm_session_other_window")
            self.farm_session({})
            self.assertIsNone(self.ext.background_change_block(pkg.key))
        finally:
            lock.unlock()
        lock_path.write_text("unresolved owner", encoding="utf-8")
        result = self.call("remove", plugin_id=pkg.key)
        self.assertEqual((result["error"], result["reason"]), ("plugin_busy", "farm_session_other_window"))
        self.assertTrue(self.registry.read(pkg.key)[1])
