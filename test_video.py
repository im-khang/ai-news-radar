#!/usr/bin/env python3
"""Unit checks for has_video detection and line formatting (no network)."""

import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radar  # noqa: E402

FEED_SOURCE = {
    "key": "test",
    "name": "Test Feed",
    "url": "https://example.invalid/feed.xml",
    "parser": "feed",
    "kind": "tips",
}

MEDIA_NS = 'xmlns:media="http://search.yahoo.com/mrss/"'


def rss(item_body):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" %s><channel><item>%s</item></channel></rss>' % (MEDIA_NS, item_body)
    ).encode("utf-8")


def rss_item(link="https://example.invalid/post", extra="", description=""):
    body = "<title>Test post</title><link>%s</link>" % link
    if description:
        body += "<description>%s</description>" % description
    body += extra
    return rss(body)


class VideoDetectionTest(unittest.TestCase):
    def parse_one(self, xml_or_bytes):
        data = xml_or_bytes.encode("utf-8") if isinstance(xml_or_bytes, str) else xml_or_bytes
        items = radar.parse_source(FEED_SOURCE, data)
        self.assertEqual(len(items), 1)
        return items[0]

    def test_video_mp4_enclosure_marks_video(self):
        item = self.parse_one(
            rss_item(extra='<enclosure url="https://cdn.example.invalid/clip.mp4" type="video/mp4" length="1234"/>')
        )
        self.assertIs(item.get("has_video"), True)

    def test_atom_video_enclosure_marks_video(self):
        atom = (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            "<title>Atom video</title>"
            '<link rel="alternate" href="https://example.invalid/atom-post"/>'
            '<link rel="enclosure" type="video/mp4" href="https://cdn.example.invalid/atom.mp4"/>'
            "<id>atom-1</id><updated>2026-12-19T03:00:00Z</updated>"
            "</entry></feed>"
        )
        items = radar.parse_source(FEED_SOURCE, atom.encode("utf-8"))
        self.assertEqual(len(items), 1)
        self.assertIs(items[0].get("has_video"), True)

    def test_audio_mpeg_enclosure_is_not_video(self):
        item = self.parse_one(
            rss_item(extra='<enclosure url="https://cdn.example.invalid/episode.mp3" type="audio/mpeg" length="1234"/>')
        )
        self.assertNotIn("has_video", item)

    def test_media_content_and_group_video_signals(self):
        content_item = self.parse_one(
            rss_item(extra='<media:content url="https://cdn.example.invalid/media.mp4" medium="video" type="video/mp4"/>')
        )
        self.assertIs(content_item.get("has_video"), True)
        group_item = self.parse_one(
            rss_item(
                extra='<media:group><media:content url="https://cdn.example.invalid/group.mp4" medium="video"/></media:group>'
            )
        )
        self.assertIs(group_item.get("has_video"), True)

    def test_item_link_youtube_marks_video(self):
        item = self.parse_one(rss_item(link="https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertIs(item.get("has_video"), True)

    def test_content_signals_mark_video(self):
        signals = [
            '<a href="https://www.youtube.com/watch?v=dQw4w9WgXcQ">watch</a>',
            "https://youtu.be/dQw4w9WgXcQ",
            '<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>',
            "https://vimeo.com/76979871",
            '<iframe src="https://player.vimeo.com/video/76979871"></iframe>',
            "https://cdn.example.invalid/demo.mp4",
            '<meta property="og:video" content="https://cdn.example.invalid/player">',
            '<meta name="twitter:player" content="https://cdn.example.invalid/player">',
            '<video controls src="https://cdn.example.invalid/stream"></video>',
        ]
        for snippet in signals:
            with self.subTest(snippet=snippet):
                item = self.parse_one(rss_item(description="<![CDATA[%s]]>" % snippet))
                self.assertIs(item.get("has_video"), True)

    def test_template_and_non_video_strings_do_not_mark_video(self):
        false_positives = [
            "https://www.youtube.com/watch?v={youtube_id}",
            "https://www.youtube.com/watch?v=VIDEO_ID_1",
            "https://youtu.be/{video_id}",
            "https://vimeo.com/video_id",
            "https://vimeo.com/{vimeo_id}",
            "https://example.invalid/page?ref=clip.mp4",
            "https://example.invalid/clip.mp4.txt",
        ]
        for snippet in false_positives:
            with self.subTest(snippet=snippet):
                self.assertFalse(radar.detect_video_text(snippet))
                item = self.parse_one(rss_item(description="<![CDATA[<p>%s</p>]]>" % snippet))
                self.assertNotIn("has_video", item)

    def test_plain_feed_item_has_no_video_flag(self):
        item = self.parse_one(
            rss_item(description="<![CDATA[<p>A normal article with no media.</p>]]>")
        )
        self.assertNotIn("has_video", item)


class HtmlParserVideoTest(unittest.TestCase):
    def test_parse_anthropic_marks_video_article_only(self):
        page = """<html><body>
        <article><h2><a href="/news/plain">Plain news</a></h2><time>Dec 19, 2026</time><a href="/news/plain">Plain news</a></article>
        <article><h2><a href="/news/video">Video news</a></h2><time>Dec 19, 2026</time><video src="https://cdn.example.invalid/clip.mp4"></video><a href="/news/video">Video news</a></article>
        </body></html>"""
        items = radar.parse_anthropic(page.encode("utf-8"))
        by_title = {item["title"]: item for item in items}
        self.assertNotIn("has_video", by_title["Plain news"])
        self.assertIs(by_title["Video news"].get("has_video"), True)

    def test_parse_xai_marks_video_item_only(self):
        page = """<html><body><ul>
        <li><time dateTime="2026-12-19T10:00:00Z">Dec 19</time><h2>Plain item</h2><a href="/news/plain">Plain item</a></li>
        <li><time dateTime="2026-12-19T11:00:00Z">Dec 19</time><h2>Video item</h2><a href="/news/video">Video item</a><iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe></li>
        </ul></body></html>"""
        items = radar.parse_xai(page.encode("utf-8"))
        by_title = {item["title"]: item for item in items}
        self.assertNotIn("has_video", by_title["Plain item"])
        self.assertIs(by_title["Video item"].get("has_video"), True)


class LineFormatTest(unittest.TestCase):
    def setUp(self):
        self.seen = datetime(2026, 12, 20, 10, 0, tzinfo=radar.TZ)
        self.item = {
            "title": "Demo | video",
            "url": "https://example.invalid/x",
            "published": "2026-12-20T03:00:00Z",
        }

    def test_make_line_appends_video_suffix_only_when_true(self):
        plain = radar.make_line("Simon Willison", self.item, self.seen, "tips")
        self.assertEqual(
            plain,
            "- 10:00 +07 | Simon Willison | Demo / video | https://example.invalid/x | published 2026-12-20T03:00:00Z | kind tips",
        )
        flagged = radar.make_line("Simon Willison", dict(self.item, has_video=True), self.seen, "tips")
        self.assertEqual(
            flagged,
            "- 10:00 +07 | Simon Willison | Demo / video | https://example.invalid/x | published 2026-12-20T03:00:00Z | kind tips | has_video: true",
        )
        for value in (False, None):
            self.assertEqual(
                radar.make_line("Simon Willison", dict(self.item, has_video=value), self.seen, "tips"),
                plain,
            )

    def test_line_signature_survives_video_suffix(self):
        flagged = radar.make_line("Simon Willison", dict(self.item, has_video=True), self.seen, "tips")
        other_title = dict(self.item, title="Another title")
        plain = radar.make_line("Simon Willison", other_title, self.seen, "tips")
        self.assertEqual(radar.line_signature(flagged), ("Simon Willison", "https://example.invalid/x"))
        self.assertEqual(radar.line_signature(flagged), radar.line_signature(plain))


if __name__ == "__main__":
    unittest.main(verbosity=2)
