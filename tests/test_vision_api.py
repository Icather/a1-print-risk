import io
import json
import unittest
from unittest.mock import patch

from a1risk.vision import Ollama


def response(data):
    return io.BytesIO(json.dumps(data).encode())


class VisionAPITests(unittest.TestCase):
    def test_uses_pinned_model_digest_and_validates_structured_image_response(self):
        with patch("a1risk.vision.build_opener") as opener:
            call = opener.return_value.open
            call.side_effect = [
                response({"models": [{"name": "fixture:latest", "digest": "abc"}]}),
                response({"message": {"content": '{"state":"intact","reason":"sample"}'}}),
                response({"message": {"content": '{"state":"unexpected","reason":"sample"}'}}),
            ]
            detector = Ollama("fixture")
            self.assertIn("@abc/", detector.method)
            self.assertEqual(detector.classify(b"image")["state"], "intact")
            request = call.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
            self.assertEqual(json.loads(request.data)["messages"][0]["images"], ["aW1hZ2U="])
            with self.assertRaises(ValueError):
                detector.classify(b"image")
