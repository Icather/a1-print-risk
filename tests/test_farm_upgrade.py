"""The desktop must not touch a live registry, other profiles, or altered packages."""
import io
import json
from pathlib import Path
import tempfile
import importlib.util
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from a1risk import farm_upgrade as upgrade, plugins


def pkg(key, version):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("plugin.json", json.dumps(dict(id=key, version=version, name="Test",
                       description="Isolated test", api=2, ui={"icon": "grid"})))
        z.writestr("plugin/__init__.py", "def open_plugin(context): pass\n")
    return plugins.parse(buf.getvalue())


class DeferredPairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bundle = self.home / "bundled"
        self.bundle.mkdir()
        self.reg = plugins.Registry(self.home / "local" / "plugins-v1")
        self.approved = {}
        for key in upgrade.PAIR:
            old = pkg(key, "2.6.0")
            self.reg.install(old, old.digest)
            new = pkg(key, "2.6.1")
            self.approved[key] = new.digest
            (self.bundle / (key + ".a1plugin")).write_bytes(new.raw)

    def stage(self):
        return upgrade.stage(self.home, self.home, self.bundle, self.approved, registry=self.reg)

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "the desktop installer requires QtCore.QLockFile")
    def apply(self, home=None):
        return upgrade.apply_pending(home or self.home, self.home, registry=self.reg, bundled=self.bundle)

    def versions(self):
        return [self.reg.read(key)[0].manifest["version"] for key in upgrade.PAIR]

    def test_explicit_one_time_upgrade_does_not_hot_swap(self):
        self.assertEqual(self.apply(), "none")
        self.assertEqual(self.stage(), self.stage())
        self.assertEqual(self.versions(), ["2.6.0"] * 2)
        self.assertEqual(self.apply(self.home / "other"), "other_home")
        self.assertEqual(self.versions(), ["2.6.0"] * 2)
        self.assertEqual(self.apply(), "installed")
        self.assertEqual(self.versions(), ["2.6.1"] * 2)
        self.assertEqual(self.apply(), "none")
        self.assertEqual(json.loads((self.reg.root.parent / "farm-update.result.json").read_bytes())["status"],
                         "installed")

    def test_disabled_or_removed_plugin_cancels_pair(self):
        self.stage()
        key = upgrade.PAIR[1]
        self.reg.enable(key, False)
        self.assertEqual(self.apply(), "disabled")
        self.assertFalse(self.reg.read(key)[1])
        self.assertEqual(self.versions(), ["2.6.0"] * 2)
        self.reg.enable(key, True)
        self.assertEqual(self.apply(), "none")
        self.stage()
        self.reg.uninstall(key)
        self.assertEqual(self.apply(), "changed")
        self.assertEqual(self.apply(), "none")
        self.assertNotIn(key, self.reg.keys())

    def test_newer_version_wins(self):
        self.stage()
        new = pkg(upgrade.PAIR[1], "2.7.0")
        self.reg.install(new, new.digest)
        self.assertEqual(self.apply(), "changed")
        self.assertEqual(self.versions(), ["2.6.0", "2.7.0"])

    def test_digest_of_both_must_match_before_any_writes(self):
        self.stage()
        key = upgrade.PAIR[1]
        (self.bundle / (key + ".a1plugin")).write_bytes(pkg(key, "2.7.0").raw)
        self.assertEqual(self.apply(), "failed")
        self.assertEqual(self.versions(), ["2.6.0"] * 2)

    def test_rollback_and_retry(self):
        self.stage()
        install = self.reg.install
        def fail_second(package, approved):
            if package.key == upgrade.PAIR[1] and package.manifest["version"] == "2.6.1":
                raise OSError("disk")
            install(package, approved)
        with patch.object(self.reg, "install", side_effect=fail_second):
            self.assertEqual(self.apply(), "failed")
        self.assertEqual(self.versions(), ["2.6.0"] * 2)
        self.assertEqual(self.apply(), "installed")
        self.assertEqual(self.versions(), ["2.6.1"] * 2)

    def test_recover_from_interrupted_install(self):
        self.stage()
        key = upgrade.PAIR[0]
        self.reg.install(plugins.inspect_package(self.bundle / (key + ".a1plugin")), self.approved[key])
        self.assertEqual(self.apply(), "installed")
        self.assertEqual(self.versions(), ["2.6.1"] * 2)

    def test_untrusted_or_missing_package(self):
        self.approved[upgrade.PAIR[0]] = "0" * 64
        with self.assertRaises(ValueError):
            self.stage()
        self.assertEqual(self.apply(), "none")
        self.assertEqual(self.versions(), ["2.6.0"] * 2)

    def test_never_change_live_workspace_or_different_library(self):
        self.stage()
        self.assertEqual(upgrade.apply_pending(self.home, self.home / "other", registry=self.reg,
                                                bundled=self.bundle), "other_library")
        farm = self.home / "插件数据" / "a1_local_farm"
        farm.mkdir(parents=True)
        lock = farm / "管理会话.lock"
        lock.write_bytes(b"unknown owner")
        self.assertEqual(self.apply(), "busy")
        self.assertEqual(lock.read_bytes(), b"unknown owner")
        self.assertEqual(self.versions(), ["2.6.0"] * 2)
        lock.unlink()
        self.assertEqual(self.apply(), "installed")
        self.assertFalse(lock.exists())
