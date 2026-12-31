import json
import unittest
from io import BytesIO
from unittest.mock import patch

from a1risk import transfer, github


class TransferTests(unittest.TestCase):
    def test_payload_size_progress_after_send_and_idle_speed(self):
        for n in [0, 1, 2, 3, 100000]:
            self.assertEqual(len(json.dumps(transfer.payload(bytes(n)))), transfer.body_size(n))
        p = transfer.Transfer()
        p.update("upload", 131072)
        with patch.object(transfer.time, "monotonic") as now:
            now.return_value = 1
            chunks = p.body(bytes(131072))
            next(chunks)
            self.assertEqual(p.snapshot()[1], 0)
            now.return_value = 1.5
            next(chunks)
            self.assertEqual(p.snapshot()[1:], (65536, 131072, 131072))
            now.return_value = 4
            self.assertEqual(p.snapshot()[3], 0)
            list(chunks)
            self.assertEqual(p.snapshot()[1], 131072)

    def test_blob_destination_and_body(self):
        p = transfer.Transfer()
        raw = bytes(150000)
        with patch.object(github, "run", return_value=b"fake"), patch.object(transfer, "build_opener") as opener:
            with self.assertRaises(ValueError):
                transfer.upload("/repos/other/a1-print-risk", raw, "tester", p)
            opener.assert_not_called()
            def receive(req, timeout):
                self.assertEqual(req.full_url, "https://api.github.com/repos/tester/a1-print-risk/git/blobs")
                body = b"".join(req.data)
                self.assertEqual(int(req.get_header("Content-length")), len(body))
                self.assertEqual(json.loads(body), transfer.payload(raw))
                self.assertEqual(p.sent, len(body))
                return BytesIO(b'{"sha":"test"}')
            opener.return_value.open.side_effect = receive
            self.assertEqual(transfer.upload("/repos/tester/a1-print-risk", raw, "tester", p), {"sha":"test"})
