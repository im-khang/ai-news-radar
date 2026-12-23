#!/usr/bin/env python3
"""Unit checks for the radar-hit heartbeat (no network, dummy URL/key only)."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class HeartbeatDueTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

    def test_missing_or_invalid_is_due(self):
        self.assertTrue(radar.heartbeat_due(None, self.now))
        self.assertTrue(radar.heartbeat_due("", self.now))
        self.assertTrue(radar.heartbeat_due("not-a-timestamp", self.now))
        self.assertTrue(radar.heartbeat_due(12345, self.now))
        self.assertTrue(radar.heartbeat_due("2026-12-20 11:00:00", self.now))

    def test_59_minutes_is_not_due(self):
        self.assertFalse(radar.heartbeat_due("2026-12-20T11:01:00Z", self.now))

    def test_future_or_skewed_timestamp_defers(self):
        self.assertFalse(radar.heartbeat_due("2026-12-20T12:10:00Z", self.now))
        self.assertFalse(radar.heartbeat_due("2026-12-21T00:00:00Z", self.now))

    def test_60_minutes_or_older_is_due(self):
        self.assertTrue(radar.heartbeat_due("2026-12-20T11:00:00Z", self.now))
        self.assertTrue(radar.heartbeat_due("2026-12-20T10:00:00Z", self.now))

    def test_five_minute_ticks_over_24h_yield_at_most_24_heartbeats(self):
        state = {}
        start = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
        calls = []
        for tick in range(24 * 12):
            now = start + timedelta(minutes=5 * tick)
            if radar.heartbeat_due(state.get(radar.LAST_WEBHOOK_KEY), now):
                calls.append(now)
                state[radar.LAST_WEBHOOK_KEY] = radar.utc_stamp(now)
        self.assertLessEqual(len(calls), 24)
        self.assertTrue(calls)
        for previous, following in zip(calls, calls[1:]):
            self.assertGreaterEqual((following - previous).total_seconds(), 3600)


class HeartbeatStateTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "seen.json")
        self.source = next(source for source in radar.SOURCES if source["key"] == "simon")
        self.old_item = {
            "id": "https://example.invalid/old",
            "title": "Old item",
            "url": "https://example.invalid/old",
            "published": "2020-01-01T00:00:00Z",
        }
        self.path = "00-inbox/bots/daily/%s-radar.md" % datetime.now(radar.TZ).strftime("%Y-%m-%d")

    def new_item(self):
        published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "id": "https://example.invalid/fresh",
            "title": "Fresh item",
            "url": "https://example.invalid/fresh",
            "published": published,
        }

    def write_state(self, state):
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)

    def read_state(self):
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)

    def state_text(self):
        with open(self.state_path, encoding="utf-8") as handle:
            return handle.read()

    def base_state(self, seen=None, last_webhook_at=None):
        state = {
            "version": 1,
            "sources": {"simon": {"seen": dict(seen or {})}},
            "daily_counts": {},
        }
        if last_webhook_at is not None:
            state[radar.LAST_WEBHOOK_KEY] = last_webhook_at
        return state

    def run_main(self, state, items, url="https://example.invalid/orca-hook", error=None, dry_run=False):
        self.write_state(state)
        output = io.StringIO()
        requests = []

        def fake_urlopen(request, timeout=0):
            requests.append(request)
            if error is not None:
                raise error
            return FakeResponse()

        env = {"GROK_RADAR_WEBHOOK_URL": url}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            radar, "STATE_PATH", self.state_path
        ), mock.patch.object(radar, "DRY_RUN", dry_run), mock.patch.object(
            radar, "TEST_HIT", False
        ), mock.patch.object(
            radar, "collect", return_value=[(self.source, items, None)]
        ), mock.patch.object(
            radar, "push_vault_lines", side_effect=lambda lines, date_str: list(lines)
        ), mock.patch.object(
            radar.urllib.request, "urlopen", side_effect=fake_urlopen
        ), contextlib.redirect_stdout(output):
            os.environ.pop("GROK_RADAR_WEBHOOK_KEY", None)
            code = radar.main()
        return code, output.getvalue(), requests

    def test_load_save_state_round_trips_last_webhook_at(self):
        state = self.base_state(last_webhook_at="2026-12-20T11:00:00Z")
        with mock.patch.object(radar, "STATE_PATH", self.state_path):
            radar.save_state(state)
            loaded = radar.load_state()
        self.assertEqual(loaded.get(radar.LAST_WEBHOOK_KEY), "2026-12-20T11:00:00Z")
        self.assertEqual(loaded["sources"], state["sources"])
        self.assertEqual(loaded["daily_counts"], state["daily_counts"])

    def test_normal_call_updates_clock_and_suppresses_same_run_heartbeat(self):
        state = self.base_state(seen={}, last_webhook_at="2026-01-01T00:00:00Z")
        code, output, requests = self.run_main(state, [self.new_item()])
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode())
        self.assertEqual(set(payload.keys()), {"radar_file", "lines"})
        self.assertNotIn("heartbeat", payload)
        self.assertEqual(len(payload["lines"]), 1)
        self.assertIn("webhook: HTTP 200", output)
        self.assertNotIn("heartbeat", output)
        saved = self.read_state()
        self.assertNotEqual(saved.get(radar.LAST_WEBHOOK_KEY), "2026-01-01T00:00:00Z")
        self.assertIsNotNone(radar.parse_utc_stamp(saved.get(radar.LAST_WEBHOOK_KEY)))
        self.assertIn("https://example.invalid/fresh", saved["sources"]["simon"]["seen"])

    def test_failed_normal_attempt_still_updates_clock_and_suppresses_heartbeat(self):
        state = self.base_state(seen={}, last_webhook_at="2026-01-01T00:00:00Z")
        error = urllib.error.HTTPError("https://example.invalid/orca-hook", 500, "Server Error", {}, None)
        code, output, requests = self.run_main(state, [self.new_item()], error=error)
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        self.assertIn("webhook: HTTP 500", output)
        self.assertNotIn("heartbeat", output)
        saved = self.read_state()
        self.assertNotEqual(saved.get(radar.LAST_WEBHOOK_KEY), "2026-01-01T00:00:00Z")
        self.assertIsNotNone(radar.parse_utc_stamp(saved.get(radar.LAST_WEBHOOK_KEY)))
        self.assertNotIn(radar.SENT_STORIES_KEY, saved)

    def test_heartbeat_sends_when_no_new_items_and_state_has_no_timestamp(self):
        state = self.base_state(seen={self.old_item["id"]: self.old_item["published"]})
        code, output, requests = self.run_main(state, [self.old_item])
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            json.loads(requests[0].data.decode()),
            {"radar_file": self.path, "lines": [], "heartbeat": True},
        )
        self.assertIn("heartbeat webhook: HTTP 200", output)
        self.assertIn("state updated:", output)
        saved = self.read_state()
        self.assertIsNotNone(radar.parse_utc_stamp(saved.get(radar.LAST_WEBHOOK_KEY)))

    def test_failed_heartbeat_attempt_still_updates_clock(self):
        state = self.base_state(seen={self.old_item["id"]: self.old_item["published"]})
        error = urllib.error.HTTPError("https://example.invalid/orca-hook", 503, "Unavailable", {}, None)
        code, output, requests = self.run_main(state, [self.old_item], error=error)
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        self.assertIn("heartbeat webhook: HTTP 503", output)
        self.assertNotIn("Unavailable", output)
        saved = self.read_state()
        self.assertIsNotNone(radar.parse_utc_stamp(saved.get(radar.LAST_WEBHOOK_KEY)))

    def test_recent_timestamp_makes_no_call_and_writes_no_state(self):
        recent = radar.utc_stamp(datetime.now(timezone.utc) - timedelta(minutes=30))
        state = self.base_state(
            seen={self.old_item["id"]: self.old_item["published"]},
            last_webhook_at=recent,
        )
        self.write_state(state)
        before = self.state_text()
        code, output, requests = self.run_main(state, [self.old_item])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertNotIn("webhook", output)
        self.assertEqual(self.state_text(), before)

    def test_missing_url_makes_no_call_and_writes_no_state(self):
        state = self.base_state(seen={self.old_item["id"]: self.old_item["published"]})
        self.write_state(state)
        before = self.state_text()
        code, output, requests = self.run_main(state, [self.old_item], url="")
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("webhook not configured", output)
        self.assertNotIn(radar.LAST_WEBHOOK_KEY, self.read_state())
        self.assertEqual(self.state_text(), before)

    def test_dry_run_makes_no_call_and_writes_no_state(self):
        state = self.base_state(seen={self.old_item["id"]: self.old_item["published"]})
        self.write_state(state)
        before = self.state_text()
        code, output, requests = self.run_main(state, [self.old_item], dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("[dry-run] heartbeat webhook due (not sent)", output)
        self.assertEqual(self.state_text(), before)

    def test_dry_run_post_webhook_makes_no_call(self):
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"GROK_RADAR_WEBHOOK_URL": "https://example.invalid/hook"}, clear=False), mock.patch.object(
            radar, "DRY_RUN", True
        ), mock.patch.object(radar.urllib.request, "urlopen") as urlopen, contextlib.redirect_stdout(output):
            self.assertFalse(radar.post_webhook(self.path, [], heartbeat=True))
        self.assertEqual(urlopen.call_count, 0)
        self.assertEqual(output.getvalue().strip(), "[dry-run] would send heartbeat webhook")


if __name__ == "__main__":
    unittest.main(verbosity=2)
