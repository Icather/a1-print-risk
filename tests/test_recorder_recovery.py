import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from a1risk import desktop, privacy, recorder_recovery as recovery


class RecorderRecoveryTests(unittest.TestCase):
    def test_interrupted_job_is_never_in_progress(self):
        from a1risk.contributions import candidate
        self.assertEqual(candidate({"state": "interrupted"}), (None, "终态缺失"))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "连续采集.json"
        self.serial = "039123456789012"
        self.old, self.new = "192.168.1.17", "192.168.1.18"
        self.live = dict(host=self.old, source=recovery.source_id(self.serial), stage="printing", run=17)
        self.path.write_text(json.dumps(self.live), encoding="utf8")

    def test_stale_error_and_private_logs_are_not_shown(self):
        log = self.root / "采集服务.log"
        log.write_bytes(b"private info\nsqlite3.OperationalError: database or disk is full\n")
        self.assertIn("磁盘已满", recovery.stopped_reason(self.root, {}))
        self.assertNotIn("private", recovery.stopped_reason(self.root, {}))
        os.utime(log, (1000, 1000))
        self.assertNotIn("磁盘已满", recovery.stopped_reason(self.root, {}))
        self.assertIn("已关闭", recovery.stopped_reason(self.root, dict(paused=True)))

    def test_address_hint_matches_only_own_broadcast(self):
        packet = b"Bambu Lab\r\nUSN: " + self.serial.encode()
        self.assertTrue(recovery.matches(packet, self.live["source"]))
        self.assertFalse(recovery.matches(packet, recovery.source_id("other")))
        with patch.object(recovery.socket, "socket") as sock:
            sock.return_value.__enter__.return_value.recvfrom.side_effect = [
                (b"Bambu Lab", ("192.168.1.2", 1)), (packet, (self.new, 1))]
            self.assertEqual(desktop.find_address(self.root), self.new)
            self.assertEqual(desktop.state(self.root), self.live)

    def test_full_retry_and_privacy_stop(self):
        full = sqlite3.OperationalError("full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        with patch.object(recovery.time, "sleep") as sleep:
            work = Mock(side_effect=[full, 42])
            self.assertEqual(recovery.retry_storage(self.root, work, privacy.STOP), 42)
            self.assertEqual(sleep.call_count, 30)
            with self.assertRaises(sqlite3.OperationalError):
                recovery.retry_storage(self.root, Mock(side_effect=sqlite3.OperationalError("other")), privacy.STOP)
            sleep.side_effect = lambda _: privacy.pause(self.root)
            work = Mock(side_effect=full)
            recovery.retry_storage(self.root, work, privacy.SPOOL)
            work.assert_called_once()

    def test_existing_worker_does_not_get_stopped(self):
        with patch.object(recovery, "worker_locked", return_value=True), patch.object(desktop.subprocess, "Popen") as spawn:
            with self.assertRaises(ValueError):
                desktop.launch(self.root, [])
            spawn.assert_not_called()
            self.assertFalse((self.root / privacy.STOP).exists())

    @unittest.skipUnless(os.name == "nt", "Windows credential store")
    def test_rebind_requires_device_identity_and_live_report(self):
        import win32cred

        cert = self.root / "cert"
        cert.write_bytes(b"fixture")
        info = dict(running=False, cloud=False, paused=False, paired_lan=True, ca=str(cert))
        self.enterContext(patch.object(desktop, "discover", return_value=info))
        self.enterContext(patch("cryptography.x509.load_der_x509_certificate")).return_value.public_bytes.return_value = b"ca"
        identify = self.enterContext(patch.object(desktop, "identity", return_value=("other", None)))
        saved = self.enterContext(patch.object(desktop, "saved_code", return_value="testonly"))
        write = self.enterContext(patch.object(win32cred, "CredWrite"))
        launch = self.enterContext(patch.object(desktop, "launch"))
        telemetry = self.enterContext(patch.object(desktop, "telemetry"))
        with self.assertRaises(ValueError):
            desktop.start(self.root, self.new, "")
        with self.assertRaises(ValueError):
            desktop.start(self.root, self.new, "", previous_host=self.old)
        saved.assert_not_called()
        telemetry.assert_not_called()
        identify.return_value = self.serial, None
        telemetry.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            desktop.start(self.root, self.new, "", previous_host=self.old)
        write.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(desktop.state(self.root), self.live)
        def connected(host, serial, password, ctx, q):
            q.put(dict(gcode_state="RUNNING"))
            return Mock()
        telemetry.side_effect = connected
        desktop.start(self.root, self.new, "", previous_host=self.old, video=False)
        self.assertEqual(desktop.state(self.root), dict(self.live, host=self.new))
        self.assertEqual(write.call_args.args[0]["TargetName"], desktop.target(self.new))
        self.assertIn("--no-video", launch.call_args.args[1])
        self.assertNotIn("testonly", launch.call_args.args[1])
