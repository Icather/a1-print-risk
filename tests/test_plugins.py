import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from a1risk import plugins


def package(changes=None, files=None, *, source=None):
    mem = io.BytesIO()
    meta = dict(api=1, id="local_examples", name="样本计数", version="1.1.0", description="本机查看")
    meta.update(changes or {})
    with ZipFile(mem, "w") as z:
        z.writestr("plugin.json", json.dumps(meta))
        z.writestr(
            "plugin/__init__.py", source if source is not None else "from .detail import show as open_plugin"
        )
        z.writestr("plugin/detail.py", "def show(ctx): return ctx + 1")
        for entry in files or []:
            z.writestr(entry, "")
    return plugins.parse(mem.getvalue())


def module_name(pkg):
    return f"_a1ext_{pkg.key}_{pkg.digest}"


def unload_fixture(pkg):
    name = module_name(pkg)
    for module in tuple(sys.modules):
        if module == name or module.startswith(name + "."):
            del sys.modules[module]
    for loader in tuple(sys.meta_path):
        if getattr(loader, "name", None) == name:
            sys.meta_path.remove(loader)


class ExtensionsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = plugins.Registry(self.root)

    def test_no_automatic_execution_and_relative_import(self):
        p = package()
        self.addCleanup(unload_fixture, p)
        name = module_name(p)
        self.registry.install(p, p.digest)
        self.assertEqual(self.registry.keys(), [p.key])
        self.registry.read(p.key)
        self.assertNotIn(name, sys.modules)
        old = sys.path[:]
        self.assertEqual(self.registry.launch(p.key, 4), 5)
        self.assertEqual(old, sys.path)
        self.registry.enable(p.key, False)
        with self.assertRaises(ValueError):
            self.registry.launch(p.key, 4)
        self.registry.enable(p.key, True)
        updated = package({"version": "1.2.0"})
        self.registry.install(updated, updated.digest)
        self.assertEqual(len(list(self.root.glob("*.a1plugin"))), 1)
        self.registry.uninstall(p.key)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_catalog_uses_pinned_metadata_and_content(self):
        from a1risk.plugin_catalog import Release, catalog

        pkg = package({"api": 2, "ui": {"icon": "clock"}})
        release = Release(pkg.manifest, "org/project", "example.a1plugin", pkg.digest)
        self.assertEqual(release.status(None), "安装")
        self.assertEqual(release.status((pkg.manifest, True, pkg.digest)), "已安装")
        self.assertEqual(release.status((pkg.manifest, False, pkg.digest)), "启用")
        self.assertEqual(
            release.status(({**pkg.manifest, "version": "2.0.0"}, True, "a" * 64)), "已装更高版本"
        )
        self.assertEqual(release.status(({**pkg.manifest, "version": "1.0.0"}, True, "b" * 64)), "更新")
        self.assertEqual(release.status(({}, None, "")), "修复")
        self.assertEqual(release.verify(pkg.raw).digest, pkg.digest)
        with self.assertRaises(ValueError):
            release.verify(package().raw)
        with self.assertRaises(ValueError):
            Release({**pkg.manifest, "id": "other"}, "org/project", "example.a1plugin", pkg.digest).verify(
                pkg.raw
            )
        offers = catalog()
        self.assertEqual(len({item.key for item in offers}), len(offers))
        for item in offers:
            self.assertRegex(item.digest, r"^[0-9a-f]{64}$")
            self.assertTrue(item.url.startswith("https://github.com/"))
            self.assertTrue(item.url.endswith(".a1plugin"))

    def test_public_download_boundaries(self):
        from a1risk import plugin_catalog as catalog

        pkg = package({"api": 2, "ui": {"icon": "clock"}})
        offer = catalog.Release(pkg.manifest, "test/examples", "example.a1plugin", pkg.digest)
        for url in (
            "http://github.com/",
            "https://elsewhere.invalid",
            "https://github.com.example.org",
            "file:///test",
        ):
            with self.assertRaises(ValueError):
                catalog._validate(url)

        def response(data, size):
            buf = io.BytesIO(data)
            buf.headers = {"Content-Length": str(size)}
            buf.geturl = lambda: "https://release-assets.githubusercontent.com/download"
            return buf

        with patch.object(catalog, "build_opener") as opener:
            send = opener.return_value.open
            send.return_value = response(pkg.raw, 0)
            self.assertEqual(catalog.download(offer).digest, pkg.digest)
            send.return_value = response(pkg.raw, plugins.MAX_SIZE + 42)
            with self.assertRaises(ValueError):
                catalog.download(offer)
            with patch.object(plugins, "MAX_SIZE", len(pkg.raw) - 1):
                send.return_value = response(pkg.raw, 0)
                with self.assertRaises(ValueError):
                    catalog.download(offer)

    def test_no_swaps_or_corrupt_installs(self):
        p = package()
        with self.assertRaises(ValueError):
            self.registry.install(p, "f" * 64)
        self.assertFalse(self.registry.keys())
        self.registry.install(p, p.digest)
        next(self.root.glob("*.a1plugin")).write_bytes(package({"version": "3.0.0"}).raw)
        with self.assertRaises(ValueError):
            self.registry.launch(p.key, 2)
        with self.assertRaises(ValueError):
            self.registry.enable(p.key, True)
        self.registry.uninstall(p.key)

    def test_strict_format(self):
        link = ZipInfo("plugin/linked.py")
        link.external_attr = 0o120777 << 16
        # ZipFile normalizes input separators on Windows. Change the wire format instead.
        with self.assertRaises(ValueError):
            plugins.parse(package().raw.replace(b"plugin/detail.py", b"plugin\\detail.py"))
        for name in ("../x", "plugin/../helper.py", "plugin/os.pyd", link):
            with self.subTest(path=name), self.assertRaises(ValueError):
                package(files=[name])
        for field in (
            {"api": True},
            {"api": 3},
            {"id": "../a"},
            {"id": "com1"},
            {"description": "\n"},
            {"version": "v1"},
            {"name": "<img/>"},
        ):
            with self.subTest(meta=field), self.assertRaises(ValueError):
                package(field)
        with self.assertRaises(ValueError):
            plugins.parse(b" " * (plugins.MAX_SIZE + 1))

    def test_v2_manifest_accepts_native_navigation_and_prediction_metadata(self):
        v1 = package()
        entries = {"icon": "layers", "order": 24, "prediction": "添加打印", "formats": [".3mf", ".gcode"]}
        v2 = package({"api": 2, "ui": entries})
        self.assertEqual(v1.manifest["api"], 1)
        self.assertNotIn("ui", v1.manifest)
        self.assertEqual(v2.manifest["ui"], entries)
        self.assertEqual(package({"api": 2, "ui": {"icon": "box"}}).manifest["api"], 2)

    def test_v2_manifest_rejects_unknown_or_invalid_contributions(self):
        invalid = [
            {"api": 2},
            {"api": 1, "ui": {"icon": "box"}},
            *(
                {"api": 2, "ui": ui}
                for ui in (
                    None,
                    [],
                    {},
                    {"icon": []},
                    {"icon": "../external"},
                    {"icon": "box", "extra": True},
                    {"icon": "box", "order": True},
                    {"icon": "box", "order": -1},
                    {"icon": "box", "order": 10000},
                    {"icon": "box", "prediction": ""},
                    {"icon": "box", "prediction": "<br>"},
                    {"icon": "box", "prediction": "字" * 17},
                    {"icon": "box", "formats": [".3mf"]},
                    {"icon": "box", "prediction": "发送", "formats": ".3mf"},
                    {"icon": "box", "prediction": "发送", "formats": []},
                    {"icon": "box", "prediction": "发送", "formats": [".stl"]},
                )
            ),
        ]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                package(changes)


