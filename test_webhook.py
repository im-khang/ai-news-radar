#!/usr/bin/env python3
"""Unit checks for webhook request headers (no network, dummy URL/key only)."""

import contextlib
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class WebhookTest(unittest.TestCase):
    def setUp(self):
        self.lines = ["- 10:00 +07 | radar test | Forced test hit | https://example.invalid/x | published 2026-12-19T03:00:00Z | kind lab"]
        self.path = "00-inbox/bots/daily/2026-12-19-radar.md"

    def call(self, url, key=None, side_effect=None, heartbeat=False):
        env = {"GROK_RADAR_WEBHOOK_URL": url}
        if key is not None:
            env["GROK_RADAR_WEBHOOK_KEY"] = key
        out = io.StringIO()
        captured = []

        def fake_urlopen(request, timeout=0):
            captured.append(request)
            if side_effect:
                raise side_effect
            return FakeResponse()

        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            radar.urllib.request, "urlopen", side_effect=fake_urlopen
        ), contextlib.redirect_stdout(out):
            if key is None:
                os.environ.pop("GROK_RADAR_WEBHOOK_KEY", None)
            if heartbeat:
                radar.post_webhook(self.path, [], heartbeat=True)
            else:
                radar.post_webhook(self.path, self.lines)
        return out.getvalue().strip(), captured

    def test_empty_key_sends_no_authorization_header(self):
        output, requests = self.call("https://example.invalid/orca-hook")
        self.assertEqual(output, "webhook: HTTP 200")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(requests[0].get_header("Authorization"))
        self.assertEqual(json.loads(requests[0].data.decode()), {"radar_file": self.path, "lines": self.lines})

    def test_set_key_still_sends_bearer_header(self):
        output, requests = self.call("https://example.invalid/grok-hook", "dummy-key-for-test")
        self.assertEqual(output, "webhook: HTTP 200")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer dummy-key-for-test")

    def test_missing_url_skips_call(self):
        output, requests = self.call("", "dummy-key-for-test")
        self.assertEqual(output, "webhook not configured")
        self.assertEqual(requests, [])

    def test_http_error_logs_status_only(self):
        error = urllib.error.HTTPError("https://example.invalid/orca-hook", 400, "Bad Request", {}, None)
        output, requests = self.call("https://example.invalid/orca-hook", None, side_effect=error)
        self.assertEqual(output, "webhook: HTTP 400")
        self.assertNotIn("Bad Request", output)
        self.assertNotIn("example.invalid", output)
        self.assertEqual(len(requests), 1)

    def test_heartbeat_payload_without_key(self):
        output, requests = self.call("https://example.invalid/orca-hook", heartbeat=True)
        self.assertEqual(output, "heartbeat webhook: HTTP 200")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(requests[0].get_header("Authorization"))
        self.assertEqual(
            json.loads(requests[0].data.decode()),
            {"radar_file": self.path, "lines": [], "heartbeat": True},
        )

    def test_heartbeat_with_key_sends_bearer_header(self):
        output, requests = self.call("https://example.invalid/grok-hook", "dummy-key-for-test", heartbeat=True)
        self.assertEqual(output, "heartbeat webhook: HTTP 200")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer dummy-key-for-test")
        self.assertEqual(
            json.loads(requests[0].data.decode()),
            {"radar_file": self.path, "lines": [], "heartbeat": True},
        )

    def test_heartbeat_missing_url_skips_call(self):
        output, requests = self.call("", "dummy-key-for-test", heartbeat=True)
        self.assertEqual(output, "webhook not configured")
        self.assertEqual(requests, [])

    def test_heartbeat_http_error_logs_status_only(self):
        error = urllib.error.HTTPError("https://example.invalid/orca-hook", 400, "Bad Request", {}, None)
        output, requests = self.call("https://example.invalid/orca-hook", None, side_effect=error, heartbeat=True)
        self.assertEqual(output, "heartbeat webhook: HTTP 400")
        self.assertNotIn("Bad Request", output)
        self.assertNotIn("example.invalid", output)
        self.assertEqual(len(requests), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
