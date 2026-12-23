#!/usr/bin/env python3
"""Unit checks for conservative cross-outlet story dedupe (no network)."""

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


class StorySignatureTest(unittest.TestCase):
    def test_url_normalization_strips_tracking_fragment_and_trailing_slash(self):
        first = "HTTPS://www.Example.com/news/story/?utm_source=rss&utm_medium=feed&id=7#top"
        second = "https://example.com/news/story?id=7"
        self.assertEqual(radar.normalize_story_url(first), "https://example.com/news/story?id=7")
        self.assertEqual(radar.normalize_story_url(first), radar.normalize_story_url(second))
        self.assertNotEqual(
            radar.normalize_story_url("https://example.com/news/story?id=7"),
            radar.normalize_story_url("https://example.com/news/story?id=8"),
        )
        for bad in ("", "mailto:test@example.invalid", "not a url"):
            self.assertEqual(radar.normalize_story_url(bad), "")

    def test_title_normalization_and_version_names_never_merge(self):
        self.assertEqual(
            radar.normalize_story_title("  OpenAI ships GPT-5.2, finally! "),
            "openai ships gpt 5 2 finally",
        )
        v12 = {
            "title": "OpenAI releases Model v1.2 for enterprise teams",
            "url": "https://example.invalid/model-v1-2",
        }
        v13 = {
            "title": "OpenAI releases Model v1.3 for enterprise teams",
            "url": "https://example.invalid/model-v1-3",
        }
        self.assertTrue(radar.story_signatures(v12))
        self.assertTrue(radar.story_signatures(v13))
        self.assertFalse(set(radar.story_signatures(v12)) & set(radar.story_signatures(v13)))
        gemini30 = {"title": "Google ships Gemini 3.0 Pro today", "url": "https://example.invalid/g30"}
        gemini31 = {"title": "Google ships Gemini 3.1 Pro today", "url": "https://example.invalid/g31"}
        self.assertFalse(set(radar.story_signatures(gemini30)) & set(radar.story_signatures(gemini31)))

    def test_short_titles_have_no_title_signature(self):
        item = {"title": "OpenAI news", "url": "https://example.invalid/x"}
        self.assertEqual(radar.story_signatures(item), ["u:https://example.invalid/x"])

    def test_prune_drops_old_invalid_and_keeps_recent_entries(self):
        now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
        stories = {
            "keep_recent": radar.utc_stamp(now - timedelta(hours=23)),
            "keep_edge": radar.utc_stamp(now - timedelta(hours=24)),
            "drop_old": radar.utc_stamp(now - timedelta(hours=24, seconds=1)),
            "drop_invalid": "not-a-timestamp",
            "keep_future": radar.utc_stamp(now + timedelta(minutes=5)),
        }
        pruned = radar.prune_sent_stories(stories, now)
        self.assertEqual(set(pruned), {"keep_recent", "keep_edge", "keep_future"})
        self.assertEqual(radar.prune_sent_stories(None, now), {})
        self.assertEqual(radar.prune_sent_stories([], now), {})

    def test_filter_dedupes_only_flagged_repeats_and_protects_official_lines(self):
        official = {"key": "lab", "name": "Official Lab", "kind": "lab"}
        news = {"key": "news", "name": "News", "kind": "tips", "story_dedupe": True}
        other_news = {"key": "other", "name": "Other News", "kind": "tips", "story_dedupe": True}
        stamp = "2026-12-23T08:00:00Z"

        old_sent_item = {
            "title": "Old story sent yesterday about models",
            "url": "https://example.invalid/old-story",
        }
        old_sent_official = {
            "title": "Official thing sent yesterday about models",
            "url": "https://example.invalid/official-old",
        }
        sent_stories = {signature: stamp for signature in radar.story_signatures(old_sent_item)}
        sent_stories.update({signature: stamp for signature in radar.story_signatures(old_sent_official)})

        entries = [
            (
                "official-line",
                official,
                {"title": "Official lab launches Model X with new video tools", "url": "https://official.example/model-x"},
            ),
            (
                "news-url-repeat",
                news,
                {"title": "Different headline for the launch", "url": "https://www.official.example/model-x/?utm_source=feed"},
            ),
            (
                "news-title-repeat",
                news,
                {"title": "Official lab launches Model X with new video tools", "url": "https://news.example/other"},
            ),
            (
                "news-unique",
                news,
                {"title": "A completely different story about chips today", "url": "https://news.example/chips"},
            ),
            (
                "news-batch-repeat",
                other_news,
                {"title": "A completely different story about chips today", "url": "https://other.example/chips-copy"},
            ),
            (
                "official-old-repeat",
                official,
                old_sent_official,
            ),
            (
                "news-old-repeat",
                news,
                old_sent_item,
            ),
            (
                "news-new-version",
                news,
                {"title": "OpenAI releases Model v1.3 for enterprise teams", "url": "https://news.example/v1-3"},
            ),
        ]
        sent_stories.update(
            {
                signature: stamp
                for signature in radar.story_signatures(
                    {
                        "title": "OpenAI releases Model v1.2 for enterprise teams",
                        "url": "https://news.example/v1-2",
                    }
                )
            }
        )
        lines = [name for name, _source, _item in entries]
        line_items = {name: (source, item) for name, source, item in entries}
        kept, dropped = radar.filter_webhook_lines(lines, line_items, sent_stories)
        self.assertEqual(dropped, 4)
        self.assertEqual(
            kept,
            ["official-line", "news-unique", "official-old-repeat", "news-new-version"],
        )


class StoryDedupeMainTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "seen.json")
        self.sources = {
            key: next(source for source in radar.SOURCES if source["key"] == key)
            for key in ("openai", "techcrunch-ai", "the-decoder")
        }

    def item(self, item_id, title, url):
        return {
            "id": item_id,
            "title": title,
            "url": url,
            "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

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

    def test_repeat_kept_in_vault_but_dropped_from_webhook_across_runs(self):
        recent = radar.utc_stamp(datetime.now(timezone.utc) - timedelta(minutes=10))
        state = {
            "version": 1,
            "last_webhook_at": recent,
            "sources": {
                "openai": {"seen": {"old-openai": "2020-01-01T00:00:00Z"}},
                "techcrunch-ai": {"seen": {"old-tc": "2020-01-01T00:00:00Z"}},
                "the-decoder": {"seen": {"old-dec": "2020-01-01T00:00:00Z"}},
            },
            "daily_counts": {},
        }
        title = "OpenAI launches NewModel with video tools"
        official_item = self.item("official-1", title, "https://openai.com/index/newmodel/")
        tc_repeat = self.item("tc-repeat", title, "https://techcrunch.com/2026/12/23/newmodel/?utm_source=feed")
        tc_other = self.item(
            "tc-other",
            "AI chip startup raises new funding round today",
            "https://techcrunch.com/2026/12/23/chips/",
        )
        pushed = []
        code, output, requests = self.run_main(
            state,
            [
                (self.sources["openai"], [official_item], None),
                (self.sources["techcrunch-ai"], [tc_repeat, tc_other], None),
            ],
            pushed,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(pushed), 3)
        self.assertIn("story dedupe: 1 repeat(s) kept in vault, skipped webhook", output)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode())
        self.assertEqual(len(payload["lines"]), 2)
        self.assertTrue(any("openai.com/index/newmodel" in line for line in payload["lines"]))
        self.assertTrue(any("AI chip startup" in line for line in payload["lines"]))
        self.assertFalse(any("techcrunch.com/2026/12/23/newmodel" in line for line in payload["lines"]))
        saved = self.read_state()
        self.assertIn("tc-repeat", saved["sources"]["techcrunch-ai"]["seen"])
        self.assertIn("u:https://openai.com/index/newmodel", saved["sent_stories"])
        self.assertIn("t:" + radar.normalize_story_title(title), saved["sent_stories"])
        self.assertIsNotNone(radar.parse_utc_stamp(saved["last_webhook_at"]))

        decoder_repeat = self.item(
            "dec-repeat",
            title,
            "https://the-decoder.com/openai-newmodel/",
        )
        pushed = []
        code, output, requests_second = self.run_main(
            saved,
            [
                (self.sources["openai"], [official_item], None),
                (self.sources["techcrunch-ai"], [tc_repeat, tc_other], None),
                (self.sources["the-decoder"], [decoder_repeat], None),
            ],
            pushed,
        )
        self.assertEqual(code, 0)
        self.assertEqual(requests_second, [])
        self.assertEqual(len(pushed), 1)
        self.assertIn("The Decoder", pushed[0])
        self.assertIn("story dedupe: 1 repeat(s) kept in vault, skipped webhook", output)
        saved = self.read_state()
        self.assertIn("dec-repeat", saved["sources"]["the-decoder"]["seen"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
