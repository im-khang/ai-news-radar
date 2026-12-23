#!/usr/bin/env python3
"""Unit checks for the new page, sitemap, release, and AI/TLDR parsers (no network)."""

import os
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_samples")


def sample_bytes(name):
    with open(os.path.join(SAMPLES, name), "rb") as handle:
        return handle.read()


def sample_text(name):
    return sample_bytes(name).decode("utf-8")


class DevOpenAIParserTest(unittest.TestCase):
    def test_blog_cards_parse_relative_dates(self):
        now_local = datetime(2026, 12, 23, 21, 0, tzinfo=radar.TZ)
        items = radar.parse_devopenai_blog(sample_bytes("devopenai_blog.html"), now_local)
        self.assertEqual([item["published"] for item in items], ["2026-12-21T00:00:00Z", "2026-12-13T00:00:00Z"])
        self.assertEqual([item["title"] for item in items], ["Web-based agent collaboration with dots", "Building a photorealistic browser game"])
        self.assertEqual(items[0]["url"], "https://developers.openai.com/blog/webmcp-with-dots")

    def test_blog_date_rollover_uses_previous_year(self):
        now_local = datetime(2027, 1, 1, 9, 0, tzinfo=radar.TZ)
        html = b"""<a class="resource-item" href="/blog/new-year"><div class="text-secondary">Dec 31</div><div class="line-clamp-2">New year post</div></a>"""
        items = radar.parse_devopenai_blog(html, now_local)
        self.assertEqual(items[0]["published"], "2026-12-31T00:00:00Z")

    def test_changelog_ids_are_stable_across_edits_and_duplicate_dates(self):
        items = radar.parse_devopenai_changelog(sample_bytes("devopenai_changelog.html"))
        self.assertEqual(len(items), 3)
        ids = [item["id"] for item in items]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(items[0]["published"], "2026-12-21T00:00:00Z")
        self.assertIn("2026-12-11-feature-gpt-6-3-astra-v1-responses-1", ids[1])
        self.assertIn("2026-12-11-feature-gpt-6-3-astra-v1-responses-0", ids[2])
        edited = sample_text("devopenai_changelog.html").replace(
            "Use the video understanding tool in the Responses API.",
            "Use the video understanding tool in the Responses API, with a small wording edit.",
        )
        edited_items = radar.parse_devopenai_changelog(edited.encode("utf-8"))
        self.assertEqual([item["id"] for item in edited_items], ids)
        inserted = sample_text("devopenai_changelog.html").replace(
            '<div class="mb-12">',
            '<div class="mb-12">\n<div class="mt-5"><div class="grid grid-cols-[3rem_1fr] items-start gap-x-4 gap-y-2">'
            '<div class="flex"><div class="_Badge_1" data-variant="outline">Dec 11</div></div><div>'
            '<div class="flex flex-wrap gap-2 mb-2"><div class="_Badge_1" data-variant="soft"><span>Feature</span></div>'
            '<div class="_Badge_1" data-variant="soft">gpt-6.3-astra</div><div class="_Badge_1" data-variant="soft">v1/responses</div></div>'
            '<div class="_MarkdownContent_1"><p>Brand new entry inserted at the top.</p></div></div></div></div>',
            1,
        )
        inserted_items = radar.parse_devopenai_changelog(inserted.encode("utf-8"))
        inserted_ids = [item["id"] for item in inserted_items]
        self.assertIn("https://developers.openai.com/api/docs/changelog#2026-12-11-feature-gpt-6-3-astra-v1-responses-2", inserted_ids)
        self.assertIn(ids[1], inserted_ids)
        self.assertIn(ids[2], inserted_ids)


