#!/usr/bin/env python3
"""Unit checks for first-run baselining and source failure isolation (no network)."""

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


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class BaselineTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "seen.json")

    def source(self, key):
        return next(source for source in radar.SOURCES if source["key"] == key)

    def state(self):
        recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "version": 1,
            "sources": {},
            "daily_counts": {},
            "last_webhook_at": recent,
        }

    def write_state(self, state):
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)

    def read_state(self):
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)

    def item(self, name):
        return {
            "id": "https://example.invalid/" + name,
            "title": "Item " + name,
            "url": "https://example.invalid/" + name,
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def run_main(self, state, results):
        self.write_state(state)
        output = io.StringIO()
        requests = []

        def fake_urlopen(request, timeout=0):
            requests.append(request)
            return FakeResponse()

        with mock.patch.dict(os.environ, {"GROK_RADAR_WEBHOOK_URL": ""}, clear=False), mock.patch.object(
            radar, "STATE_PATH", self.state_path
        ), mock.patch.object(radar, "DRY_RUN", False), mock.patch.object(
            radar, "TEST_HIT", False
        ), mock.patch.object(
            radar, "collect", return_value=results
        ), mock.patch.object(
            radar, "push_vault_lines", side_effect=lambda lines, date_str: list(lines)
        ), mock.patch.object(
            radar.urllib.request, "urlopen", side_effect=fake_urlopen
        ), contextlib.redirect_stdout(output):
            os.environ.pop("GROK_RADAR_WEBHOOK_KEY", None)
            code = radar.main()
        return code, output.getvalue(), requests

    def test_first_run_baselines_new_sources_without_hits(self):
        feed_source = self.source("hf-blog")
        news_source = self.source("techcrunch-ai")
        results = [
            (feed_source, [self.item("a1"), self.item("a2")], None),
            (news_source, [self.item("b1")], None),
        ]
        state = self.state()
        code, output, requests = self.run_main(state, results)
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("baseline recorded (no hits): hf-blog=2, techcrunch-ai=1", output)
        self.assertNotIn("hit:", output)
        self.assertIn("new items: 0", output)
        saved = self.read_state()
        self.assertIn("https://example.invalid/a1", saved["sources"]["hf-blog"]["seen"])
        self.assertIn("https://example.invalid/a2", saved["sources"]["hf-blog"]["seen"])
        self.assertEqual(saved["sources"]["hf-blog"]["baseline_seen"], saved["sources"]["hf-blog"]["seen"])
        self.assertIn("https://example.invalid/b1", saved["sources"]["techcrunch-ai"]["seen"])
        self.assertEqual(saved["last_webhook_at"], state["last_webhook_at"])
        self.assertNotIn("sent_stories", saved)

        before = self.read_state()
        code, output, requests = self.run_main(before, results)
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertNotIn("baseline recorded", output)
        self.assertNotIn("new items: 1", output)
        self.assertIn("new items: 0", output)
        self.assertNotIn("state updated:", output)
        self.assertEqual(self.read_state(), before)

    def test_source_failing_on_first_fetch_baselines_on_first_later_success(self):
        failing = self.source("nvidia-dev")
        healthy = self.source("hf-blog")
        healthy_items = [self.item("healthy")]
        state = self.state()
        code, output, requests = self.run_main(
            state,
            [(failing, [], "HTTP Error 500"), (healthy, healthy_items, None)],
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("warning: nvidia-dev failed", output)
        self.assertIn("baseline recorded (no hits): hf-blog=1", output)
        self.assertNotIn("hit:", output)
        saved = self.read_state()
        self.assertNotIn("nvidia-dev", saved["sources"])
        self.assertIn("https://example.invalid/healthy", saved["sources"]["hf-blog"]["seen"])

        later_items = [self.item("late1"), self.item("late2")]
        code, output, requests = self.run_main(
            self.read_state(),
            [(failing, later_items, None), (healthy, healthy_items, None)],
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("baseline recorded (no hits): nvidia-dev=2", output)
        self.assertNotIn("hit:", output)
        saved = self.read_state()
        self.assertIn("https://example.invalid/late1", saved["sources"]["nvidia-dev"]["seen"])
        self.assertIn("https://example.invalid/late2", saved["sources"]["nvidia-dev"]["seen"])


    def test_qwen_hf_first_run_baselines_models_without_hits(self):
        source = self.source("qwen-hf")
        items = [self.item("Qwen/Qwen4-35B-A3B-FP8"), self.item("Qwen/Qwen4-35B-A3B")]
        code, output, requests = self.run_main(self.state(), [(source, items, None)])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("baseline recorded (no hits): qwen-hf=2", output)
        self.assertNotIn("hit:", output)
        self.assertIn("new items: 0", output)
        saved = self.read_state()
        self.assertIn("https://example.invalid/Qwen/Qwen4-35B-A3B-FP8", saved["sources"]["qwen-hf"]["seen"])
        self.assertIn("https://example.invalid/Qwen/Qwen4-35B-A3B", saved["sources"]["qwen-hf"]["seen"])
        self.assertNotIn("sent_stories", saved)

    def test_qwen_hf_failed_first_fetch_baselines_on_first_later_success(self):
        source = self.source("qwen-hf")
        healthy = self.source("hf-blog")
        healthy_items = [self.item("healthy")]
        code, output, requests = self.run_main(
            self.state(),
            [(source, [], "HTTP Error 503"), (healthy, healthy_items, None)],
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("warning: qwen-hf failed", output)
        self.assertIn("baseline recorded (no hits): hf-blog=1", output)
        self.assertNotIn("hit:", output)
        saved = self.read_state()
        self.assertNotIn("qwen-hf", saved["sources"])

        later_items = [self.item("Qwen/Qwen4-35B-A3B-FP8"), self.item("Qwen/Qwen4-35B-A3B")]
        code, output, requests = self.run_main(
            self.read_state(),
            [(source, later_items, None), (healthy, healthy_items, None)],
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("baseline recorded (no hits): qwen-hf=2", output)
        self.assertNotIn("hit:", output)
        saved = self.read_state()
        self.assertIn("https://example.invalid/Qwen/Qwen4-35B-A3B-FP8", saved["sources"]["qwen-hf"]["seen"])
        self.assertIn("https://example.invalid/Qwen/Qwen4-35B-A3B", saved["sources"]["qwen-hf"]["seen"])


    def undated_item(self, name):
        return {
            "id": "https://example.invalid/undated/" + name,
            "title": "Undated item " + name,
            "url": "https://example.invalid/undated/" + name,
        }

    def test_zero_items_logs_warning_and_does_not_baseline_or_clear_seen(self):
        source = self.source("aa-articles")
        code, output, requests = self.run_main(self.state(), [(source, [], None)])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("warning: aa-articles parsed 0 items", output)
        self.assertNotIn("baseline recorded", output)
        self.assertNotIn("aa-articles", self.read_state()["sources"])

        state = self.state()
        state["sources"]["aa-articles"] = {
            "seen": {"https://artificialanalysis.ai/articles/old": "2026-12-20T00:00:00Z"},
            "baseline_seen": {"https://artificialanalysis.ai/articles/old": "2026-12-20T00:00:00Z"},
            "item_count": 1,
        }
        before = json.loads(json.dumps(state))
        code, output, requests = self.run_main(state, [(source, [], None)])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("warning: aa-articles parsed 0 items", output)
        self.assertNotIn("hit:", output)
        self.assertEqual(self.read_state(), before)

    def test_persistent_page_count_drop_skips_three_then_accepts_new_count(self):
        source = self.source("aa-articles")
        today = datetime.now(radar.TZ).strftime("%Y-%m-%d")
        old_seen = {"https://artificialanalysis.ai/articles/old%d" % index: "2026-12-20T00:00:00Z" for index in range(10)}
        state = self.state()
        state["sources"]["aa-articles"] = {
            "seen": dict(old_seen),
            "baseline_seen": dict(old_seen),
            "item_count": 10,
        }
        known_item = {
            "id": "https://artificialanalysis.ai/articles/old0",
            "title": "Known old",
            "url": "https://artificialanalysis.ai/articles/old0",
            "published": "2026-12-20T00:00:00Z",
        }
        fresh_item = {
            "id": "https://artificialanalysis.ai/articles/fresh-after-drop",
            "title": "Fresh after count drop",
            "url": "https://artificialanalysis.ai/articles/fresh-after-drop",
            "published": today + "T00:00:00Z",
        }
        stale_items = [
            {
                "id": "https://artificialanalysis.ai/articles/stale-new-%d" % index,
                "title": "Stale new %d" % index,
                "url": "https://artificialanalysis.ai/articles/stale-new-%d" % index,
                "published": "2020-01-01T00:00:00Z",
            }
            for index in range(2)
        ]
        new_items = [known_item, fresh_item] + stale_items
        self.write_state(state)
        for run_index in range(1, 4):
            code, output, requests = self.run_main(self.read_state(), [(source, new_items, None)])
            self.assertEqual(code, 0)
            self.assertEqual(requests, [])
            self.assertIn(
                "warning: aa-articles item count dropped from 10 to 4; skipped (%d/3)" % run_index,
                output,
            )
            self.assertNotIn("hit:", output)
            saved = self.read_state()
            self.assertEqual(saved["sources"]["aa-articles"]["item_count"], 10)
            self.assertEqual(saved["sources"]["aa-articles"]["low_count_runs"], run_index)
            self.assertNotIn(fresh_item["id"], saved["sources"]["aa-articles"]["seen"])

        code, output, requests = self.run_main(self.read_state(), [(source, new_items, None)])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertIn("item count dropped from 10 to 4; accepting new count after 3 low run(s)", output)
        self.assertIn("hit:", output)
        self.assertIn("Fresh after count drop", output)
        self.assertNotIn("Stale new 0", output)
        self.assertIn("stale skipped and marked seen: aa-articles=2", output)
        saved = self.read_state()
        self.assertEqual(saved["sources"]["aa-articles"]["item_count"], 4)
        self.assertEqual(saved["sources"]["aa-articles"]["low_count_runs"], 0)
        for item in new_items:
            self.assertIn(item["id"], saved["sources"]["aa-articles"]["seen"])

    def test_undated_first_seen_page_baselines_then_guards_layout_change_flood(self):
        source = {
            "key": "undated-demo",
            "name": "Undated Demo",
            "url": "https://example.invalid/undated",
            "parser": "feed",
            "kind": "lab",
            "first_seen": True,
            "page_guard": True,
        }
        state = self.state()
        old_items = [self.undated_item("one"), self.undated_item("two")]
        code, output, requests = self.run_main(state, [(source, old_items, None)])
        self.assertEqual(code, 0)
        self.assertIn("baseline recorded (no hits): undated-demo=2", output)
        saved = self.read_state()
        entry = saved["sources"]["undated-demo"]
        self.assertEqual(set(entry["seen"]), {item["id"] for item in old_items})
        self.assertEqual(entry["baseline_seen"], entry["seen"])
        self.assertEqual(entry["item_count"], 2)
        self.assertRegex(next(iter(entry["seen"].values())), r"^\d{4}-\d{2}-\d{2}T")

        new_item = self.undated_item("three")
        code, output, requests = self.run_main(self.read_state(), [(source, old_items + [new_item], None)])
        self.assertEqual(code, 0)
        self.assertIn("hit: ", output)
        self.assertIn("Undated item three", output)
        saved = self.read_state()
        self.assertIn(new_item["id"], saved["sources"]["undated-demo"]["seen"])
        self.assertEqual(saved["sources"]["undated-demo"]["item_count"], 3)

        replaced_items = [self.undated_item("new-layout-%d" % index) for index in range(4)]
        code, output, requests = self.run_main(self.read_state(), [(source, replaced_items, None)])
        self.assertEqual(code, 0)
        self.assertIn("warning: undated-demo flood guard held 4 new item(s) back from webhook (written to vault)", output)
        self.assertEqual(output.count("hit: "), 4)
        self.assertIn("webhook exclusions: 4 line(s) kept in vault only (flood_guard=4)", output)
        saved = self.read_state()
        self.assertEqual(set(saved["sources"]["undated-demo"]["seen"]) & {item["id"] for item in replaced_items}, {item["id"] for item in replaced_items})
        self.assertEqual(saved["sources"]["undated-demo"]["item_count"], 4)


class CollectIsolationTest(unittest.TestCase):
    def test_one_failing_source_does_not_fail_collect(self):
        good = {"key": "good", "name": "Good", "url": "https://good.invalid/feed", "parser": "feed", "kind": "tips"}
        bad = {"key": "bad", "name": "Bad", "url": "https://bad.invalid/feed", "parser": "feed", "kind": "tips"}
        feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><item>
<title>Good item</title><link>https://example.invalid/good</link><guid>good-1</guid>
<pubDate>Wed, 23 Dec 2026 03:00:00 GMT</pubDate></item></channel></rss>"""

        def fake_fetch(url, tries=3, timeout=30):
            if url == bad["url"]:
                raise RuntimeError("boom")
            return feed

        with mock.patch.object(radar, "SOURCES", [bad, good]), mock.patch.object(radar, "fetch", side_effect=fake_fetch):
            results = radar.collect()
        self.assertEqual([row[0]["key"] for row in results], ["bad", "good"])
        self.assertEqual(results[0][1], [])
        self.assertTrue(results[0][2])
        self.assertIsNone(results[1][2])
        self.assertEqual([item["id"] for item in results[1][1]], ["good-1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
