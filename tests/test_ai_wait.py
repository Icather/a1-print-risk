"""Contract checks for bounded CLI/MCP polling. No GUI, devices or desktop server."""
import json
import unittest
from unittest.mock import Mock, patch

from a1risk.ai_protocol import route


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("a1risk.ai_protocol.time.sleep", return_value=None))

    def test_single_dispatch_then_operation(self):
        op = {"status": "accepted", "operation_id": "run1"}
        ok = {**op, "status": "completed", "result": [{"status": "accepted"}]}
        send = Mock(side_effect=[op, {**op, "status": "running"}, ok])
        call = {"name": "queue.dispatch", "arguments": {"job_ids": ["abc"]}}
        self.assertEqual(route({**call, "wait_ms": 2000}, send, False), ok)
        ask = {"name": "queue.operation", "arguments": {"operation_id": "run1"}}
        self.assertEqual([a.args[0] for a in send.call_args_list], [call, ask, ask])

    def test_wait_does_not_consume_confirmation(self):
        for state in ("confirmation_required", "cancelled", "failed", "not_found"):
            send = Mock(return_value={"request_id": "a", "status": state})
            reply = route({"name": "queue.pair", "wait_ms": 5000}, send, False)
            self.assertEqual(reply["status"], state)
            send.assert_called_once_with({"name": "queue.pair"})

    def test_poll_offline_keeps_original_ticket(self):
        send = Mock(side_effect=[{"request_id": "a", "status": "running"}, {"error": "desktop_offline"}])
        reply = route({"name": "app.upgrade", "wait_ms": 2500}, send, False)
        self.assertEqual(reply["request_id"], "a")
        self.assertIn("poll_error", reply)
        self.assertEqual(send.call_args.args[0], {"name": "app.request_status", "arguments": {"request_id": "a"}})

    def test_deadline_never_refreshes_initial_call(self):
        pending = {"status": "accepted", "operation_id": "123"}
        send = Mock(return_value=pending)
        self.assertEqual(route({"name": "orders.submit", "wait_ms": 5}, send, False), pending)
        send.assert_called_once_with({"name": "orders.submit"})

    def test_bad_wait_rejected_before_write(self):
        send = Mock()
        for bad in (True, -1, 30001, 1.2, "10", None):
            reply = route({"name": "queue.direct_print", "wait_ms": bad}, send, False)
            self.assertIn("error", reply)
        send.assert_not_called()

    def test_catalog_is_reduced_only_when_requested(self):
        entries = [{"name": k, "inputSchema": {"properties": {}}}
                   for k in ("queue.preflight", "queue.dispatch", "camera.status")]
        send = Mock(return_value={"tools": entries})
        result = route({"method":"tools/list", "params":{"prefix":"queue.", "names_only":True}}, send, False)
        self.assertEqual(result["tools"], ["queue.preflight", "queue.dispatch"])
        tools = route({"jsonrpc":"2.0","id":1,"method":"tools/list"}, send)["result"]["tools"]
        self.assertIn("wait_ms", tools[0]["inputSchema"]["properties"])
        self.assertNotIn("wait_ms", tools[1]["inputSchema"]["properties"])
        self.assertEqual(entries[0]["inputSchema"]["properties"], {})

    def test_mcp_wait_for_frame(self):
        end = {"preview_open": True, "stream_state": "live", "frame_ready": True}
        send = Mock(side_effect=[{"preview_open": True, "stream_state": "connecting"}, end])
        params = {"name":"camera.status", "arguments":{"device_id":"p", "wait_ms":1000}}
        reply = route({"jsonrpc":"2.0","id":2,"method":"tools/call","params":params}, send)
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), end)
        self.assertEqual([a.args[0] for a in send.call_args_list],
                         [{"name":"camera.status", "arguments":{"device_id":"p"}}] * 2)
        self.assertEqual(params["arguments"]["wait_ms"], 1000)

    def test_mcp_scoped_refresh_only_once(self):
        send = Mock(side_effect=[{"status":"running", "operation_id":"t"},
                                 {"status":"completed","operation_id":"t","result":{"jobs":[]}}])
        params = {"name":"queue.preflight", "arguments":{"device_ids":["p"], "refresh":True, "wait_ms":1000}}
        reply = route({"jsonrpc":"2.0","id":3,"method":"tools/call","params":params}, send)
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual([a.args[0]["name"] for a in send.call_args_list], ["queue.preflight", "queue.operation"])
