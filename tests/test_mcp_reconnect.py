"""Real MCP stdin/stdout stays connected across desktop restarts and catalog changes."""
import importlib.util
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("desktop tests require Qt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget
from types import SimpleNamespace
from a1risk.ai_host import Binding, Host, config, tool
from a1risk.ai_protocol import exchange


class PersistentMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.w = QWidget()
        self.w.root = self.root
        self.w.busy = self.w.exiting = False
        self.w.extensions = SimpleNamespace(entries={}, active="", opened={})
        self.w.ai = self.host = Host(self.w)
        self.addCleanup(self.finish)
        self.assertTrue(self.host.server.isListening())
        cmd = config(self.root)["mcpServers"]["a1-suite"]
        self.pipe = subprocess.Popen([cmd["command"], *cmd["args"]],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.messages = queue.Queue()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        self.send(1, "initialize")
        self.assertTrue(self.expect(1)["result"]["capabilities"]["tools"]["listChanged"])
        self.send(None, "notifications/initialized")
        self.initial = self.names(2)

    def finish(self):
        self.host.stop()
        self.w.deleteLater()
        self.app.processEvents()
        if hasattr(self, "pipe"):
            self.pipe.stdin.close()
            try:
                self.pipe.wait(4)
            except subprocess.TimeoutExpired:
                self.pipe.terminate()
                self.pipe.wait(5)
                self.fail("stdio stayed alive after EOF")
            self.reader.join(timeout=2)
            self.pipe.stdout.close()
            err = self.pipe.stderr.read()
            self.pipe.stderr.close()
            self.assertEqual(self.pipe.returncode, 0, err)

    def read(self):
        for raw in self.pipe.stdout:
            self.messages.put(json.loads(raw))

    def send(self, rid, method, **params):
        req = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid is not None:
            req["id"] = rid
        self.pipe.stdin.write(json.dumps(req).encode() + b"\n")
        self.pipe.stdin.flush()

    def expect(self, rid, allow_notice=False):
        limit = time.monotonic() + 12
        while time.monotonic() < limit:
            self.app.processEvents()
            try:
                row = self.messages.get(timeout=.01)
            except queue.Empty:
                continue
            if row.get("method") == "notifications/tools/list_changed":
                self.assertNotIn("id", row)
                if rid is None:
                    return row
                if allow_notice:
                    continue
            self.assertEqual(row.get("id"), rid, row)
            return row
        self.fail(f"No MCP reply for {rid}")

    def names(self, rid):
        self.send(rid, "tools/list")
        return {entry["name"] for entry in self.expect(rid)["result"]["tools"]}

    def test_catalog_refresh_without_another_initialize(self):
        self.assertIn("app.restart", self.initial)
        self.assertNotIn("queue.plan", self.initial)
        self.host.base["local.t"] = Binding(tool("local.t", "example"), lambda *_: {})
        self.host.catalog_changed()
        self.expect(None)
        self.assertEqual(self.initial | {"local.t"}, self.names(3))
        self.host.base.pop("local.t")
        self.host.catalog_changed()
        self.expect(None)
        self.assertEqual(self.initial, self.names(4))

    def test_disconnect_before_request_reconnects_without_replaying_write(self):
        count = []
        self.host.base["local.once"] = Binding(tool("local.once", "once", "write"),
                                              lambda *_: count.append(1) or {"status": "ok"})
        self.host.stop()
        self.send(3, "tools/call", name="local.once")
        QTimer.singleShot(300, self.host.start)
        reply = self.expect(3, allow_notice=True)
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(count, [1])
        self.assertIsNone(self.pipe.poll())

    def test_outcome_unknown_after_writing_is_never_retried(self):
        from PySide6.QtNetwork import QLocalSocket
        sock = MagicMock()
        sock.waitForConnected.return_value = True
        sock.waitForReadyRead.return_value = False
        sock.bytesAvailable.return_value = 0
        sock.state.return_value = QLocalSocket.UnconnectedState
        with patch("PySide6.QtNetwork.QLocalSocket", return_value=sock) as cls:
            cls.UnconnectedState = QLocalSocket.UnconnectedState
            result = exchange(self.root, {"name": "local.once"}, reconnect=1)
        self.assertEqual(result["error"], "outcome_unknown")
        sock.connectToServer.assert_called_once()
        sock.write.assert_called_once()

    def test_user_disables_then_reenables_ai(self):
        self.host.stop()
        self.host.disabled.touch()
        self.expect(None)
        self.assertFalse(self.names(3))
        self.host.disabled.unlink()
        self.host.start()
        self.expect(None)
        self.assertEqual(self.initial, self.names(4))