WORKSPACE_PLUGIN = dedent("""\
    from PySide6.QtWidgets import QWidget

    class Workspace(QWidget):
        def __init__(self, context):
            super().__init__()
            assert context.api == 2
            self.context = context
            self.activations = []
            self.deactivations = 0
            self.allow_close = True

        def on_activate(self, action, payload):
            self.activations.append((action, payload))

        def on_deactivate(self):
            self.deactivations += 1

        def can_close(self):
            return self.allow_close

    def open_plugin(context):
        return Workspace(context)
""")


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extra required")
class DesktopExtensionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.addClassCleanup(cls.app.setQuitOnLastWindowClosed, cls.app.quitOnLastWindowClosed())
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout, QWidget
        from a1risk.plugin_ui import Extensions
        from a1risk.workspace_ui import SideRail, WorkspaceStack

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = plugins.Registry(self.root / "plugins")
        self.packages = []
        self.window = window = QWidget()
        window.root = self.root / "samples"
        window.root.mkdir()
        layout = QHBoxLayout(window)
        self.rail = SideRail(window)
        self.rail.finish()
        layout.addWidget(self.rail)
        self.pages = window.pages = WorkspaceStack()
        layout.addWidget(self.pages)
        self.prediction = window.prediction = prediction = QWidget()
        self.pages.addWidget(prediction)
        content = QVBoxLayout(prediction)
        prediction.path = prediction.data = None
        prediction.results = QLabel("预测结果")
        prediction.intro = QLabel("预测说明")
        prediction.plates = QComboBox()
        prediction.plates.addItem("第 4 盘", 4)
        prediction.plates.addItem("第 13 盘", 13)
        prediction.plugin_actions = QHBoxLayout()
        content.addWidget(prediction.intro)
        content.addWidget(prediction.results)
        content.addWidget(prediction.plates)
        content.addLayout(prediction.plugin_actions)
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.information = self.enterContext(patch.object(QMessageBox, "information"))
        self.ext = window.extensions = Extensions(window, self.rail.manage, self.registry, rail=self.rail)
        window.show()
        self.addCleanup(self.close_host)

    @staticmethod
    def deferred_deletes():
        from PySide6.QtCore import QCoreApplication, QEvent

        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def close_host(self):
        try:
            self.ext.shutdown()
        finally:
            self.ext.debounce.stop()
            self.window.close()
            self.window.deleteLater()
            self.deferred_deletes()
            for pkg in self.packages:
                unload_fixture(pkg)

    def install_fixture(self, key, name, *, ui=None, source=WORKSPACE_PLUGIN):
        changes = {"id": key, "name": name}
        if ui is not None:
            changes.update(api=2, ui=ui)
        pkg = package(changes, source=source)
        self.registry.install(pkg, pkg.digest)
        self.packages.append(pkg)
        self.ext.reload()
        return pkg

    def test_catalog_click_can_be_withdrawn_and_verified_install_runs_in_background(self):
        from a1risk import plugin_catalog, plugin_ui
        from PySide6.QtCore import QThreadPool

        pkg = package({"api": 2, "ui": {"icon": "book"}}, source=WORKSPACE_PLUGIN)
        self.packages.append(pkg)
        release = plugin_catalog.Release(pkg.manifest, "demo/example", "test.a1plugin", pkg.digest)
        with (
            patch.object(plugin_catalog, "catalog", return_value=[release]),
            patch.object(plugin_catalog, "download", return_value=pkg) as fetch,
            patch.object(plugin_ui, "question", return_value=False) as prompt,
        ):
            self.rail.manage.click()
            manager = self.ext.manager
            manager.filters["catalog"].click()
            self.app.processEvents()
            fetch.assert_not_called()
            manager.offers[pkg.key][1].click()
            self.assertEqual(manager.offers[pkg.key][1].text(), "取消安装")
            manager.offers[pkg.key][1].click()
            self.assertTrue(QThreadPool.globalInstance().waitForDone(4000))
            self.app.processEvents()
            self.assertFalse(self.registry.keys())

            manager.offers[pkg.key][1].click()
            manager.filters["all"].click()
            self.window.hide()
            self.assertTrue(QThreadPool.globalInstance().waitForDone(4000))
            self.app.processEvents()
            self.assertEqual(self.registry.keys(), [pkg.key])
            self.assertIn(pkg.key, self.rail.items)
            self.assertNotIn(module_name(pkg), sys.modules)
            prompt.assert_not_called()
            self.assertEqual(fetch.call_count, 2)
            manager.filters["catalog"].click()
            self.assertFalse(manager.offers[pkg.key][1].isEnabled())

    def test_catalog_rejects_wrong_bytes_and_respects_later_local_changes(self):
        from a1risk import plugin_catalog, plugin_ui
        from PySide6.QtCore import QThreadPool

        pkg = package({"api": 2, "ui": {"icon": "book"}}, source=WORKSPACE_PLUGIN)
        other = package({"api": 2, "ui": {"icon": "box"}}, source=WORKSPACE_PLUGIN)
        self.packages.extend([pkg, other])
        release = plugin_catalog.Release(pkg.manifest, "demo/example", "test.a1plugin", pkg.digest)
        with (patch.object(plugin_catalog, "catalog", return_value=[release]),
              patch.object(plugin_catalog, "download", side_effect=[other, pkg]),
              patch.object(plugin_ui, "question") as prompt):
            self.rail.manage.click()
            manager = self.ext.manager
            manager.filters["catalog"].click()
            manager.offers[pkg.key][1].click()
            self.assertTrue(QThreadPool.globalInstance().waitForDone(4000))
            self.app.processEvents()
            self.assertFalse(self.registry.keys())
            manager.offers[pkg.key][1].click()
            self.assertTrue(QThreadPool.globalInstance().waitForDone(4000))
            self.registry.install(other, other.digest)
            self.registry.enable(other.key, False)
            self.app.processEvents()
            current, enabled = self.registry.read(pkg.key)
            self.assertEqual(current.digest, other.digest)
            self.assertFalse(enabled)
            prompt.assert_not_called()

    def test_management_button_opens_native_page_without_running_plugins(self):
        late = self.install_fixture("local_late", "日志分析", ui={"icon": "chart", "order": 60})
        early = self.install_fixture("local_early", "打印农场", ui={"icon": "layers", "order": 10})
        self.assertEqual(list(self.rail.items), [early.key, late.key])
        self.assertEqual(self.rail.manage.accessibleName(), "插件管理")
        self.assertIsNone(self.rail.manage.menu())
        self.rail.manage.click()
        manager = self.ext.manager
        self.assertIs(self.pages.currentWidget(), manager)
        self.assertTrue(self.rail.manage.isChecked())
        self.assertEqual(list(manager.cards), [early.key, late.key])
        self.assertFalse(self.ext.opened)
        for pkg in (early, late):
            self.assertNotIn(module_name(pkg), sys.modules)
        self.rail.adapt(900)
        self.assertTrue(self.rail.compact)
        self.assertEqual(self.rail.items[early.key].accessibleName(), "打印农场")
        self.assertIn("打印农场", self.rail.items[early.key].toolTip())

        self.rail.items[early.key].click()
        view = self.ext.opened[early.key]
        pane = self.ext.containers[early.key]
        self.assertIn(module_name(early), sys.modules)
        self.assertNotIn(module_name(late), sys.modules)
        self.assertIs(self.pages.currentWidget(), pane)
        self.assertIs(pane.widget(), view)
        self.assertFalse(view.isWindow())
        self.assertTrue(self.rail.items[early.key].isChecked())
        self.rail.manage.click()
        self.assertIs(self.pages.currentWidget(), manager)
        self.assertEqual(view.deactivations, 1)
        manager.cards[early.key][2].click()
        self.assertIs(self.ext.opened[early.key], view)
        self.assertEqual(view.activations, [("open", None), ("open", None)])
        self.warning.assert_not_called()

    def test_manager_cards_reflow_after_visiting_other_pages(self):
        first = self.install_fixture("local_timers", "计时记录", ui={"icon": "clock", "order": 1})
        second = self.install_fixture("local_scans", "检测记录", ui={"icon": "chart", "order": 2})
        self.rail.manage.click()
        manager = self.ext.manager

        def same_row():
            self.app.processEvents()
            return manager.cards[first.key][0].y() == manager.cards[second.key][0].y()

        self.window.resize(1300, 780)
        self.assertTrue(same_row())
        self.window.resize(890, 620)
        self.assertFalse(same_row())
        self.rail.items[first.key].click()
        self.window.resize(1300, 780)
        self.app.processEvents()
        self.rail.manage.click()
        self.assertTrue(same_row())

    def test_manager_filters_search_and_toggle_update_the_sidebar(self):
        first = self.install_fixture("local_active", "打印农场", ui={"icon": "box"})
        second = self.install_fixture("local_metrics", "设备指标", ui={"icon": "chart"})
        self.rail.manage.click()
        manager = self.ext.manager
        manager.cards[second.key][1].click()
        self.assertFalse(self.registry.read(second.key)[1])
        self.assertEqual(list(self.rail.items), [first.key])
        manager.filters["on"].click()
        self.assertEqual(list(manager.cards), [first.key])
        manager.filters["off"].click()
        self.assertEqual(list(manager.cards), [second.key])
        self.assertTrue(manager.cards[second.key][2].isHidden())
        manager.search.setText("unmatched")
        self.assertFalse(manager.cards)
        manager.search.setText("LOCAL_METRICS")
        self.assertEqual(list(manager.cards), [second.key])
        manager.cards[second.key][1].click()
        self.assertTrue(self.registry.read(second.key)[1])
        self.assertIn(second.key, self.rail.items)
        self.assertFalse(manager.cards)
        manager.filters["all"].click()
        self.assertEqual(list(manager.cards), [second.key])
        self.assertFalse(self.ext.opened)
        self.assertNotIn(module_name(second), sys.modules)

    def test_manager_installs_and_uninstalls_a_package_without_importing_it(self):
        from a1risk import plugin_ui

        pkg = package({"api": 2, "id": "local_file", "ui": {"icon": "box"}}, source=WORKSPACE_PLUGIN)
        self.packages.append(pkg)
        archive = self.root / "fixture.a1plugin"
        archive.write_bytes(pkg.raw)
        self.rail.manage.click()
        manager = self.ext.manager
        with patch.object(plugin_ui.QFileDialog, "getOpenFileNames", return_value=([str(archive)], "")):
            with patch.object(plugin_ui, "question", return_value=True) as confirm_install:
                manager.add_btn.click()
        confirm_install.assert_called_once()
        self.assertEqual(self.registry.keys(), [pkg.key])
        self.assertIn(pkg.key, self.rail.items)
        self.assertNotIn(module_name(pkg), sys.modules)
        actions = manager.cards[pkg.key][3].menu().actions()
        uninstall = next(action for action in actions if action.text().startswith("卸载"))
        with patch.object(plugin_ui, "question", return_value=True) as confirm_remove:
            uninstall.trigger()
        confirm_remove.assert_not_called()
        self.assertEqual(self.registry.keys(), [])
        self.assertNotIn(pkg.key, manager.cards)
        self.assertNotIn(pkg.key, self.rail.items)
        self.assertNotIn(module_name(pkg), sys.modules)
        self.warning.assert_not_called()

    def test_v1_keeps_an_independent_reusable_window_and_local_context(self):
        from a1risk.plugin_ui import PluginContext

        legacy = self.install_fixture(
            "local_v1",
            "旧版统计",
            source=dedent("""\
            from PySide6.QtWidgets import QDialog
            def open_plugin(ctx):
                assert ctx.api == 1
                return QDialog(ctx.window)
        """),
        )
        self.rail.manage.click()
        manager = self.ext.manager
        self.assertNotIn(module_name(legacy), sys.modules)
        self.rail.items[legacy.key].click()
        view = self.ext.opened[legacy.key]
        self.assertTrue(view.isWindow())
        self.assertIs(self.pages.currentWidget(), manager)
        self.assertNotIn(legacy.key, self.ext.containers)
        self.rail.items[legacy.key].click()
        self.assertIs(self.ext.opened[legacy.key], view)
        view.close()
        self.deferred_deletes()
        self.assertNotIn(legacy.key, self.ext.opened)

        context = PluginContext(self.window, legacy.key)
        self.assertEqual(context.profiles()[0]["updated"], 0)
        self.assertIsNone(context.preview())
        with self.assertRaises(ValueError):
            context.preview(self.root / "unknown")
        self.warning.assert_not_called()

    def test_workspaces_share_one_host_instance_and_navigate_with_payload(self):
        sender = self.install_fixture("local_sender", "计划任务", ui={"icon": "send"})
        recipient = self.install_fixture("local_receiver", "记录日志", ui={"icon": "book"})
        self.rail.items[sender.key].click()
        sender_view = self.ext.opened[sender.key]
        initial = object()
        create = Mock(return_value=initial)
        rejected_factory = Mock()
        self.assertIs(sender_view.context.shared("local-test", create), initial)
        self.assertNotIn(module_name(recipient), sys.modules)
        self.assertTrue(sender_view.context.available(recipient.key))

        payload = {"sample": "test", "plate": 13}
        self.assertTrue(sender_view.context.navigate(recipient.key, "review", payload))
        recipient_view = self.ext.opened[recipient.key]
        self.assertIs(self.pages.currentWidget(), self.ext.containers[recipient.key])
        self.assertEqual(sender_view.deactivations, 1)
        self.assertEqual(recipient_view.activations, [("review", payload)])
        self.assertIs(recipient_view.context.shared("local-test", rejected_factory), initial)
        recipient_view.context.release_shared("local-test", object())
        self.assertIs(recipient_view.context.shared("local-test", rejected_factory), initial)
        rejected_factory.assert_not_called()
        create.assert_called_once()
        sender_view.context.release_shared("local-test", initial)
        replacement = object()
        self.assertIs(recipient_view.context.shared("local-test", lambda: replacement), replacement)
        self.assertFalse(sender_view.context.navigate("absent_extension"))
        self.warning.assert_not_called()

    def test_prediction_button_only_appears_for_supported_results_and_passes_selected_plate(self):
        pkg = self.install_fixture(
            "local_predict", "打印农场", ui={"icon": "layers", "prediction": "加入任务", "formats": [".3mf"]}
        )
        button = self.ext.actions[pkg.key]
        prediction = self.prediction
        self.assertTrue(button.isHidden())
        prediction.path = self.root / "unsupported.gcode"
        prediction.data = {"plates": {4: {}, 13: {}}}
        self.ext.update_prediction()
        self.assertTrue(button.isHidden())
        prediction.path = self.root / "fixture.3MF"
        prediction.results.hide()
        self.ext.update_prediction()
        self.assertTrue(button.isHidden())
        prediction.results.show()
        prediction.plates.setCurrentIndex(1)
        self.ext.update_prediction()
        self.assertFalse(button.isHidden())
        self.assertNotIn(module_name(pkg), sys.modules)
        button.click()
        view = self.ext.opened[pkg.key]
        self.assertEqual(view.activations, [("prediction", {"path": prediction.path, "plate": 13})])
        self.assertIs(self.pages.currentWidget(), self.ext.containers[pkg.key])
        self.warning.assert_not_called()

    def test_disabling_active_workspace_removes_navigation_page_and_prediction_action(self):
        pkg = self.install_fixture(
            "local_cleanup", "打印农场", ui={"icon": "layers", "prediction": "加入任务"}
        )
        self.rail.items[pkg.key].click()
        view = self.ext.opened[pkg.key]
        pane = self.ext.containers[pkg.key]
        view.context.badge(7)
        self.assertEqual(self.rail.items[pkg.key].badge, "7")
        data = view.context.data_dir / "retained.txt"
        data.parent.mkdir(parents=True)
        data.write_text("local fixture", encoding="utf-8")
        self.ext.toggle(pkg.key, False)
        self.assertFalse(self.registry.read(pkg.key)[1])
        self.assertNotIn(pkg.key, self.ext.opened)
        self.assertNotIn(pkg.key, self.ext.containers)
        self.assertNotIn(pkg.key, self.ext.actions)
        self.assertNotIn(pkg.key, self.rail.items)
        self.assertFalse(self.ext.badges.get(pkg.key))
        self.assertEqual(self.pages.indexOf(pane), -1)
        self.assertIs(self.pages.currentWidget(), self.ext.manager)
        self.assertEqual(data.read_text(encoding="utf-8"), "local fixture")
        self.ext.toggle(pkg.key, True)
        self.assertIn(pkg.key, self.rail.items)
        self.assertIn(pkg.key, self.ext.actions)
        self.assertNotIn(pkg.key, self.ext.opened)
        self.warning.assert_not_called()

    def test_busy_workspace_keeps_its_registration_when_close_is_refused(self):
        pkg = self.install_fixture("local_busy", "运行任务", ui={"icon": "clock"})
        self.rail.items[pkg.key].click()
        view = self.ext.opened[pkg.key]
        view.allow_close = False
        self.addCleanup(setattr, view, "allow_close", True)
        self.ext.toggle(pkg.key, False)
        self.assertTrue(self.registry.read(pkg.key)[1])
        self.assertIn(pkg.key, self.rail.items)
        self.assertIs(self.ext.opened[pkg.key], view)
        self.assertIs(self.pages.currentWidget(), self.ext.containers[pkg.key])
        self.information.assert_called_once()
        self.warning.assert_not_called()
