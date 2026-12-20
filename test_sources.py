#!/usr/bin/env python3
"""Unit checks for the AI-builder blog sources (no network)."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402

NEW_SOURCES = [
    ("tej", "Tejas Kumar", "https://tej.as/rss.xml", "tips"),
    ("thursdai", "ThursdAI", "https://sub.thursdai.news/feed", "roundup"),
    ("nobsai", "No BS AI", "https://www.nobsai.news/feed", "tips"),
    ("cocoindex", "CocoIndex", "https://cocoindex.io/blogs/rss.xml", "tips"),
    ("tereza", "Tereza Tizkova", "https://www.terezatizkova.com/feed.xml", "tips"),
    ("raw", "RAW Works", "https://raw.works/index.xml", "tips"),
    ("agenticcoding", "Agentic Coding", "https://agenticcoding.substack.com/feed", "tips"),
]


class SourcesTest(unittest.TestCase):
    def setUp(self):
        self.now_local = datetime(2026, 12, 19, 10, 0, tzinfo=radar.TZ)
        self.now_utc = self.now_local.astimezone(timezone.utc)

    def source(self, key):
        return next(source for source in radar.SOURCES if source["key"] == key)

    def test_new_sources_are_appended_after_github_blog(self):
        keys = [source["key"] for source in radar.SOURCES]
        self.assertEqual(keys[-len(NEW_SOURCES):], [row[0] for row in NEW_SOURCES])
        self.assertEqual(keys[keys.index("github-blog") + 1:], [row[0] for row in NEW_SOURCES])

    def test_new_sources_have_exact_fields(self):
        for key, name, url, kind in NEW_SOURCES:
            source = self.source(key)
            self.assertEqual(source["name"], name)
            self.assertEqual(source["url"], url)
            self.assertEqual(source["parser"], "feed")
            self.assertEqual(source["kind"], kind)

    def test_six_tips_and_thursdai_roundup(self):
        kinds = [self.source(key)["kind"] for key, _name, _url, _kind in NEW_SOURCES]
        self.assertEqual(kinds.count("tips"), 6)
        self.assertEqual(self.source("thursdai")["kind"], "roundup")

    def test_new_sources_use_default_exact_freshness_without_cap(self):
        old = {"id": "old", "published": (self.now_utc - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        recent = {"id": "recent", "published": (self.now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        for key, _name, _url, _kind in NEW_SOURCES:
            source = self.source(key)
            self.assertEqual(source.get("freshness", "exact"), "exact")
            self.assertNotIn("daily_cap", source)
            self.assertNotIn("newest_n", source)
            self.assertFalse(source.get("ai_filter"))
            self.assertFalse(radar.is_fresh_item(old, source.get("freshness", "exact"), self.now_local, self.now_utc))
            self.assertTrue(radar.is_fresh_item(recent, source.get("freshness", "exact"), self.now_local, self.now_utc))

    def test_duplicate_guid_yields_one_item_and_new_issue_yields_another(self):
        feed = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item><title>Issue 1</title><link>https://example.invalid/issues/1</link><guid>https://example.invalid/issues/1</guid><pubDate>Sat, 19 Dec 2026 03:00:00 GMT</pubDate></item>
<item><title>Issue 1 duplicate</title><link>https://example.invalid/issues/1?ref=feed</link><guid>https://example.invalid/issues/1</guid><pubDate>Sat, 19 Dec 2026 03:00:00 GMT</pubDate></item>
<item><title>Issue 2</title><link>https://example.invalid/issues/2</link><guid>https://example.invalid/issues/2</guid><pubDate>Sat, 19 Dec 2026 05:00:00 GMT</pubDate></item>
</channel></rss>"""
        source = self.source("thursdai")
        parse_source = dict(source, url="https://example.invalid/feed")
        items = radar.parse_source(parse_source, feed)
        ids = [item["id"] for item in items]
        self.assertEqual(ids, ["https://example.invalid/issues/1", "https://example.invalid/issues/2"])
        seen = {ids[0]: items[0]["published"]}
        new_ids = [item["id"] for item in items if item["id"] not in seen]
        self.assertEqual(new_ids, ["https://example.invalid/issues/2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
