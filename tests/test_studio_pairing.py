"""Isolated UI, settings and LAN fixtures. Never contact a printer or the real credential store."""
import json
import os
import tempfile
import unittest
import importlib.util

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")

from pathlib import Path
from unittest.mock import Mock, patch
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPoint, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QMenu, QTableWidget, QMainWindow
from a1risk import desktop, fleet_ui, privacy, recorder_recovery, studio_pairing as studio
from a1risk.camera_ui import Cameras
from a1risk.fleet_recorders import Recorders
from a1risk.pairing_ui import PairingForm


class PairingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, APPDATA=str(tmp)))
        self.root = tmp / "device"
        self.root.mkdir()
        self.old, self.new = "192.168.15.21", "192.168.15.22"
        self.serial = "039012345678901"
        self.source = recorder_recovery.source_id(self.serial)
        self.state = self.root / "连续采集.json"
        self.before = dict(host=self.old, source=self.source, run=7, studio_watch=False,
                           video_enabled=False, last_error="old")
        self.state.write_text(json.dumps(self.before), "utf8")
        self.conf = tmp / "BambuStudio" / "BambuStudio.conf"
        self.conf.parent.mkdir()
        self.conf.write_text(json.dumps({"user_access_code":{self.serial:"Test1234"},
                                         "access_code":{self.serial:"Fake5678"}})+"\n# footer", "utf8")
        self.cert = self.root / "打印机证书.cer"
        self.cert.write_bytes(b"fixture")
        self.info = dict(host=self.old, choices=[self.new], ca=str(self.cert), paired_lan=True,
                         cloud=False, running=False, paused=False)
        self.discover = self.enterContext(patch.object(desktop,"discover",return_value=self.info))
        self.enterContext(patch("cryptography.x509.load_der_x509_certificate")).return_value.public_bytes.return_value=b"fixture"
        self.identity = self.enterContext(patch.object(desktop,"identity",return_value=(self.serial,None)))
        self.read = self.enterContext(patch.object(desktop,"saved_code",return_value="Prev1234"))
        win32cred = Mock()
        self.enterContext(patch.dict(sys.modules, {"win32cred": win32cred}))
        self.write = win32cred.CredWrite
        self.launch = self.enterContext(patch.object(desktop,"launch"))
        self.listen = self.enterContext(patch.object(recorder_recovery,"listen", return_value=self.old))
        def connected(host, serial, code, ctx, q):
            q.put({"gcode_state":"IDLE"})
            return Mock()
        self.telemetry = self.enterContext(patch.object(desktop,"telemetry",side_effect=connected))

    def sync(self):
        return desktop.update_pairing(self.root, self.old, previous_host=self.old, studio=True)

    def test_studio_updates_only_matched_profile_after_live_report(self):
        privacy.pause(self.root)
        self.info["paused"] = True
        result = self.sync()
        self.assertEqual(result, {"host":self.new,"changed_address":True})
        self.assertEqual(self.telemetry.call_args.args[2],"Test1234")
        self.assertEqual(self.write.call_args.args[0]["TargetName"],desktop.target(self.new))
        self.assertEqual(desktop.state(self.root),dict(host=self.new,source=self.source,run=7,
                                                       studio_watch=False,video_enabled=False))
        self.assertNotIn("Test1234", self.state.read_text("utf8"))
        self.assertTrue(privacy.paused(self.root))
        self.launch.assert_not_called()

    def test_unrelated_studio_and_broadcast_identity_do_not_get_code(self):
        self.identity.return_value = ("039111111111111",None)
        with patch.object(studio,"paired_setting") as setting, self.assertRaises(ValueError):
            self.sync()
        setting.assert_not_called()
        self.read.assert_not_called()
        self.telemetry.assert_not_called()
        self.write.assert_not_called()

    def test_missing_record_in_studio_never_guesses(self):
        self.conf.write_text('{"user_access_code":{"other":"fake9999"}}', "utf8")
        with self.assertRaisesRegex(ValueError,"没有保存"):
            self.sync()
        self.read.assert_not_called()
        self.write.assert_not_called()
        self.telemetry.assert_not_called()

    def test_saved_default_and_wrong_code(self):
        self.conf.write_text(json.dumps({"access_code":{self.serial:"Fake5678"}}),"utf8")
        def refused(host, serial, code, ctx, q):
            q.put({"connection":"Not authorized"})
            return Mock()
        self.telemetry.side_effect=refused
        with self.assertRaisesRegex(ValueError, "拒绝"):
            self.sync()
        self.assertEqual(self.telemetry.call_args.args[2],"Fake5678")
        self.write.assert_not_called()
        self.assertEqual(desktop.state(self.root),self.before)

    def test_manual_address_and_masked_code(self):
        form = PairingForm(None,self.root,"Test",self.old)
        self.assertEqual(form.code.echoMode(),QLineEdit.Password)
        form.ip.setText(self.new)
        form.code.setText("NewC1234")
        QTimer.singleShot(0,form.save_btn.click)
        self.assertEqual(form.exec(),QDialog.Accepted)
        self.assertEqual(self.write.call_args.args[0]["CredentialBlob"],"NewC1234")
        self.assertEqual(desktop.state(self.root)["host"],self.new)
        self.launch.assert_not_called()

    def test_code_only_and_ip_only(self):
        desktop.update_pairing(self.root,self.old,"TESTabcd",previous_host=self.old)
        self.assertEqual(self.write.call_args.args[0]["CredentialBlob"],"TESTabcd")
        desktop.update_pairing(self.root,self.new,previous_host=self.old)
        self.read.assert_called_once_with(self.old)
        self.assertEqual(self.write.call_args.args[0]["CredentialBlob"],"Prev1234")
        self.launch.assert_not_called()

    def test_credential_failure_rolls_back_address(self):
        self.write.side_effect = OSError("unavailable")
        with self.assertRaisesRegex(ValueError, "未保存"):
            self.sync()
        self.assertEqual(desktop.state(self.root),self.before)
        self.launch.assert_not_called()

    def test_disabled_and_automatic_start(self):
        self.assertFalse(studio.enabled(self.root,self.source))
        studio.set_enabled(self.root,self.source,True)
        self.assertFalse(studio.enabled(self.root,"studio-000000000000"))
        desktop.start(self.root,self.old,"",watch=False,video=False)
        self.assertEqual(self.telemetry.call_args.args[:3],(self.new,self.serial,"Test1234"))
        args=self.launch.call_args.args[1]
        self.assertIn(self.new,args)
        self.assertNotIn("Test1234",args)
        self.assertIn("--no-video",args)
        self.assertNotIn("--studio-watch",args)
        studio.set_enabled(self.root,self.source,False)
        self.assertFalse(studio.enabled(self.root,self.source))

    def test_running_or_stale_updates_fail_closed(self):
        self.info["running"]=True
        with self.assertRaises(ValueError):
            self.sync()
        self.info["running"]=False
        with self.assertRaises(ValueError):
            desktop.update_pairing(self.root,self.new,previous_host=self.new)
        self.write.assert_not_called()
        self.telemetry.assert_not_called()

    def test_context_uses_clicked_row_not_previous_selection(self):
        window=QMainWindow()
        window.root=self.root
        window.cameras=Cameras(window)
        window.recorders=Recorders(window)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.recorders.shutdown)
        other=desktop.new_profile(self.root,self.new)
        (other/"连续采集.json").write_text(json.dumps(dict(host=self.new,source="studio-111111111111")),"utf8")
        self.info["fleet"]=[(self.root,self.old,True,"printing",12,False,"12%"),
                            (other,self.new,False,"ready",None,False,"")]
        seen=[]
        def take(menu, pos):
            actions=menu.actions()
            seen.append([a.isEnabled() for a in actions[:3]])
            return actions[1] if actions[1].isEnabled() else None
        def choose():
            dlg=self.app.activeModalWidget()
            try:
                listing=dlg.findChild(QTableWidget)
                for i in (0,1):
                    listing.customContextMenuRequested.emit(QPoint(12,listing.rowViewportPosition(i)+10))
            finally:
                dlg.reject()
        class Menu(QMenu):
            def exec(self, pos):
                return take(self, pos)
        with patch.object(fleet_ui,"QMenu",Menu),patch.object(fleet_ui,"edit_pairing",return_value=None) as edit:
            QTimer.singleShot(0,choose)
            fleet_ui.manage(window)
        self.assertEqual(seen,[[False,False,True],[True,True,True]])
        edit.assert_called_once()
        self.assertEqual(edit.call_args.args[2],other)
        self.assertTrue(edit.call_args.kwargs["sync"])
