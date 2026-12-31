"""Offline tests for the built-in GUI registry and both transports."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
import importlib.util

if importlib.util.find_spec("PySide6") is None:
    raise unittest.SkipTest("install the desktop extra for native UI tests")


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from unittest.mock import Mock, patch

from a1risk.ai_host import Binding, Host, config, tool
from a1risk.ai_protocol import route, validate


class Fixture(QWidget):
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.busy = self.exiting = False
        self.extensions = SimpleNamespace(entries={}, active="", opened={})

    def restore(self):
        pass


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.w = Fixture(Path(self.tmp.name))
        self.h = Host(self.w)
        self.assertTrue(self.h.server.isListening())

    def tearDown(self):
        if self.h.dialog is not None:
            self.h.dialog.close()
        self.h.stop()
        QThreadPool.globalInstance().waitForDone()
        self.w.deleteLater()
        self.app.processEvents()
        self.tmp.cleanup()

    def wait(self, check):
        deadline = time.monotonic() + 15
        while not check():
            self.app.processEvents()
            time.sleep(.005)
            self.assertLess(time.monotonic(), deadline)

    def client(self, *lines, mode="--ai"):
        command = config(self.w.root)["mcpServers"]["a1-suite"]
        with subprocess.Popen([command["command"], *command["args"][:-1], mode],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            p.stdin.write(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
            p.stdin.close()
            self.wait(lambda: p.poll() is not None)
            self.assertEqual(p.returncode, 0, p.stderr.read())
            return [json.loads(line) for line in p.stdout]

    def test_restricted_environment(self):
        from a1risk.ai_protocol import endpoint
        env = os.environ.copy()
        for key in ("USER", "USERNAME", "LOGNAME", "LNAME"):
            env.pop(key, None)
        script = "import sys; from a1risk.ai_protocol import endpoint; print(endpoint(sys.argv[1]))"
        result = subprocess.check_output([sys.executable, "-c", script, str(self.w.root)],
                                         cwd=Path(__file__).resolve().parents[1], env=env)
        self.assertEqual(result.decode().strip(), endpoint(self.w.root))

    def test_switch_does_not_redirect_queued_records_or_the_endpoint(self):
        from unittest.mock import patch
        from a1risk.ai_protocol import endpoint
        from a1risk.contributions import init
        from a1risk.store import open_store

        original = self.w.root
        with open_store(original) as store:
            init(store)
        other = original / "多机" / "A1-192.168.2.22"
        other.mkdir(parents=True)
        with patch("a1risk.ai_host.QThreadPool") as pool:
            job = self.h.dispatch({"name": "records.summary"})
            worker = pool.globalInstance.return_value.start.call_args.args[0]
        self.w.root = other
        worker.run()
        self.wait(lambda: self.h.jobs[job["request_id"]][1]["status"] != "running")
        self.assertEqual(self.h.jobs[job["request_id"]][1]["status"], "completed")
        self.assertFalse((other / "index.sqlite3").exists())
        self.h.stop()
        self.h.start()
        self.assertEqual(self.h.server.serverName(), endpoint(original))
        self.w.switching_printer = original
        self.assertEqual(self.h.dispatch({"name": "records.summary"})["error"], "printer_switch_in_progress")

    def test_cli(self):
        data = self.client({"name": "app.status"}, {"name": "records.issues"},
                           {"name": "collector.stop", "arguments": {"approved": True}})
        self.assertGreater(data[0]["tool_count"], 50)
        self.assertIn("issues", data[1])
        self.assertEqual(data[2]["error"], "invalid_arguments")

    def test_mcp(self):
        base = {"jsonrpc": "2.0"}
        a, b, c = self.client(dict(base, id=1, method="initialize", params={"protocolVersion":"2025-03-26"}),
                              dict(base, method="notifications/initialized"),
                              dict(base, id=2, method="tools/call", params={"name": "app.status"}),
                              dict(base, id=3, method="tools/call", params={"name": "unknown"}), mode="--mcp")
        self.assertEqual(a["result"]["protocolVersion"], "2025-03-26")
        self.assertFalse(b["result"]["isError"])
        self.assertTrue(c["result"]["isError"])
        entries = route(dict(base, id=4, method="tools/list"), self.h.dispatch)["result"]["tools"]
        self.assertTrue(all(t["inputSchema"]["type"] == "object" for t in entries))

    def test_camera_open_is_one_direct_call_without_a_host_prompt(self):
        binding = self.h.base["camera.open"]
        self.assertEqual(binding.spec["mode"], "write")
        self.assertFalse(binding.public()["annotations"]["readOnlyHint"])
        self.assertNotIn("需本机人工批准", binding.public()["description"])
        calls = []
        args = {"queue_device_id": "studio-123456abcdef"}
        binding.handler = lambda w, n, a: calls.append((w, n, a)) or {"preview_open": True}
        self.assertEqual(self.h.dispatch({"name": "camera.open", "arguments": args}), {"preview_open": True})
        self.assertEqual(calls, [(self.w, "camera.open", args)])
        self.assertIsNone(QApplication.activeModalWidget())
        self.assertEqual(self.h.jobs, {})

    def test_legacy_confirm_executes_once_without_ui(self):
        calls = []
        spec = tool("example", "本地操作", "confirm", enabled={"type": "boolean"})
        b = Binding(spec, lambda w, n, args: calls.append(args) or {"applied": True})
        self.h.base["example"] = b
        self.assertTrue(b.public()["annotations"]["destructiveHint"])
        self.assertNotIn("人工批准", b.public()["description"])
        with patch.object(self.w, "restore") as restore, patch.object(QDialog, "open") as show:
            self.assertEqual(self.h.dispatch({"name": "example", "arguments": {"enabled": "true"}})["error"],
                             "invalid_arguments")
            self.assertFalse(self.h.jobs)
            req = self.h.dispatch({"name": "example", "arguments": {"enabled": True}})
            self.assertEqual(req["status"], "running")
            key = req["request_id"]
            status = {"name": "app.request_status", "arguments": {"request_id": key}}
            self.wait(lambda: self.h.dispatch(status)["status"] == "completed")
            for _ in range(3):
                self.assertEqual(self.h.dispatch(status)["result"], {"applied": True})
            self.assertEqual(calls, [{"enabled": True}])
            show.assert_not_called()
            restore.assert_not_called()
            self.assertFalse(self.w.isVisible())
            self.h.jobs[key] = (time.monotonic()-610, self.h.jobs[key][1])
            self.h.expire()
            self.assertEqual(self.h.dispatch(status)["error"], "unknown_request")

    def wait_result(self, request):
        key = request["request_id"]
        self.wait(lambda: self.h.jobs[key][1]["status"] != "running")
        return self.h.dispatch({"name": "app.request_status", "arguments": {"request_id": key}})

    def test_modal_editor_is_not_a_background_approval_gate(self):
        from PySide6.QtWidgets import QLineEdit
        from a1risk import ai_devices

        editor = QDialog(self.w)
        field = QLineEdit("未保存的项目名", editor)
        editor.setModal(True)
        editor.show()
        self.addCleanup(editor.reject)
        self.app.processEvents()
        self.assertIs(QApplication.activeModalWidget(), editor)
        self.w.recorders = Mock(pending={}, editing=set())
        self.w.cameras = SimpleNamespace(windows={})
        self.w.refresh = Mock()
        self.w.recorders.request.side_effect = lambda path, **_: self.w.recorders.pending.update({path: object()})
        with (patch.object(ai_devices.desktop, "discover", return_value={"running": False, "cloud": True}),
              patch("a1risk.portable.confirm", side_effect=AssertionError("background prompt"))):
            start = self.wait_result(self.h.dispatch({"name": "collector.start"}))
            self.assertTrue(start["result"]["submitted"])
            self.w.recorders.request.assert_called_once_with(self.w.root, resume=False)
            self.w.recorders.pending.clear()
            stop = self.wait_result(self.h.dispatch({"name": "collector.stop"}))
            self.assertTrue(stop["result"]["stop_requested"])
            self.assertTrue(ai_devices.fleet_recorders.stopped(self.w.root))
            self.assertEqual(self.h.dispatch({"name": "bambu.open_account"}), {"error": "dialog_busy"})
            editor.device_settings_path = self.w.root
            busy = self.wait_result(self.h.dispatch({"name": "collector.start"}))
            self.assertEqual(busy["status"], "failed")
            self.w.recorders.request.assert_called_once()
            self.assertIs(QApplication.activeModalWidget(), editor)
            self.assertEqual(field.text(), "未保存的项目名")

    def test_queued_account_removal_does_not_follow_a_device_switch(self):
        from a1risk import ai_devices

        root = self.w.root
        with patch.object(ai_devices, "remove_local_session") as remove:
            request = self.h.dispatch({"name": "bambu.remove_local_session"})
            self.w.root = root / "other"
            result = self.wait_result(request)
            self.assertEqual(result["result"], {"error": "device_changed"})
            remove.assert_not_called()
        self.w.root = root

    def test_studio_sync_pins_target_releases_lock_and_never_waits_for_a_dialog(self):
        from a1risk import ai_devices

        self.w.recorders = Mock(pending={}, editing=set())
        self.w.refresh = Mock()
        root = self.w.root
        rec = {"running": False, "cloud": False, "paired_lan": True, "host": "192.168.71.1"}
        with (patch.object(ai_devices, "edit_pairing") as form,
              patch.object(ai_devices.desktop, "discover", return_value=rec),
              patch.object(ai_devices.desktop, "update_pairing",
                           side_effect=[ValueError("配对未通过。"), {"host": "192.168.71.2"}]) as sync):
            for expected in ("failed", "completed"):
                self.w.root = root
                req = self.h.dispatch({"name": "devices.sync_studio_pairing"})
                self.assertEqual(req["status"], "running")
                self.assertIn(root, self.w.recorders.editing)
                duplicate = self.h.dispatch({"name": "devices.sync_studio_pairing"})
                self.assertEqual(self.h.jobs[duplicate["request_id"]][1]["status"], "failed")
                self.w.root = root / "other"
                receipt = self.wait_result(req)
                self.assertFalse(self.w.recorders.editing)
                self.assertEqual(receipt["status"], expected)
                if expected == "failed":
                    self.assertEqual(receipt["result"]["message"], "配对未通过。")
                else:
                    self.assertEqual(receipt["result"]["address"], "192.168.71.2")
            self.w.root = root
            self.assertEqual(sync.call_count, 2)
            self.assertTrue(all(call.args[0] == root for call in sync.call_args_list))
            self.w.recorders.reset.assert_called_once_with(root)
            form.assert_not_called()

    def test_direct_worker_receipt_over_local_transport(self):
        calls = []
        b = Binding(dict(tool("example.background", "本地操作", "confirm"), worker=True),
                    lambda *_: calls.append(1) or {"applied": True})
        self.h.base[b.spec["name"]] = b
        with patch.object(self.w, "restore") as restore, patch.object(QDialog, "open") as show:
            req, = self.client({"name": b.spec["name"]})
            self.assertEqual(req["status"], "running")
            key = req["request_id"]
            self.wait(lambda: self.h.jobs[key][1]["status"] == "completed")
            self.assertTrue(self.h.jobs[key][1]["result"]["applied"])
            self.assertEqual(calls, [1])
            show.assert_not_called()
            restore.assert_not_called()

    def test_direct_cancel_on_endpoint_shutdown(self):
        calls = []
        self.h.base["example"] = Binding(tool("example", "操作", "confirm"), lambda *_: calls.append(1))
        self.assertEqual(self.h.dispatch({"name": "example"})["status"], "running")
        self.h.stop()
        self.app.processEvents()
        self.assertFalse(calls)
        self.assertFalse(self.h.jobs)

    def test_plugin_lifetime(self):
        ext = self.w.extensions
        meta = {"api": 2, "name": "Example"}
        ext.entries["test"] = (meta, True, "first")
        module = SimpleNamespace(ai_tools=lambda key: [tool("sample.read", "查"), tool("sample.do", "改", "confirm")],
                                 ai_call=lambda page, name, args: {"ok": True})
        package = SimpleNamespace(digest="first", sources={"__init__":"def ai_tools"}, module=lambda: module)
        ext.registry = SimpleNamespace(read=lambda _: (package, True))
        ext.opened["test"] = object()
        ext.launch = lambda *a, **kw: kw["background"]
        self.assertTrue(self.h.dispatch({"name": "sample.read"})["ok"])
        key = self.h.dispatch({"name": "sample.do"})["request_id"]
        package.digest = "replaced"
        self.wait(lambda: self.h.jobs[key][1]["status"] == "failed")
        self.assertEqual(self.h.jobs[key][1]["result"]["error"], "plugin_changed")
        ext.entries["test"] = (meta, False, "first")
        self.assertEqual(self.h.dispatch({"name": "sample.read"})["error"], "unknown_tool")

    def test_controls(self):
        self.h.show()
        self.h.dialog.search.setText("采集")
        self.assertGreater(self.h.dialog.listing.count(), 0)
        self.h.dialog.toggle(False)
        self.assertFalse(self.h.server.isListening())
        self.assertTrue(self.h.disabled.exists())
        self.h.dialog.toggle(True)
        self.assertTrue(self.h.server.isListening())

    def test_schema(self):
        schema = {"anyOf": [{"type": "array", "items": {"type": "integer", "minimum": 1}}, {"type": "null"}]}
        validate([1], schema)
        validate(None, schema)
        for value in ([True], [0], {"bad": True}, "abc"):
            self.assertRaises(ValueError, validate, value, schema)
