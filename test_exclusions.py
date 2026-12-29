#!/usr/bin/env python3
"""Unit checks for webhook exclusions: roundup items and empty prereleases (no network)."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_samples")


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class WebhookExclusionsMainTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "seen.json")
        self.sources = {
            key: next(source for source in radar.SOURCES if source["key"] == key)
            for key in ("smol", "openai", "codex", "kimi-blog", "openai-alignment", "anthropic-research")
        }

    def item(self, item_id, title, url, **extra):
        item = {
            "id": item_id,
            "title": title,
            "url": url,
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        item.update(extra)
        return item

    def read_state(self):
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)

    def run_main(self, state, results, pushed_lines):
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        output = io.StringIO()
        requests = []

        def fake_urlopen(request, timeout=0):
            requests.append(request)
            return FakeResponse()

        def fake_push(lines, date_str):
            pushed_lines.extend(lines)
            return list(lines)

        with mock.patch.dict(
            os.environ, {"GROK_RADAR_WEBHOOK_URL": "https://example.invalid/orca-hook"}, clear=False
        ), mock.patch.object(radar, "STATE_PATH", self.state_path), mock.patch.object(
            radar, "DRY_RUN", False
        ), mock.patch.object(radar, "TEST_HIT", False), mock.patch.object(
            radar, "collect", return_value=results
        ), mock.patch.object(
            radar, "push_vault_lines", side_effect=fake_push
        ), mock.patch.object(
            radar.urllib.request, "urlopen", side_effect=fake_urlopen
        ), contextlib.redirect_stdout(output):
            os.environ.pop("GROK_RADAR_WEBHOOK_KEY", None)
            code = radar.main()
        return code, output.getvalue(), requests

    def state(self, last_webhook_at=None, keys=("smol", "openai", "codex")):
        recent = last_webhook_at or radar.utc_stamp(datetime.now(timezone.utc) - timedelta(minutes=10))
        return {
            "version": 1,
            "last_webhook_at": recent,
            "sources": {key: {"seen": {"old-" + key: "2020-01-01T00:00:00Z"}} for key in keys},
            "daily_counts": {},
        }

    def test_roundup_items_written_to_vault_but_not_webhook(self):
        roundup_item = self.item(
            "https://news.smol.ai/issues/26-12-23-test/",
            "smol.ai daily roundup",
            "https://news.smol.ai/issues/26-12-23-test/",
        )
        pushed = []
        code, output, requests = self.run_main(
            self.state(), [(self.sources["smol"], [roundup_item], None)], pushed
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(pushed), 1)
        self.assertIn("smol.ai daily roundup", pushed[0])
        self.assertEqual(requests, [])
        self.assertIn("webhook exclusions: 1 line(s) kept in vault only (roundup=1)", output)
        saved = self.read_state()
        self.assertIn(roundup_item["id"], saved["sources"]["smol"]["seen"])

    def test_mixed_roundup_and_normal_item_sends_only_normal_line(self):
        roundup_item = self.item(
            "https://news.smol.ai/issues/26-12-23-mixed/",
            "smol.ai daily roundup",
            "https://news.smol.ai/issues/26-12-23-mixed/",
        )
        normal_item = self.item(
            "https://openai.com/index/normal-news/",
            "OpenAI ships a new normal news item",
            "https://openai.com/index/normal-news/",
        )
        pushed = []
        code, output, requests = self.run_main(
            self.state(),
            [
                (self.sources["smol"], [roundup_item], None),
                (self.sources["openai"], [normal_item], None),
            ],
            pushed,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(pushed), 2)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode())
        self.assertEqual(len(payload["lines"]), 1)
        self.assertIn("OpenAI ships a new normal news item", payload["lines"][0])
        self.assertIn("webhook exclusions: 1 line(s) kept in vault only (roundup=1)", output)

    def test_empty_prerelease_excluded_but_real_prerelease_and_stable_wake(self):
        source = self.sources["codex"]
        with open(os.path.join(SAMPLES, "codex_releases.atom"), "rb") as handle:
            items = radar.parse_source(source, handle.read())
        self.assertEqual(len(items), 3)
        pushed = []
        # Exercise the real freshness check at the time of the fixed Atom sample.
        sample_now = datetime(2026, 12, 23, 5, 1, tzinfo=timezone.utc)
        state = self.state(last_webhook_at=radar.utc_stamp(sample_now - timedelta(minutes=10)))
        with mock.patch.object(radar, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = sample_now.astimezone
            code, output, requests = self.run_main(state, [(source, items, None)], pushed)
        self.assertEqual(code, 0)
        self.assertEqual(len(pushed), 3)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode())
        self.assertEqual(len(payload["lines"]), 2)
        joined = "\n".join(payload["lines"])
        self.assertNotIn("0.181.0-alpha.9", joined)
        self.assertIn("0.181.0-alpha.8", joined)
        self.assertIn("0.180.0", joined)
        self.assertIn("webhook exclusions: 1 line(s) kept in vault only (empty_prerelease=1)", output)

    def dated_item(self, item_id, title, date_str=None):
        stamp = date_str or (datetime.now(radar.TZ).strftime("%Y-%m-%d") + "T00:00:00Z")
        return self.item(item_id, title, "https://example.invalid/" + item_id, published=stamp)

    def test_dated_launch_day_posts_reach_file_and_webhook(self):
        today_stamp = datetime.now(radar.TZ).strftime("%Y-%m-%d") + "T00:00:00Z"
        for source_key, total_count, new_count in (("kimi-blog", 11, 4), ("openai-alignment", 9, 6)):
            with self.subTest(source=source_key, new_count=new_count):
                source = self.sources[source_key]
                known_count = total_count - new_count
                known_items = [
                    self.dated_item("known-%s-%d" % (source_key, index), "Known post %d" % index, "2026-12-01T00:00:00Z")
                    for index in range(known_count)
                ]
                fresh_items = [
                    self.dated_item("launch-%s-%d" % (source_key, index), "Launch day post %d" % index, today_stamp)
                    for index in range(new_count)
                ]
                state = self.state()
                state["sources"][source_key] = {
                    "seen": {item["id"]: item["published"] for item in known_items},
                    "baseline_seen": {item["id"]: item["published"] for item in known_items},
                    "item_count": total_count,
                }
                pushed = []
                code, output, requests = self.run_main(
                    state,
                    [(source, known_items + fresh_items, None)],
                    pushed,
                )
                self.assertEqual(code, 0)
                self.assertNotIn("flood guard", output)
                self.assertEqual(len(pushed), new_count)
                self.assertEqual(len(requests), 1)
                payload = json.loads(requests[0].data.decode())
                self.assertEqual(len(payload["lines"]), new_count)
                for index in range(new_count):
                    self.assertTrue(any("Launch day post %d" % index in line for line in payload["lines"]))
                    self.assertTrue(any("Launch day post %d" % index in line for line in pushed))

    def test_all_new_ids_are_written_to_vault_but_held_from_webhook(self):
        now_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        today_stamp = datetime.now(radar.TZ).strftime("%Y-%m-%d") + "T00:00:00Z"
        cases = [
            ("kimi-blog", today_stamp, "new layout page post"),
            ("anthropic-research", now_stamp, "new layout sitemap URL"),
        ]
        for source_key, published, prefix in cases:
            with self.subTest(source=source_key):
                source = self.sources[source_key]
                old_items = [
                    {"id": "old-%s-%d" % (source_key, index), "title": "Old %d" % index, "url": "https://old.example.invalid/%d" % index, "published": "2026-12-01T00:00:00Z"}
                    for index in range(3)
                ]
                new_items = [
                    {"id": "new-%s-%d" % (source_key, index), "title": "%s %d" % (prefix, index), "url": "https://new.example.invalid/%s/%d" % (source_key, index), "published": published}
                    for index in range(3)
                ]
                state = self.state()
                state["sources"][source_key] = {
                    "seen": {item["id"]: item["published"] for item in old_items},
                    "baseline_seen": {item["id"]: item["published"] for item in old_items},
                    "item_count": 3,
                }
                pushed = []
                code, output, requests = self.run_main(state, [(source, new_items, None)], pushed)
                self.assertEqual(code, 0)
                self.assertEqual(requests, [])
                self.assertEqual(len(pushed), 3)
                for item in new_items:
                    self.assertTrue(any(item["title"] in line for line in pushed))
                self.assertIn("warning: %s flood guard held 3 new item(s) back from webhook (written to vault)" % source_key, output)
                self.assertIn("webhook exclusions: 3 line(s) kept in vault only (flood_guard=3)", output)
                saved = self.read_state()
                for item in new_items:
                    self.assertIn(item["id"], saved["sources"][source_key]["seen"])

    def test_undated_first_seen_flood_is_written_to_vault_but_not_webhook(self):
        source = {
            "key": "undated-demo",
            "name": "Undated Demo",
            "url": "https://example.invalid/undated",
            "parser": "feed",
            "kind": "lab",
            "first_seen": True,
            "page_guard": True,
        }
        known_items = [
            {"id": "undated-known-%d" % index, "title": "Known undated %d" % index, "url": "https://example.invalid/undated/known-%d" % index}
            for index in range(3)
        ]
        new_items = [
            {"id": "undated-new-%d" % index, "title": "New undated %d" % index, "url": "https://example.invalid/undated/new-%d" % index}
            for index in range(6)
        ]
        state = self.state()
        state["sources"]["undated-demo"] = {
            "seen": {item["id"]: "2026-12-20T00:00:00Z" for item in known_items},
            "baseline_seen": {item["id"]: "2026-12-20T00:00:00Z" for item in known_items},
            "item_count": 9,
        }
        pushed = []
        code, output, requests = self.run_main(state, [(source, known_items + new_items, None)], pushed)
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertEqual(len(pushed), 6)
        self.assertIn("warning: undated-demo flood guard held 6 new item(s) back from webhook (written to vault)", output)
        saved = self.read_state()
        for item in new_items:
            self.assertIn(item["id"], saved["sources"]["undated-demo"]["seen"])

    def test_only_excluded_lines_make_no_normal_call_and_heartbeat_still_works(self):
        roundup_item = self.item(
            "https://news.smol.ai/issues/26-12-23-heartbeat/",
            "smol.ai daily roundup",
            "https://news.smol.ai/issues/26-12-23-heartbeat/",
        )
        pushed = []
        code, output, requests = self.run_main(
            self.state(), [(self.sources["smol"], [roundup_item], None)], pushed
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertEqual(len(pushed), 1)

        old = radar.utc_stamp(datetime.now(timezone.utc) - timedelta(hours=2))
        pushed = []
        code, output, requests = self.run_main(
            self.state(last_webhook_at=old),
            [(self.sources["smol"], [roundup_item], None)],
            pushed,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode())
        self.assertEqual(payload["lines"], [])
        self.assertTrue(payload["heartbeat"])
        self.assertIn("heartbeat webhook: HTTP 200", output)
        self.assertEqual(len(pushed), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
