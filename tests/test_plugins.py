import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from a1risk import plugins


def package(changes=None, files=None):
    mem = io.BytesIO()
    meta = dict(api=1, id="local_examples", name="样本计数", version="1.1.0", description="本机查看")
    meta.update(changes or {})
    with ZipFile(mem, "w") as z:
        z.writestr("plugin.json", json.dumps(meta))
        z.writestr("plugin/__init__.py", "from .detail import show as open_plugin")
        z.writestr("plugin/detail.py", "def show(ctx): return ctx + 1")
        for entry in files or []:
            z.writestr(entry, "")
    return plugins.parse(mem.getvalue())


class ExtensionsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = plugins.Registry(self.root)

    def test_no_automatic_execution_and_relative_import(self):
        p = package()
        name = "_a1ext_" + p.key + "_" + p.digest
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
        for field in ({"api": True}, {"api": 2}, {"id": "../a"}, {"id": "com1"},
                      {"description": "\n"}, {"version": "v1"}, {"name": "<img/>"}):
            with self.subTest(meta=field), self.assertRaises(ValueError):
                package(field)
        with self.assertRaises(ValueError):
            plugins.parse(b" " * (plugins.MAX_SIZE + 1))

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extra required")
    def test_menu_runs_only_on_demand_and_reuses_window(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QPushButton, QWidget
        from PySide6.QtCore import QCoreApplication, QEvent
        from a1risk.plugin_ui import Extensions, PluginContext
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        window = QWidget()
        window.root = self.root / "samples"
        window.root.mkdir()
        ex = Extensions(window, QPushButton(window), self.registry)
        mem = io.BytesIO()
        with ZipFile(mem, "w") as z:
            z.writestr("plugin.json", json.dumps(package().manifest))
            z.writestr("plugin/__init__.py", "from PySide6.QtWidgets import QDialog\n"
                       "def open_plugin(ctx):\n assert ctx.api == 1\n return QDialog(ctx.window)")
        p = plugins.parse(mem.getvalue())
        self.registry.install(p, p.digest)
        ex.populate()
        self.assertFalse(ex.opened)
        self.assertEqual(ex.menu.actions()[0].text(), "样本计数")
        ex.menu.actions()[0].trigger()
        win = ex.opened[p.key]
        ex.launch(p.key)
        self.assertIs(win, ex.opened[p.key])
        win.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertFalse(ex.opened)
        context = PluginContext(window, p.key)
        self.assertEqual(context.profiles()[0]["updated"], 0)
        self.assertIsNone(context.preview())
        with self.assertRaises(ValueError):
            context.preview(self.root.parent)
        window.close()
