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

EXPANDED_SOURCES = [
    ("opencode", "OpenCode releases", "https://github.com/sst/opencode/releases.atom", "lab", False, False),
    ("gemini-cli", "Gemini CLI releases", "https://github.com/google-gemini/gemini-cli/releases.atom", "lab", False, False),
    ("ollama", "Ollama releases", "https://github.com/ollama/ollama/releases.atom", "repo", False, False),
    ("vllm", "vLLM releases", "https://github.com/vllm-project/vllm/releases.atom", "repo", False, False),
    ("cursor", "Cursor changelog", "https://cursor.com/changelog/rss.xml", "lab", False, False),
    ("vercel", "Vercel changelog", "https://vercel.com/atom", "tips", True, False),
    ("hf-blog", "Hugging Face blog", "https://huggingface.co/blog/feed.xml", "tips", False, False),
    ("google-research", "Google Research blog", "https://research.google/blog/rss/", "lab", False, False),
    ("ms-research", "Microsoft Research blog", "https://www.microsoft.com/en-us/research/feed/", "lab", True, False),
    ("nvidia-blog", "NVIDIA blog", "https://blogs.nvidia.com/feed/", "tips", True, False),
    ("nvidia-dev", "NVIDIA Developer blog", "https://developer.nvidia.com/blog/feed", "tips", True, False),
    ("aws-ml", "AWS Machine Learning blog", "https://aws.amazon.com/blogs/machine-learning/feed/", "tips", False, False),
    ("cloudflare-ai", "Cloudflare AI blog", "https://blog.cloudflare.com/tag/ai/rss/", "tips", False, False),
    ("techcrunch-ai", "TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/", "tips", False, True),
    ("verge-ai", "The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "tips", False, True),
    ("ars-ai", "Ars Technica AI", "https://arstechnica.com/ai/feed/", "tips", False, True),
    ("the-decoder", "The Decoder", "https://the-decoder.com/feed/", "tips", False, True),
    ("marktechpost", "MarkTechPost", "https://www.marktechpost.com/feed/", "tips", False, True),
    ("latent-space", "Latent Space", "https://www.latent.space/feed", "tips", False, False),
    ("interconnects", "Interconnects", "https://www.interconnects.ai/feed", "tips", False, False),
    ("dailydose", "DailyDose of DS", "https://blog.dailydoseofds.com/feed", "tips", False, False),
    ("hn-show", "Hacker News Show AI", "https://hnrss.org/show?q=AI&points=30", "tips", False, False),
    ("deepseek-hf", "DeepSeek on Hugging Face", "https://huggingface.co/api/models?author=deepseek-ai&sort=createdAt&direction=-1&limit=50", "model", False, False),
    ("qwen-hf", "Qwen on Hugging Face", "https://huggingface.co/api/models?author=Qwen&sort=createdAt&direction=-1&limit=50", "model", False, False),
]


class SourcesTest(unittest.TestCase):
    def setUp(self):
        self.now_local = datetime(2026, 12, 19, 10, 0, tzinfo=radar.TZ)
        self.now_utc = self.now_local.astimezone(timezone.utc)

    def source(self, key):
        return next(source for source in radar.SOURCES if source["key"] == key)

    def test_new_sources_are_appended_after_github_blog(self):
        keys = [source["key"] for source in radar.SOURCES]
        start = keys.index("github-blog") + 1
        self.assertEqual(keys[start:start + len(NEW_SOURCES)], [row[0] for row in NEW_SOURCES])
        self.assertEqual(len(keys), 49)

    def test_new_sources_have_exact_fields(self):
        for key, name, url, kind in NEW_SOURCES:
            source = self.source(key)
            self.assertEqual(source["name"], name)
            self.assertEqual(source["url"], url)
            self.assertEqual(source["parser"], "feed")
            self.assertEqual(source["kind"], kind)

    def test_expanded_sources_have_exact_config_and_no_daily_cap(self):
        keys = [source["key"] for source in radar.SOURCES]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(keys[-len(EXPANDED_SOURCES):], [row[0] for row in EXPANDED_SOURCES])
        for key, name, url, kind, ai_filter, story_dedupe in EXPANDED_SOURCES:
            source = self.source(key)
            self.assertEqual(source["name"], name)
            self.assertEqual(source["url"], url)
            self.assertEqual(source["kind"], kind)
            self.assertIn(source["kind"], radar.KINDS)
            self.assertNotEqual(source["kind"], "roundup")
            self.assertEqual(source["parser"], "hf_models" if key in ("deepseek-hf", "qwen-hf") else "feed")
            self.assertEqual(bool(source.get("ai_filter")), ai_filter)
            self.assertEqual(bool(source.get("story_dedupe")), story_dedupe)
            self.assertEqual(source.get("freshness", "exact"), "exact")
            self.assertNotIn("daily_cap", source)

    def test_existing_caps_and_roundup_sources_unchanged(self):
        self.assertEqual(self.source("github-trending")["daily_cap"], 10)
        self.assertEqual(self.source("hn")["story_dedupe"], True)
        for key in ("simon", "smol", "github-blog", "thursdai"):
            self.assertNotIn("daily_cap", self.source(key))
        self.assertEqual(self.source("smol")["kind"], "roundup")
        self.assertEqual(self.source("thursdai")["kind"], "roundup")

    def test_story_dedupe_only_on_aggregator_and_news_outlets(self):
        flagged = {source["key"] for source in radar.SOURCES if source.get("story_dedupe")}
        self.assertEqual(flagged, {"hn", "techcrunch-ai", "verge-ai", "ars-ai", "the-decoder", "marktechpost"})

    def test_ai_filter_drops_non_ai_items_only_for_filtered_sources(self):
        feed = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item><title>New AI agent model released</title><link>https://example.invalid/ai</link><guid>ai-1</guid><pubDate>Wed, 23 Dec 2026 03:00:00 GMT</pubDate><description>Machine learning tools for teams.</description></item>
<item><title>Quarterly office update</title><link>https://example.invalid/office</link><guid>office-1</guid><pubDate>Wed, 23 Dec 2026 04:00:00 GMT</pubDate><description>Teams moved floors this week.</description></item>
</channel></rss>"""
        for key in ("vercel", "ms-research", "nvidia-blog", "nvidia-dev"):
            source = dict(self.source(key), url="https://example.invalid/feed")
            items = radar.parse_source(source, feed)
            self.assertEqual([item["id"] for item in items], ["ai-1"], key)
        unfiltered = dict(self.source("hf-blog"), url="https://example.invalid/feed")
        self.assertEqual([item["id"] for item in radar.parse_source(unfiltered, feed)], ["ai-1", "office-1"])

    def test_deepseek_hf_source_parses_models_and_dates(self):
        payload = b"""[{"id":"deepseek-ai/DeepSeek-Test","createdAt":"2026-12-22T10:00:00.000Z","likes":1}]"""
        source = self.source("deepseek-hf")
        items = radar.parse_source(source, payload)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["published"], "2026-12-22T10:00:00Z")
        self.assertEqual(items[0]["url"], "https://huggingface.co/deepseek-ai/DeepSeek-Test")
        self.assertEqual(items[0]["id"], items[0]["url"])
        self.assertEqual(items[0]["title"], "deepseek-ai/DeepSeek-Test")

    def test_hf_org_model_sources_query_newest_first(self):
        import urllib.parse

        for key, author in (("deepseek-hf", "deepseek-ai"), ("qwen-hf", "Qwen")):
            source = self.source(key)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(source["url"]).query)
            self.assertEqual(query.get("author"), [author], key)
            self.assertEqual(query.get("sort"), ["createdAt"], key)
            self.assertEqual(query.get("direction"), ["-1"], key)
            self.assertEqual(query.get("limit"), ["50"], key)
            self.assertEqual(source["parser"], "hf_models")
            self.assertEqual(source["kind"], "model")
            self.assertEqual(source["top_n"], 50)
            self.assertEqual(source.get("freshness", "exact"), "exact")
            self.assertNotIn("daily_cap", source)
            self.assertFalse(source.get("story_dedupe"))

    def test_qwen_hf_source_parses_models_newest_first(self):
        payload = b"""[
          {"id":"Qwen/Qwen4-35B-A3B-FP8","createdAt":"2026-12-03T02:46:44.000Z","likes":10},
          {"id":"Qwen/Qwen-Image-2.1-Turbo","createdAt":"2026-10-09T04:50:01.000Z","likes":5}
        ]"""
        source = self.source("qwen-hf")
        items = radar.parse_source(source, payload)
        self.assertEqual([item["title"] for item in items], ["Qwen/Qwen4-35B-A3B-FP8", "Qwen/Qwen-Image-2.1-Turbo"])
        self.assertEqual([item["published"] for item in items], ["2026-12-03T02:46:44Z", "2026-10-09T04:50:01Z"])
        self.assertEqual(items[0]["url"], "https://huggingface.co/Qwen/Qwen4-35B-A3B-FP8")
        self.assertEqual(items[0]["id"], items[0]["url"])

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
