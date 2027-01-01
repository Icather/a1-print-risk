"""The board may retire the two known pages only, once, after a verified transition."""
from pathlib import Path
import tempfile
import importlib.util
import unittest
from unittest.mock import patch
import io
import json
from zipfile import ZipFile

from a1risk import farm_upgrade as change, plugins


def package(name, version, body="pass"):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("plugin.json", json.dumps(dict(id=name, version=version, name="Test", api=2,
                       description="Test board", ui={"icon": "grid"})))
        z.writestr("plugin/__init__.py", "def open_plugin(context): " + body + "\n")
    return plugins.parse(buf.getvalue())


class BoardTransitionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = self.home / "data"
        self.farm = self.data / "插件数据" / "a1_local_farm"
        self.farm.mkdir(parents=True)
        (self.farm / "farm.sqlite3").write_bytes(b"unchanged")
        self.reg = plugins.Registry(self.home / "local" / "plugins-v1")
        for key in (*change.PAIR, "a1_independent", change.BOARD):
            p = package(key, "3.0.0" if key == change.BOARD else "2.6.0")
            self.reg.install(p, p.digest)
        self.digest = p.digest

    def stage(self):
        return change.stage_board(self.home, self.data, self.digest, registry=self.reg)

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "the desktop installer requires QtCore.QLockFile")
    def run_plan(self, data=None):
        return change.apply_board(self.home, data or self.data, registry=self.reg)

    def old(self):
        return [self.reg.read(k)[1] for k in change.PAIR]

    def test_one_time_retirement_keeps_packages_and_other_plugin(self):
        self.assertEqual("none", self.run_plan())
        self.assertEqual(self.stage(), self.stage())
        self.assertEqual("other_library", self.run_plan(self.home))
        self.assertEqual([True, True], self.old())
        self.assertEqual("installed", self.run_plan())
        self.assertEqual([False, False], self.old())
        self.assertEqual("none", self.run_plan())
        self.assertTrue(self.reg.read(change.BOARD)[1] and self.reg.read("a1_independent")[1])
        self.assertEqual((self.farm / "farm.sqlite3").read_bytes(), b"unchanged")

    def test_live_owner_and_other_update_block(self):
        self.stage()
        owner = self.farm / "管理会话.lock"
        owner.touch()
        self.assertEqual("busy", self.run_plan())
        owner.unlink()
        change._pending(self.reg).touch()
        self.assertEqual("other_plan", self.run_plan())
        self.assertEqual([True, True], self.old())

    def test_respects_replaced_package_and_no_replay(self):
        self.stage()
        other = package(change.PAIR[0], "2.6.1", "return 42")
        self.reg.install(other, other.digest)
        self.assertEqual("changed", self.run_plan())
        self.assertEqual([True, True], self.old())
        self.assertEqual("none", self.run_plan())

    def test_no_board_no_transition(self):
        self.stage()
        self.reg.enable(change.BOARD, False)
        self.assertEqual("changed", self.run_plan())
        with self.assertRaises(ValueError):
            self.stage()
        self.assertEqual([True, True], self.old())

    def test_direct_queue_keeps_version_and_approved_retirement(self):
        direct = package(change.PAIR[0], "2.6.2")
        self.reg.install(direct, direct.digest)
        self.stage()
        self.assertEqual("installed", self.run_plan())
        self.assertEqual([False, False], self.old())
        self.assertEqual(direct.digest, self.reg.read(change.PAIR[0])[0].digest)

    def test_unknown_version_does_not_replace_authorized_pair(self):
        newer = package(change.PAIR[1], "2.6.2")
        self.reg.install(newer, newer.digest)
        with self.assertRaises(ValueError):
            self.stage()
        self.assertEqual([True, True], self.old())

    def test_restore_on_error(self):
        self.stage()
        original = self.reg.enable
        def fail_second(k, v):
            if k == change.PAIR[1] and not v:
                raise OSError()
            return original(k, v)
        with patch.object(self.reg, "enable", side_effect=fail_second):
            self.assertEqual("failed", self.run_plan())
        self.assertEqual([True, True], self.old())
        self.assertEqual("installed", self.run_plan())
