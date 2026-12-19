"""Exercise consent and account handling on the native encrypted backup panel."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop")
class OriginalUploadUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from a1risk import github, originals
        from a1risk.contributions import init
        from a1risk.github_ui import GitHubDialog
        from a1risk.store import open_store

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "运行数据"
        self.public_link = github.WEB + "/pull/12"
        self.original_link = github.WEB + "/pull/13"
        with open_store(self.root) as store:
            init(store)
            with store.db:
                store.db.execute("INSERT INTO preferences VALUES('last_github_pr',?)", (self.public_link,))
        self.public_bundle = {"records": [{"data": {"features": {}}}]}
        self.plan = SimpleNamespace(summary="指纹：abc\n盘 1：切片.3mf 124 字节\n缺失：关联 STL")
        self.enterContext(patch.object(github, "preview", return_value=self.public_bundle))
        self.preview = self.enterContext(patch.object(originals, "preview", return_value=self.plan))
        self.send = self.enterContext(patch.object(originals, "publish", return_value=self.original_link))
        self.public_send = self.enterContext(patch.object(github, "publish"))
        self.identity = ("fixture", 1)
        self.enterContext(patch.object(github, "account", return_value=self.identity))
        self.dlg = GitHubDialog(None, self.root, "selected-run")
        self.addCleanup(self.close_dialog)

    def close_dialog(self):
        self.finish()
        self.dlg.reject()
        self.app.processEvents()

    def finish(self):
        from PySide6.QtCore import QThreadPool

        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.assertFalse(self.dlg.busy)

    def open_preview(self):
        self.dlg.originals_button.click()
        self.finish()

    def login(self):
        self.dlg.signin.click()
        self.finish()

    def consent(self):
        self.dlg.original_rights.click()
        self.dlg.original_permission.click()

    def test_independent_consents_and_repeat_backup(self):
        dlg = self.dlg
        self.login()
        dlg.consent.click()
        self.assertTrue(dlg.send.isEnabled())
        self.open_preview()
        self.assertEqual(self.preview.call_args.args[1], "selected-run")
        self.assertFalse(dlg.consent.isChecked())
        self.assertTrue(dlg.send.isHidden())
        self.assertTrue(dlg.copy.isHidden())
        self.assertTrue(dlg.last.isHidden())
        self.assertFalse(dlg.original_send.isEnabled())
        self.assertFalse(dlg.original_rights.isChecked())
        self.assertFalse(dlg.original_permission.isChecked())
        self.assertIn("@fixture", dlg.viewer.toPlainText())
        self.assertIn(self.plan.summary, dlg.viewer.toPlainText())
        dlg.original_rights.click()
        self.assertFalse(dlg.original_send.isEnabled())
        dlg.original_rights.click()
        dlg.original_permission.click()
        self.assertFalse(dlg.original_send.isEnabled())
        dlg.original_rights.click()
        self.assertTrue(dlg.original_send.isEnabled())
        dlg.original_send.click()
        self.finish()
        self.assertEqual(self.send.call_args.args[1:], ("selected-run", self.plan, self.identity))
        self.assertEqual(self.send.call_args.kwargs, {"consent": True})
        self.assertEqual(dlg.original_link, self.original_link)
        self.assertEqual(dlg.link, self.public_link)
        self.assertFalse(dlg.original_last.isHidden())
        self.assertFalse(dlg.original_rights.isChecked())
        self.assertFalse(dlg.original_permission.isChecked())
        self.assertFalse(dlg.original_send.isEnabled())
        self.consent()
        dlg.original_send.click()
        self.finish()
        self.assertEqual(self.send.call_count, 2)
        self.public_send.assert_not_called()
        dlg.originals_button.click()
        self.assertFalse(dlg.send.isHidden())
        self.assertTrue(dlg.original_send.isHidden())
        self.assertFalse(dlg.send.isEnabled())
        self.assertEqual(dlg.link, self.public_link)

    def test_change_scope_account_refresh_and_error_require_fresh_consent(self):
        dlg = self.dlg
        self.open_preview()
        self.assertIn("尚未登录", dlg.viewer.toPlainText())
        self.assertFalse(dlg.original_rights.isEnabled())
        self.login()
        self.consent()
        dlg.scope.setCurrentIndex(dlg.scope.count() - 1)
        self.finish()
        self.assertIsNone(self.preview.call_args.args[1])
        self.assertFalse(dlg.original_send.isEnabled())
        self.consent()
        dlg.reload.click()
        self.finish()
        self.assertFalse(dlg.original_send.isEnabled())
        self.consent()
        dlg.connected(("changed", 2))
        self.assertIn("@changed", dlg.viewer.toPlainText())
        self.assertFalse(dlg.original_send.isEnabled())
        self.consent()
        self.send.side_effect = ValueError("原件变化，请重新预览")
        dlg.original_send.click()
        self.finish()
        self.assertIn("请重新预览", dlg.notice.text())
        self.assertFalse(dlg.original_send.isEnabled())
        self.preview.side_effect = ValueError("没有可上传的已结束记录")
        dlg.reload.click()
        self.finish()
        self.assertIsNone(dlg.original_plan)
        self.assertFalse(dlg.original_rights.isEnabled())
        self.assertFalse(dlg.original_send.isEnabled())
        self.assertEqual(dlg.viewer.toPlainText(), "")
        self.assertIn("没有可上传", dlg.notice.text())
