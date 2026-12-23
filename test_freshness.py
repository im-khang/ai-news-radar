#!/usr/bin/env python3
"""Unit checks for the radar freshness rules."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.now_local = datetime(2026, 12, 19, 10, 0, tzinfo=radar.TZ)
        self.now_utc = self.now_local.astimezone(timezone.utc)

    def source(self, key):
        return next(source for source in radar.SOURCES if source["key"] == key)

    def test_product_hunt_is_exact_time(self):
        self.assertEqual(self.source("producthunt").get("freshness"), "exact")

    def test_two_day_old_product_hunt_item_is_not_fresh(self):
        source = self.source("producthunt")
        published = self.now_utc - timedelta(days=2)
        item = {"id": "test", "published": published.strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.assertFalse(radar.is_fresh_item(item, source["freshness"], self.now_local, self.now_utc))

    def test_recent_product_hunt_item_is_fresh(self):
        source = self.source("producthunt")
        published = self.now_utc - timedelta(hours=2)
        item = {"id": "test", "published": published.strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.assertTrue(radar.is_fresh_item(item, source["freshness"], self.now_local, self.now_utc))

    def test_trending_sources_stay_exempt(self):
        old = {"id": "test", "published": "2020-01-01T00:00:00Z"}
        for key in ("github-trending", "hf-models", "hf-spaces"):
            source = self.source(key)
            self.assertEqual(source.get("freshness"), "none")
            self.assertTrue(radar.is_fresh_item(old, source["freshness"], self.now_local, self.now_utc))

    def test_date_only_item_is_not_dropped_as_stale_late_in_local_day(self):
        now_local = datetime(2026, 12, 24, 9, 0, tzinfo=radar.TZ)
        now_utc = now_local.astimezone(timezone.utc)
        yesterday_date_only = {"id": "yesterday", "published": "2026-12-23T00:00:00Z"}
        self.assertFalse(radar.is_fresh_item(yesterday_date_only, "exact", now_local, now_utc))
        self.assertTrue(radar.is_fresh_item(yesterday_date_only, "date", now_local, now_utc))
        today_date_only = {"id": "today", "published": "2026-12-24T00:00:00Z"}
        self.assertTrue(radar.is_fresh_item(today_date_only, "exact", now_local, now_utc))
        self.assertTrue(radar.is_fresh_item(today_date_only, "date", now_local, now_utc))

    def test_date_only_sources_use_date_freshness(self):
        for key in (
            "anthropic", "xai", "apple-ml", "kimi-blog", "runway-news", "bfl-blog",
            "platform-release", "openai-dev-blog", "openai-dev-changelog",
            "openai-alignment", "aa-articles", "jfrog-research",
        ):
            self.assertEqual(self.source(key).get("freshness"), "date", key)
        self.assertEqual(self.source("openai").get("freshness", "exact"), "exact")


if __name__ == "__main__":
    unittest.main(verbosity=2)