class HtmlPageParserTest(unittest.TestCase):
    def test_openai_alignment_parses_dated_report_links_only(self):
        items = radar.parse_openai_alignment(sample_bytes("openai_alignment.html"))
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["published"], "2026-12-08T00:00:00Z")
        self.assertEqual(items[0]["title"], "Update-aware reasoning in an internal OpenAI model")
        self.assertEqual(items[0]["url"], "https://openai.com/safety-alignment/update-aware-reasoning/")
        self.assertTrue(all("/safety-alignment/" in item["url"] for item in items))
        self.assertEqual(items[2]["published"], "2026-12-17T00:00:00Z")
        self.assertEqual(
            items[2]["url"],
            "https://openai.com/safety-alignment/misalignment-reports/unexpected-goal-drift-during-use-of-an-internal-model/",
        )

    def test_artificial_analysis_articles_parse_titles_dates_links(self):
        items = radar.parse_aa_articles(sample_bytes("aa_articles.html"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["published"], "2026-12-22T00:00:00Z")
        self.assertEqual(items[0]["title"], "VIALS-AA v2 adds 50 private tasks for a 211-task life sciences evaluation")
        self.assertEqual(items[0]["url"], "https://artificialanalysis.ai/articles/vials-aa-v2")
        self.assertEqual(items[1]["published"], "2026-12-21T00:00:00Z")

    def test_kimi_blog_parses_cards_and_dedupes_duplicate_hero(self):
        items = radar.parse_kimi_blog(sample_bytes("kimi_blog.html"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "Kimi K3.2 Flash")
        self.assertEqual(items[0]["published"], "2026-12-22T00:00:00Z")
        self.assertEqual(items[0]["url"], "https://www.kimi.ai/blog/kimi-k3-2-flash")
        self.assertEqual(items[1]["title"], "Kimi K3.1 Pro")


class SitemapAndRepoParserTest(unittest.TestCase):
    def test_anthropic_sitemap_filters_research_and_excludes_team(self):
        source = {
            "include": ["https://www.anthropic.com/research/"],
            "exclude": ["https://www.anthropic.com/research/team/"],
        }
        items = radar.parse_sitemap(sample_bytes("anthropic_sitemap.xml"), source)
        self.assertEqual([item["url"] for item in items], ["https://www.anthropic.com/research/will-claude-discover-dark-matter"])
        self.assertEqual(items[0]["published"], "2026-12-23T01:42:36Z")
        self.assertEqual(items[0]["title"], "Will claude discover dark matter")

    def test_metr_sitemap_keeps_english_blog_and_notes_with_timezones(self):
        source = {"include": ["https://metr.org/blog/", "https://metr.org/notes/"]}
        items = radar.parse_sitemap(sample_bytes("metr_sitemap.xml"), source)
        self.assertEqual([item["url"] for item in items], [
            "https://metr.org/blog/2026-12-22-amazon-ergo/",
            "https://metr.org/notes/2026-12-01-some-note/",
        ])
        self.assertEqual(items[0]["published"], "2026-12-22T08:00:00Z")
        self.assertEqual(items[0]["title"], "Amazon ergo")
        self.assertEqual(items[1]["title"], "Some note")

    def test_github_org_repos_uses_created_at_and_repo_url(self):
        items = radar.parse_github_org_repos(sample_bytes("anthropics_repos.json"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://github.com/anthropics/oss-scanner")
        self.assertEqual(items[0]["published"], "2026-12-22T18:30:00Z")
        self.assertEqual(items[0]["title"], "anthropics/oss-scanner: Scan open source for vulnerabilities")
        self.assertEqual(items[1]["published"], "2024-01-01T00:00:00Z")
        with self.assertRaises(RuntimeError):
            radar.parse_github_org_repos(b'{"message":"rate limit"}')

    def test_claude_changelog_feed_parses_timestamps(self):
        source = {"url": "https://claude.com/changelog/rss.xml", "parser": "feed", "kind": "lab"}
        items = radar.parse_source(source, sample_bytes("claude_changelog_rss.xml"))
        self.assertEqual([item["published"] for item in items], ["2026-12-22T17:09:39Z", "2026-12-22T16:35:11Z"])
        self.assertEqual(items[0]["url"], "https://claude.com/changelog/claude-code-advisor-turns-off-by-default")


class ReleaseExclusionParserTest(unittest.TestCase):
    def test_release_feed_marks_only_empty_prereleases(self):
        source = {"url": "https://github.com/openai/codex/releases.atom", "parser": "feed", "kind": "lab"}
        items = radar.parse_source(source, sample_bytes("codex_releases.atom"))
        self.assertEqual(items[0]["webhook_exclude"], "empty_prerelease")
        self.assertNotIn("webhook_exclude", items[1])
        self.assertNotIn("webhook_exclude", items[2])

    def test_prerelease_detection_and_placeholder_notes(self):
        cases = [
            ("0.181.0-alpha.9", "https://github.com/openai/codex/releases/tag/rust-v0.181.0-alpha.9", "Release 0.181.0-alpha.9", True),
            ("v0.40.25-rc0: Add model", "https://github.com/ollama/ollama/releases/tag/v0.40.25-rc0", "mlxrunner: support model", False),
            ("v0.36.0rc1", "https://github.com/vllm-project/vllm/releases/tag/v0.36.0rc1", "", True),
            ("v0.76.0-nightly.20261218", "https://github.com/google-gemini/gemini-cli/releases/tag/v0.76.0-nightly.20261218", "Release v0.76.0-nightly.20261218", True),
            ("v2.6.7", "https://github.com/sst/opencode/releases/tag/v2.6.7", "", False),
            ("v0.180.0", "https://github.com/openai/codex/releases/tag/rust-v0.180.0", "Release 0.180.0", False),
            ("v0.1.0-preview.8: real notes", "https://github.com/sst/opencode/releases/tag/cli-rs-v0.1.0-preview.8", "What's changed and fixed.", False),
        ]
        for title, url, notes, expected in cases:
            self.assertEqual(radar.is_empty_prerelease(title, url, notes), expected, title)
        self.assertTrue(radar.is_prerelease_release("Release v0.75.0-preview.1", "https://github.com/google-gemini/gemini-cli/releases/tag/v0.75.0-preview.1"))
        self.assertFalse(radar.is_prerelease_release("v2.6.7", "https://github.com/sst/opencode/releases/tag/v2.6.7"))
        self.assertTrue(radar.is_empty_release_notes("0.1.0-alpha.1", "https://github.com/x/y/releases/tag/rust-v0.1.0-alpha.1", "No release notes provided"))


class AiTldrParserTest(unittest.TestCase):
    def test_atom_uses_updated_timestamp_and_stable_id(self):
        source = {
            "url": "https://ai-tldr.dev/feed.xml",
            "parser": "feed",
            "kind": "tips",
            "prefer_updated": True,
            "resolve_links": True,
            "ai_tldr": True,
        }
        items = radar.parse_source(source, sample_bytes("ai_tldr_feed.xml"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["id"], "https://ai-tldr.dev/releases/anthropic-oss-scanner-early-results/")
        self.assertEqual(items[0]["published"], "2026-12-23T06:03:26Z")
        edited = sample_text("ai_tldr_feed.xml").replace("2026-12-23T06:03:26.539Z", "2026-12-23T09:59:59.000Z").replace(
            "OSS Scanner early results — 85,077 reports and new GitHub advisory option",
            "OSS Scanner early results edited",
        )
        edited_items = radar.parse_source(source, edited.encode("utf-8"))
        self.assertEqual(edited_items[0]["id"], items[0]["id"])
        self.assertEqual(edited_items[0]["published"], "2026-12-23T09:59:59Z")

    def test_page_resolves_primary_link_from_sources_list(self):
        primary = radar.parse_ai_tldr_primary(sample_text("ai_tldr_page.html"), "https://ai-tldr.dev/releases/foo/")
        self.assertEqual(primary, "https://www.anthropic.com/research/oss-scanner-dec-2026")
        self.assertEqual(radar.parse_ai_tldr_primary("<html><body>no sources here</body></html>", "https://ai-tldr.dev/releases/foo/"), "")

    def test_resolver_keeps_original_link_on_failure(self):
        with mock.patch.object(radar, "fetch", side_effect=RuntimeError("timeout")):
            self.assertEqual(
                radar.resolve_ai_tldr_primary("https://ai-tldr.dev/releases/foo/"),
                "https://ai-tldr.dev/releases/foo/",
            )
        with mock.patch.object(radar, "fetch", return_value=sample_bytes("ai_tldr_page.html")):
            self.assertEqual(
                radar.resolve_ai_tldr_primary("https://ai-tldr.dev/releases/foo/"),
                "https://www.anthropic.com/research/oss-scanner-dec-2026",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
