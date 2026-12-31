"""Exercise the contribution layers using synthetic fixtures and mock uploads."""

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
        from a1risk import github, originals, training
        from a1risk.contributions import init
        from a1risk.github_ui import GitHubDialog
        from a1risk.store import open_store

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "运行数据"
        self.public_link = github.WEB + "/pull/12"
        self.original_link = github.WEB + "/pull/13"
        self.training_link = github.WEB + "/pull/14"
        with open_store(self.root) as store:
            init(store)
            with store.db:
                store.db.execute("INSERT INTO preferences VALUES('last_github_pr',?)", (self.public_link,))
        self.plan = SimpleNamespace(summary="指纹：abc\n盘 1：切片.3mf 124 字节\n缺失：关联 STL")
        self.train_plan = SimpleNamespace(summary='盘 1：指标与结果\n{"layer_count": 75}')
        self.public_preview = self.enterContext(patch.object(github, "preview", create=True))
        self.public_send = self.enterContext(patch.object(github, "publish", create=True))
        self.preview = self.enterContext(patch.object(originals, "preview", return_value=self.plan))
        self.send = self.enterContext(patch.object(originals, "publish", return_value=self.original_link))
        self.train_preview = self.enterContext(patch.object(training, "preview", return_value=self.train_plan))
        self.train_send = self.enterContext(patch.object(training, "publish", return_value=self.training_link))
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

    def test_default_public_layer_only_explains_aggregates(self):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QPushButton

        dlg = self.dlg
        self.assertEqual(dlg.mode, "public")
        self.assertIn("多位贡献者", dlg.viewer.toPlainText())
        self.assertIn("统计汇总", dlg.viewer.toPlainText())
        self.assertFalse(dlg.last.isHidden())
        self.assertTrue(dlg.scope.isHidden())
        self.assertTrue(dlg.cancel_preview.isHidden())
        self.assertTrue(dlg.original_send.isHidden())
        self.assertTrue(dlg.training_send.isHidden())
        self.assertEqual(
            {dlg.public_button.text(), dlg.training_button.text(), dlg.originals_button.text()},
            {"公开统计说明", "加密训练表（推荐）", "加密上传原件"},
        )
        captions = [b.text() for b in dlg.findChildren(QPushButton)]
        self.assertFalse(any(
            term in caption
            for term in ("复制", "代提交", "私下交换", "贡献包")
            for caption in captions
        ))
        self.assertFalse(hasattr(dlg, "copy_prompt"))
        self.public_preview.assert_not_called()
        self.public_send.assert_not_called()
        with patch.object(QDesktopServices, "openUrl") as opened:
            dlg.docs.click()
            self.assertTrue(opened.call_args.args[0].toString().endswith("/blob/main/三层数据说明.md"))
            dlg.last.click()
            self.assertEqual(opened.call_args.args[0].toString(), self.public_link)

    def test_legacy_plaintext_file_link_is_not_offered(self):
        from PySide6.QtGui import QDesktopServices

        from a1risk import github
        from a1risk.github_ui import GitHubDialog
        from a1risk.store import open_store

        with open_store(self.root) as store, store.db:
            store.db.execute(
                "UPDATE preferences SET value=? WHERE name='last_github_pr'",
                (github.WEB + "/blob/main/dataset/contributions/old.json",),
            )
        dialog = GitHubDialog(None, self.root)
        self.addCleanup(dialog.reject)
        self.assertTrue(dialog.last.isHidden())
        with patch.object(QDesktopServices, "openUrl") as opened:
            dialog.open_last()
            opened.assert_not_called()

    def test_progress_speed_confirmation_and_error(self):
        from a1risk.transfer import Transfer

        dlg = self.dlg
        dlg.transfer = Transfer()
        dlg.transfer.update("上传中", 131072)
        dlg.progress.show()
        dlg.speed.show()
        parts = dlg.transfer.body(bytes(131072))
        next(parts)
        next(parts)
        dlg.show_transfer()
        self.assertEqual(dlg.progress.value(), 50)
        self.assertIn("/s", dlg.speed.text())
        self.assertIn("64.0 KB / 128.0 KB", dlg.speed.text())
        list(parts)
        dlg.show_transfer()
        self.assertIn("等待", dlg.notice.text())
        self.assertEqual(dlg.progress.value(), 99)
        dlg.finish_transfer("")
        self.assertIn("平均上传", dlg.speed.text())
        self.assertEqual(dlg.progress.value(), 100)
        dlg.transfer = Transfer()
        dlg.finish_transfer("failed")
        self.assertTrue(dlg.progress.isHidden())
        self.assertTrue(dlg.speed.isHidden())

    def test_independent_consents_links_and_repeat_backup(self):
        dlg = self.dlg
        self.login()
        dlg.training_button.click()
        self.finish()
        self.assertEqual(self.train_preview.call_args.args[1], "selected-run")
        self.assertIn(self.train_plan.summary, dlg.viewer.toPlainText())
        self.assertIn("@fixture", dlg.viewer.toPlainText())
        self.assertTrue(dlg.original_send.isHidden())
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_rights.click()
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_permission.click()
        self.assertTrue(dlg.training_send.isEnabled())
        dlg.training_send.click()
        self.finish()
        self.assertEqual(self.train_send.call_args.args[1:], ("selected-run", self.train_plan, self.identity))
        self.assertTrue(self.train_send.call_args.kwargs["consent"])
        self.assertIsNotNone(self.train_send.call_args.kwargs["progress"])
        self.assertEqual(dlg.training_link, self.training_link)
        self.assertFalse(dlg.training_last.isHidden())
        self.assertFalse(dlg.training_send.isEnabled())
        self.send.assert_not_called()
        dlg.training_rights.click()
        dlg.training_permission.click()
        self.open_preview()
        self.assertEqual(self.preview.call_args.args[1], "selected-run")
        self.assertFalse(dlg.training_rights.isChecked())
        self.assertFalse(dlg.training_permission.isChecked())
        self.assertTrue(dlg.training_send.isHidden())
        self.assertTrue(dlg.training_last.isHidden())
        self.assertTrue(dlg.last.isHidden())
        self.assertFalse(dlg.original_send.isEnabled())
        self.assertFalse(dlg.original_rights.isChecked())
        self.assertFalse(dlg.original_permission.isChecked())
        self.assertIn("@fixture", dlg.viewer.toPlainText())
        self.assertIn(self.plan.summary, dlg.viewer.toPlainText())
        self.assertNotIn(self.train_plan.summary, dlg.viewer.toPlainText())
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
        self.assertTrue(self.send.call_args.kwargs["consent"])
        self.assertIsNotNone(self.send.call_args.kwargs["progress"])
        self.assertEqual(dlg.original_link, self.original_link)
        self.assertEqual(dlg.training_link, self.training_link)
        self.assertEqual(dlg.link, self.public_link)
        self.assertFalse(dlg.original_last.isHidden())
        self.assertFalse(dlg.original_rights.isChecked())
        self.assertFalse(dlg.original_permission.isChecked())
        self.assertFalse(dlg.original_send.isEnabled())
        self.consent()
        dlg.original_send.click()
        self.finish()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.train_send.call_count, 1)
        self.public_send.assert_not_called()
        dlg.training_button.click()
        self.finish()
        self.assertTrue(dlg.original_send.isHidden())
        self.assertTrue(dlg.original_last.isHidden())
        self.assertFalse(dlg.training_last.isHidden())
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.public_button.click()
        self.assertFalse(dlg.last.isHidden())
        self.assertTrue(dlg.training_send.isHidden())
        self.assertTrue(dlg.original_send.isHidden())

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

    def test_training_scope_and_account_require_fresh_consent(self):
        dlg = self.dlg
        dlg.training_button.click()
        self.finish()
        self.assertIn("尚未登录", dlg.viewer.toPlainText())
        self.assertFalse(dlg.training_rights.isEnabled())
        self.login()
        dlg.training_rights.click()
        dlg.training_permission.click()
        self.assertTrue(dlg.training_send.isEnabled())
        dlg.scope.setCurrentIndex(dlg.scope.count() - 1)
        self.finish()
        self.assertIsNone(self.train_preview.call_args.args[1])
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_rights.click()
        dlg.training_permission.click()
        dlg.connected(("changed", 2))
        self.assertIn("@changed", dlg.viewer.toPlainText())
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.training_rights.click()
        dlg.training_permission.click()
        dlg.training_send.click()
        self.finish()
        self.assertEqual(self.train_send.call_args.args[1:], (None, self.train_plan, ("changed", 2)))
        self.assertFalse(dlg.training_last.isHidden())
        dlg.scope.setCurrentIndex(0)
        self.finish()
        self.assertTrue(dlg.training_last.isHidden())
        dlg.training_rights.click()
        dlg.training_permission.click()
        self.train_send.side_effect = ValueError("训练表已变化，请重新预览")
        dlg.training_send.click()
        self.finish()
        self.assertIn("请重新预览", dlg.notice.text())
        self.assertFalse(dlg.training_send.isEnabled())
        self.assertIsNone(dlg.training_plan)
        self.train_preview.side_effect = ValueError("没有有效盘")
        dlg.reload.click()
        self.finish()
        self.assertFalse(dlg.training_rights.isEnabled())
        self.assertFalse(dlg.training_send.isEnabled())
        self.assertEqual(dlg.viewer.toPlainText(), "")
        self.assertIn("没有有效盘", dlg.notice.text())

    def test_training_preview_progress_and_cancel(self):
        from threading import Event
        from time import monotonic
        from PySide6.QtTest import QTest

        dlg = self.dlg
        started = Event()
        interrupted = Event()

        def slow_preview(store, selected, *, progress, cancelled):
            progress(1, 3)
            started.set()
            deadline = monotonic() + 4
            while not cancelled() and monotonic() < deadline:
                interrupted.wait(0.02)
            if cancelled():
                interrupted.set()
                raise ValueError("已取消训练表预览")
            self.fail("预览未收到取消信号")

        self.train_preview.side_effect = slow_preview
        dlg.training_button.click()
        self.assertTrue(started.wait(2))
        deadline = monotonic() + 2
        while "第 1 / 3 盘" not in dlg.notice.text() and monotonic() < deadline:
            QTest.qWait(10)
        self.assertIn("第 1 / 3 盘", dlg.notice.text())
        self.assertTrue(dlg.busy)
        self.assertFalse(dlg.cancel_preview.isHidden())
        self.assertTrue(dlg.cancel_preview.isEnabled())
        self.assertFalse(dlg.originals_button.isEnabled())
        self.assertFalse(dlg.training_send.isEnabled())
        dlg.cancel_preview.click()
        self.assertFalse(dlg.cancel_preview.isEnabled())
        self.finish()
        self.assertTrue(interrupted.is_set())
        self.assertIn("已取消训练表预览", dlg.notice.text())
        self.assertIsNone(dlg.training_plan)
        self.assertTrue(dlg.cancel_preview.isHidden())
        self.assertTrue(dlg.originals_button.isEnabled())
        self.assertFalse(dlg.training_send.isEnabled())
        self.assertEqual(dlg.viewer.toPlainText(), "")
        self.train_preview.side_effect = None
        dlg.reload.click()
        self.finish()
        self.assertEqual(dlg.training_plan, self.train_plan)
        self.assertIn(self.train_plan.summary, dlg.viewer.toPlainText())
        self.assertTrue(dlg.cancel_preview.isHidden())
        dlg.originals_button.click()
        self.finish()
        self.assertTrue(dlg.cancel_preview.isHidden())
        self.assertEqual(dlg.original_plan, self.plan)
