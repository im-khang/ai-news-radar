#!/usr/bin/env python3
"""Official AI news radar: checks feeds, pages and APIs without AI and logs new items to the vault."""

import concurrent.futures
import email.utils
import gzip
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

TZ = timezone(timedelta(hours=7))
VAULT_REPO = os.environ.get("RADAR_VAULT_REPO", "git@github.com:im-khang/obsidian-khang-brain.git")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("RADAR_STATE_PATH", os.path.join(SCRIPT_DIR, "state", "seen.json"))
DRY_RUN = "--dry-run" in sys.argv or os.environ.get("RADAR_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
TEST_HIT = os.environ.get("RADAR_TEST_HIT", "").strip().lower() in ("1", "true", "yes")

KINDS = {"lab", "repo", "paper", "model", "space", "launch", "tips", "roundup"}
HEARTBEAT_INTERVAL_MINUTES = 60
STORY_DEDUPE_WINDOW_MINUTES = 7 * 24 * 60
LAST_WEBHOOK_KEY = "last_webhook_at"
SENT_STORIES_KEY = "sent_stories"
FLOOD_GUARD_MAX_NEW = 5
AI_TLDR_RESOLVE_CAP = 5
AI_TLDR_RESOLVE_TIMEOUT = 6

SOURCES = [
    {"key": "claude-code", "name": "Claude Code releases", "url": "https://github.com/anthropics/claude-code/releases.atom", "parser": "feed", "kind": "lab"},
    {"key": "codex", "name": "Codex releases", "url": "https://github.com/openai/codex/releases.atom", "parser": "feed", "kind": "lab"},
    {"key": "openai", "name": "OpenAI news", "url": "https://openai.com/news/rss.xml", "parser": "feed", "kind": "lab"},
    {"key": "deepmind", "name": "Google DeepMind blog", "url": "https://deepmind.google/blog/rss.xml", "parser": "feed", "kind": "lab"},
    {"key": "googleai", "name": "Google AI blog", "url": "https://blog.google/technology/ai/rss/", "parser": "feed", "kind": "lab"},
    {"key": "mistral", "name": "Mistral news", "url": "https://mistral.ai/news/rss", "parser": "feed", "kind": "lab"},
    {"key": "anthropic", "name": "Anthropic news", "url": "https://www.anthropic.com/news", "parser": "anthropic", "kind": "lab", "freshness": "date"},
    {"key": "xai", "name": "xAI news", "url": "https://x.ai/news", "parser": "xai", "kind": "lab", "freshness": "date"},
    {"key": "hn", "name": "Hacker News AI", "url": "https://hnrss.org/newest?q=AI&points=100", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "hf-papers", "name": "Hugging Face daily papers", "url": "https://huggingface.co/api/daily_papers", "parser": "hf_papers", "kind": "paper"},
    {"key": "hf-models", "name": "Hugging Face trending models", "url": "https://huggingface.co/api/models?sort=trendingScore&limit=20", "parser": "hf_models", "kind": "model", "top_n": 10, "freshness": "none"},
    {"key": "hf-spaces", "name": "Hugging Face trending spaces", "url": "https://huggingface.co/api/spaces?sort=trendingScore&limit=20", "parser": "hf_spaces", "kind": "space", "top_n": 10, "freshness": "none"},
    {"key": "github-trending", "name": "GitHub trending", "url": "https://github.com/trending?since=daily", "parser": "github_trending", "kind": "repo", "daily_cap": 10, "freshness": "none"},
    {"key": "producthunt", "name": "Product Hunt AI", "url": "https://www.producthunt.com/feed?category=artificial-intelligence", "parser": "feed", "kind": "launch", "freshness": "exact"},
    {"key": "simon", "name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/", "parser": "feed", "kind": "tips"},
    {"key": "smol", "name": "smol.ai", "url": "https://news.smol.ai/rss.xml", "parser": "feed", "kind": "roundup", "newest_n": 15},
    {"key": "rundown", "name": "The Rundown AI", "url": "https://www.therundown.ai/feed", "parser": "feed", "kind": "roundup"},
    {"key": "github-blog", "name": "GitHub Blog", "url": "https://github.blog/feed/", "parser": "feed", "kind": "tips", "ai_filter": True},
    {"key": "tej", "name": "Tejas Kumar", "url": "https://tej.as/rss.xml", "parser": "feed", "kind": "tips"},
    {"key": "thursdai", "name": "ThursdAI", "url": "https://sub.thursdai.news/feed", "parser": "feed", "kind": "roundup"},
    {"key": "nobsai", "name": "No BS AI", "url": "https://www.nobsai.news/feed", "parser": "feed", "kind": "tips"},
    {"key": "cocoindex", "name": "CocoIndex", "url": "https://cocoindex.io/blogs/rss.xml", "parser": "feed", "kind": "tips"},
    {"key": "tereza", "name": "Tereza Tizkova", "url": "https://www.terezatizkova.com/feed.xml", "parser": "feed", "kind": "tips"},
    {"key": "raw", "name": "RAW Works", "url": "https://raw.works/index.xml", "parser": "feed", "kind": "tips"},
    {"key": "opencode", "name": "OpenCode releases", "url": "https://github.com/sst/opencode/releases.atom", "parser": "feed", "kind": "lab"},
    {"key": "gemini-cli", "name": "Gemini CLI releases", "url": "https://github.com/google-gemini/gemini-cli/releases.atom", "parser": "feed", "kind": "lab"},
    {"key": "ollama", "name": "Ollama releases", "url": "https://github.com/ollama/ollama/releases.atom", "parser": "feed", "kind": "repo"},
    {"key": "vllm", "name": "vLLM releases", "url": "https://github.com/vllm-project/vllm/releases.atom", "parser": "feed", "kind": "repo"},
    {"key": "cursor", "name": "Cursor changelog", "url": "https://cursor.com/changelog/rss.xml", "parser": "feed", "kind": "lab"},
    {"key": "vercel", "name": "Vercel changelog", "url": "https://vercel.com/atom", "parser": "feed", "kind": "tips", "ai_filter": True},
    {"key": "hf-blog", "name": "Hugging Face blog", "url": "https://huggingface.co/blog/feed.xml", "parser": "feed", "kind": "tips"},
    {"key": "google-research", "name": "Google Research blog", "url": "https://research.google/blog/rss/", "parser": "feed", "kind": "lab"},
    {"key": "ms-research", "name": "Microsoft Research blog", "url": "https://www.microsoft.com/en-us/research/feed/", "parser": "feed", "kind": "lab", "ai_filter": True},
    {"key": "nvidia-blog", "name": "NVIDIA blog", "url": "https://blogs.nvidia.com/feed/", "parser": "feed", "kind": "tips", "ai_filter": True},
    {"key": "nvidia-dev", "name": "NVIDIA Developer blog", "url": "https://developer.nvidia.com/blog/feed", "parser": "feed", "kind": "tips", "ai_filter": True},
    {"key": "aws-ml", "name": "AWS Machine Learning blog", "url": "https://aws.amazon.com/blogs/machine-learning/feed/", "parser": "feed", "kind": "tips"},
    {"key": "cloudflare-ai", "name": "Cloudflare AI blog", "url": "https://blog.cloudflare.com/tag/ai/rss/", "parser": "feed", "kind": "tips"},
    {"key": "techcrunch-ai", "name": "TechCrunch AI", "url": "https://techcrunch.com/category/artificial-intelligence/feed/", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "verge-ai", "name": "The Verge AI", "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "ars-ai", "name": "Ars Technica AI", "url": "https://arstechnica.com/ai/feed/", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "the-decoder", "name": "The Decoder", "url": "https://the-decoder.com/feed/", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "marktechpost", "name": "MarkTechPost", "url": "https://www.marktechpost.com/feed/", "parser": "feed", "kind": "tips", "story_dedupe": True},
    {"key": "latent-space", "name": "Latent Space", "url": "https://www.latent.space/feed", "parser": "feed", "kind": "tips"},
    {"key": "interconnects", "name": "Interconnects", "url": "https://www.interconnects.ai/feed", "parser": "feed", "kind": "tips"},
    {"key": "dailydose", "name": "DailyDose of DS", "url": "https://blog.dailydoseofds.com/feed", "parser": "feed", "kind": "tips"},
    {"key": "hn-show", "name": "Hacker News Show AI", "url": "https://hnrss.org/show?q=AI&points=30", "parser": "feed", "kind": "tips"},
    {"key": "deepseek-hf", "name": "DeepSeek on Hugging Face", "url": "https://huggingface.co/api/models?author=deepseek-ai&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "qwen-hf", "name": "Qwen on Hugging Face", "url": "https://huggingface.co/api/models?author=Qwen&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "meta-news", "name": "Meta news", "url": "https://about.fb.com/news/feed/", "parser": "feed", "kind": "lab", "ai_filter": True},
    {"key": "meta-eng", "name": "Meta Engineering blog", "url": "https://engineering.fb.com/feed/", "parser": "feed", "kind": "tips", "ai_filter": True},
    {"key": "meta-hf", "name": "Meta on Hugging Face", "url": "https://huggingface.co/api/models?author=facebook&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "moonshot-hf", "name": "Moonshot AI on Hugging Face", "url": "https://huggingface.co/api/models?author=moonshotai&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "minimax-hf", "name": "MiniMax on Hugging Face", "url": "https://huggingface.co/api/models?author=MiniMaxAI&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "zai-hf", "name": "Z.ai on Hugging Face", "url": "https://huggingface.co/api/models?author=zai-org&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "bfl-hf", "name": "Black Forest Labs on Hugging Face", "url": "https://huggingface.co/api/models?author=black-forest-labs&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "runway-hf", "name": "Runway on Hugging Face", "url": "https://huggingface.co/api/models?author=runwayml&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "mistral-hf", "name": "Mistral on Hugging Face", "url": "https://huggingface.co/api/models?author=mistralai&sort=createdAt&direction=-1&limit=50", "parser": "hf_models", "kind": "model", "top_n": 50},
    {"key": "elevenlabs", "name": "ElevenLabs blog", "url": "https://elevenlabs.io/blog/rss.xml", "parser": "feed", "kind": "tips"},
    {"key": "apple-ml", "name": "Apple Machine Learning Research", "url": "https://machinelearning.apple.com/rss.xml", "parser": "feed", "kind": "lab", "freshness": "date"},
    {"key": "kimi-blog", "name": "Kimi blog", "url": "https://www.kimi.ai/blog", "parser": "kimi_blog", "kind": "lab", "freshness": "date", "page_guard": True},
    {"key": "runway-news", "name": "Runway news", "url": "https://runway.com/sitemap-pages.xml", "parser": "sitemap", "kind": "lab", "freshness": "date", "include": ["https://runway.com/news/"], "page_guard": True},
    {"key": "bfl-blog", "name": "Black Forest Labs blog", "url": "https://bfl.ai/sitemap.xml", "parser": "sitemap", "kind": "lab", "freshness": "date", "include": ["https://bfl.ai/blog/"], "page_guard": True},
    {"key": "anthropic-research", "name": "Anthropic Research", "url": "https://www.anthropic.com/sitemap.xml", "parser": "sitemap", "kind": "lab", "include": ["https://www.anthropic.com/research/"], "exclude": ["https://www.anthropic.com/research/team/"], "page_guard": True},
    {"key": "platform-release", "name": "Claude Platform release notes", "url": "https://platform.claude.com/docs/en/release-notes/feed.xml", "parser": "feed", "kind": "lab", "freshness": "date"},
    {"key": "claude-changelog", "name": "Claude changelog", "url": "https://claude.com/changelog/rss.xml", "parser": "feed", "kind": "lab"},
    {"key": "openai-dev-blog", "name": "OpenAI Developers blog", "url": "https://developers.openai.com/blog", "parser": "devopenai_blog", "kind": "lab", "freshness": "date", "page_guard": True},
    {"key": "openai-dev-changelog", "name": "OpenAI API changelog", "url": "https://developers.openai.com/api/docs/changelog", "parser": "devopenai_changelog", "kind": "lab", "freshness": "date", "page_guard": True},
    {"key": "openai-alignment", "name": "OpenAI Safety and Alignment", "url": "https://openai.com/safety-alignment/", "parser": "openai_alignment", "kind": "lab", "freshness": "date", "page_guard": True},
    {"key": "openai-misalignment", "name": "OpenAI misalignment reports", "url": "https://openai.com/safety-alignment/misalignment-reports/", "parser": "openai_alignment", "kind": "lab", "freshness": "date", "page_guard": True},
    {"key": "metr", "name": "METR", "url": "https://metr.org/sitemap.xml", "parser": "sitemap", "kind": "lab", "include": ["https://metr.org/blog/", "https://metr.org/notes/"], "page_guard": True},
    {"key": "aa-articles", "name": "Artificial Analysis", "url": "https://artificialanalysis.ai/articles", "parser": "aa_articles", "kind": "tips", "freshness": "date", "page_guard": True},
    {"key": "antigravity", "name": "Google Antigravity blog", "url": "https://antigravity.google/blog/rss.xml", "parser": "feed", "kind": "lab"},
    {"key": "jfrog-research", "name": "JFrog Security Research", "url": "https://research.jfrog.com/rss.xml", "parser": "feed", "kind": "tips", "freshness": "date"},
    {"key": "anthropics-repos", "name": "Anthropic GitHub repos", "url": "https://api.github.com/orgs/anthropics/repos?sort=created&direction=desc&per_page=30&type=public", "parser": "github_org_repos", "kind": "repo"},
    {"key": "ai-tldr", "name": "AI/TLDR", "url": "https://ai-tldr.dev/feed.xml", "parser": "feed", "kind": "tips", "prefer_updated": True, "resolve_links": True, "ai_tldr": True},
]

AI_KEYWORDS = [
    "ai", "artificial intelligence", "llm", "llms", "agent", "agents", "agentic", "model", "models",
    "diffusion", "video", "image", "images", "generative", "genai", "gpt", "chatgpt", "claude", "codex",
    "gemini", "grok", "llama", "mistral", "deepseek", "qwen", "transformer", "transformers", "rag",
    "retrieval", "embedding", "embeddings", "machine learning", "deep learning", "ml", "neural",
    "inference", "prompt", "prompts", "copilot", "openai", "anthropic", "huggingface",
    "hugging face", "stable diffusion", "flux", "sora", "veo", "runway", "luma", "mcp", "voice", "tts",
    "speech", "vision", "robotics", "robotic", "autonomous", "self-driving", "fine-tuning", "finetune",
    "vllm", "ollama", "langchain", "llamaindex", "text-to-image", "text-to-video", "multimodal",
    "chatbot", "reasoning", "nlp", "computer vision",
]
AI_RE = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(word) for word in sorted(AI_KEYWORDS, key=len, reverse=True)) + r")(?![a-z0-9])", re.I)


def log(message):
    print(message, flush=True)


def fetch(url, tries=3, timeout=30):
    last = None
    headers = {
        "User-Agent": "ai-news-radar/1.0 (+https://github.com/im-khang/ai-news-radar)",
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, application/json, text/html;q=0.9, */*;q=0.8",
    }
    if urllib.parse.urlsplit(url).netloc.lower() == "api.github.com":
        token = os.environ.get("RADAR_GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError("HTTP %s" % resp.status)
                data = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
            if data[:2] == b"\x1f\x8b" or "gzip" in encoding:
                data = gzip.decompress(data)
            elif encoding == "deflate":
                data = zlib.decompress(data)
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < tries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(str(last))


def fetch_github_repo(full_name, timeout=25):
    url = "https://api.github.com/repos/" + full_name
    headers = {
        "User-Agent": "ai-news-radar/1.0 (+https://github.com/im-khang/ai-news-radar)",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("RADAR_GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError("HTTP %s" % resp.status)
        data = resp.read()
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return json.loads(data.decode("utf-8", "replace"))


def clean_text(value):
    value = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    value = re.sub(r"\s+", " ", value).strip()
    return value.replace("|", "/")


def local_name(tag):
    return tag.rsplit("}", 1)[-1].lower()


def first_child(element, name):
    for child in list(element):
        if local_name(child.tag) == name:
            return child
    return None


VIDEO_MARKUP_RE = re.compile(r"<video\b|\bog:video\b|\btwitter:player\b", re.I)
DIRECT_VIDEO_URL_RE = re.compile(
    r"(?<![A-Za-z0-9])https?://[^\s\"'<>|?#]+\.(?:mp4|webm|mov|m4v)(?=[?#\s\"'<>|)\],;]|$)",
    re.I,
)
YOUTUBE_URL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:https?:)?//(?:www\.|m\.)?(?:youtube\.com/(?:watch\?(?:[^\s\"'<>]*?&)?(?:amp;)?v=|shorts/|embed/|live/)|youtu\.be/|youtube-nocookie\.com/embed/)"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
    re.I,
)
VIMEO_URL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:https?:)?//(?:(?:www\.)?vimeo\.com/(?:video/)?|player\.vimeo\.com/video/)(\d{5,12})(?![0-9])",
    re.I,
)


def detect_video_text(text):
    if not text:
        return False
    return bool(
        VIDEO_MARKUP_RE.search(text)
        or DIRECT_VIDEO_URL_RE.search(text)
        or YOUTUBE_URL_RE.search(text)
        or VIMEO_URL_RE.search(text)
    )


def has_video_signals(element):
    for child in element.iter():
        if local_name(child.tag) == "video":
            return True
        attrs = {local_name(key): (value or "") for key, value in child.attrib.items()}
        medium = attrs.get("medium", "").strip().lower()
        mime = attrs.get("type", "").strip().lower()
        if medium == "video" or mime.startswith("video/"):
            return True
        if mime.startswith("audio/") or medium == "audio":
            continue
        for key in ("url", "href"):
            if detect_video_text(attrs.get(key) or ""):
                return True
    return False


def parse_iso_or_rfc(value):
    value = re.sub(r"\s+", " ", (value or "")).strip()
    if not value:
        return None
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}$", value):
            dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        elif re.match(r"^\d{4}-\d{2}-\d{2}[T ]", value):
            parsed = value.replace("Z", "+00:00")
            dt = datetime.fromisoformat(parsed)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = None
            for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
                try:
                    dt = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if dt is None:
                dt = email.utils.parsedate_to_datetime(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:  # noqa: BLE001
        return None


def parse_feed(data, source):
    root = ET.fromstring(data)
    items = []
    seen = set()
    for element in root.iter():
        tag = local_name(element.tag)
        if tag not in ("item", "entry"):
            continue
        title_el = first_child(element, "title")
        title = clean_text("".join(title_el.itertext()) if title_el is not None else "")
        link = ""
        for child in list(element):
            if local_name(child.tag) != "link":
                continue
            href = (child.attrib.get("href") or "").strip()
            rel = (child.attrib.get("rel") or "alternate").lower()
            if href and rel in ("alternate", ""):
                link = href
                break
            text = "".join(child.itertext()).strip()
            if text:
                link = text
                break
        if not link:
            for name in ("guid", "id"):
                el = first_child(element, name)
                text = "".join(el.itertext()).strip() if el is not None else ""
                if text.startswith("http"):
                    link = text
                    break
        if not link:
            continue
        link = urllib.parse.urljoin(source["url"], link.strip())
        guid_el = first_child(element, "guid")
        id_el = first_child(element, "id")
        raw_id = ""
        if guid_el is not None:
            raw_id = "".join(guid_el.itertext()).strip()
        elif id_el is not None:
            raw_id = "".join(id_el.itertext()).strip()
        item_id = clean_text(raw_id or link)
        pub_el = None
        pub_names = ("updated", "published", "pubdate", "date") if source.get("prefer_updated") else ("pubdate", "published", "updated", "date")
        for name in pub_names:
            candidate = first_child(element, name)
            if candidate is not None and "".join(candidate.itertext()).strip():
                pub_el = candidate
                break
        published = parse_iso_or_rfc("".join(pub_el.itertext()) if pub_el is not None else "")
        if not published:
            published = "1970-01-01T00:00:00Z"
        if not title or not item_id:
            continue
        if item_id in seen:
            continue
        seen.add(item_id)
        raw_description = ""
        description = ""
        for name in ("description", "summary", "encoded", "content"):
            desc_el = first_child(element, name)
            if desc_el is not None:
                raw_description = "".join(desc_el.itertext())
                description = clean_text(raw_description)
                if description:
                    break
        item = {"id": item_id, "title": title, "url": link, "published": published, "haystack": title + " " + description}
        if detect_video_text(" ".join([title, link, raw_description])) or has_video_signals(element):
            item["has_video"] = True
        items.append(item)
    return items


VERSION_TOKEN_RE = re.compile(
    r"(?i)(?<![a-z0-9])v?(\d+\.\d+(?:\.\d+)?)(?:[-._]?(alpha|beta|rc|pre|preview|nightly|canary|dev|next|snapshot|experimental)\d*(?:[-._][a-z0-9]+)*)?"
)


def is_prerelease_release(title, url):
    tag = ""
    if "/releases/tag/" in (url or ""):
        tag = urllib.parse.unquote(url.rsplit("/tag/", 1)[-1])
    for text in (tag, title or ""):
        for match in VERSION_TOKEN_RE.finditer(text):
            if match.group(2):
                return True
    return False


def normalize_placeholder_text(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def is_empty_release_notes(title, url, notes):
    notes_text = clean_text(notes or "")
    if not notes_text:
        return True
    notes_norm = normalize_placeholder_text(notes_text)
    if not notes_norm:
        return True
    notes_body = notes_norm[len("release "):].strip() if notes_norm.startswith("release ") else notes_norm
    variants = set()
    raw_values = [title or ""]
    if "/releases/tag/" in (url or ""):
        tag = urllib.parse.unquote(url.rsplit("/tag/", 1)[-1])
        raw_values.append(tag)
        for prefix in ("rust-", "cli-rs-", "proto-", "process-daemon-"):
            if tag.lower().startswith(prefix):
                raw_values.append(tag[len(prefix):])
    for value in raw_values:
        if not value:
            continue
        variants.add(normalize_placeholder_text(value))
        for match in VERSION_TOKEN_RE.finditer(value):
            token = match.group(0)
            variants.add(normalize_placeholder_text(token))
            variants.add(normalize_placeholder_text(token[1:] if token[:1].lower() == "v" else token))
    placeholders = {
        "release", "no release notes", "no release notes provided", "no notes", "none", "na",
        "n a", "tbd", "placeholder", "automated release", "empty", "todo",
    }
    return notes_norm in variants or notes_body in variants or notes_norm in placeholders or notes_body in placeholders


def is_empty_prerelease(title, url, notes):
    return is_prerelease_release(title, url) and is_empty_release_notes(title, url, notes)


def sitemap_title(loc):
    path = urllib.parse.urlsplit(loc).path.rstrip("/")
    slug = urllib.parse.unquote(path.rsplit("/", 1)[-1]) if path else loc
    slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", slug)
    slug = re.sub(r"[-_]+", " ", slug).strip()
    if slug:
        slug = slug[0].upper() + slug[1:]
    return slug or loc


def parse_sitemap(data, source):
    try:
        root = ET.fromstring(data)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("invalid sitemap XML: %s" % exc)
    includes = source.get("include") or []
    excludes = source.get("exclude") or []
    items = []
    seen = set()
    for element in root.iter():
        if local_name(element.tag) != "url":
            continue
        loc_el = first_child(element, "loc")
        if loc_el is None:
            continue
        loc = "".join(loc_el.itertext()).strip()
        if not loc:
            continue
        if includes and not any(part in loc for part in includes):
            continue
        if excludes and any(part in loc for part in excludes):
            continue
        lastmod_el = first_child(element, "lastmod")
        lastmod = "".join(lastmod_el.itertext()).strip() if lastmod_el is not None else ""
        published = parse_iso_or_rfc(lastmod)
        if not published or loc in seen:
            continue
        seen.add(loc)
        items.append({"id": loc, "title": sitemap_title(loc), "url": loc, "published": published})
    return items


MONTH_DAY_RE = re.compile(r"^([A-Z][a-z]{2})\.?\s+(\d{1,2})$")


def parse_month_day_timestamp(value, now_local=None):
    value = clean_text(value or "")
    if not value:
        return None
    parsed = parse_iso_or_rfc(value)
    if parsed:
        return parsed
    match = MONTH_DAY_RE.match(value)
    if not match:
        return None
    now_local = now_local or datetime.now(TZ)
    year = now_local.year
    try:
        dt = datetime.strptime("%s %s %d" % (match.group(1), match.group(2), year), "%b %d %Y")
    except ValueError:
        return None
    if dt.date() > (now_local + timedelta(days=1)).date():
        dt = dt.replace(year=year - 1)
    return dt.strftime("%Y-%m-%dT00:00:00Z")


def parse_devopenai_blog(data, now_local=None):
    text = data.decode("utf-8", "replace")
    items = []
    seen = set()
    for match in re.finditer(r"<a\b([^>]*)>(.*?)</a>", text, re.S | re.I):
        attrs, inner = match.group(1), match.group(2)
        if "resource-item" not in attrs:
            continue
        href_match = re.search(r'href="([^"]+)"', attrs)
        if not href_match:
            continue
        href = href_match.group(1)
        if not href.startswith("/blog/") or "/blog/topic/" in href:
            continue
        title_match = re.search(r'line-clamp-2[^>]*>(.*?)</div>', inner, re.S)
        date_match = re.search(r'text-secondary[^>]*>\s*([^<]+?)\s*</div>', inner, re.S)
        if not title_match or not date_match:
            continue
        title = clean_text(title_match.group(1))
        published = parse_month_day_timestamp(date_match.group(1), now_local)
        url = urllib.parse.urljoin("https://developers.openai.com", href)
        if not title or not published or url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_devopenai_changelog(data):
    text = data.decode("utf-8", "replace")
    months = []
    for match in re.finditer(r"<h3[^>]*ChangelogSectionTitle[^>]*>\s*([A-Za-z]+),\s*(\d{4})\s*</h3>", text):
        months.append((match.start(), match.group(1), int(match.group(2))))
    entry_re = re.compile(
        r'<div class="grid grid-cols-\[3rem_1fr\] items-start gap-x-4 gap-y-2">(.*?)'
        r'(?=<div class="mt-5"><div class="grid grid-cols-\[3rem_1fr\]|<div class="mb-12">|<footer|</main>|$)',
        re.S,
    )
    raw_entries = []
    for match in entry_re.finditer(text):
        month_name = None
        year = None
        for position, name, month_year in months:
            if position < match.start():
                month_name, year = name, month_year
            else:
                break
        if not month_name:
            continue
        segment = match.group(1)
        date_match = re.search(r'_Badge_[^>]*data-variant="outline"[^>]*>([^<]+)</div>', segment)
        if not date_match:
            date_match = re.search(r'<div class="[^"]*_Badge_[^"]*"[^>]*>\s*([A-Z][a-z]{2} \d{1,2})\s*</div>', segment)
        if not date_match:
            continue
        date_text = clean_text(date_match.group(1))
        try:
            dt = datetime.strptime("%s %d" % (date_text, year), "%b %d %Y")
        except ValueError:
            continue
        published = dt.strftime("%Y-%m-%dT00:00:00Z")
        badges = []
        for badge_html in re.findall(r'<div class="[^"]*_Badge_[^"]*"[^>]*>(.*?)</div>', segment, re.S):
            badge = clean_text(re.sub(r"<[^>]+>", " ", badge_html))
            if badge and badge != date_text:
                badges.append(badge)
        content_match = re.search(r'<div class="[^"]*_MarkdownContent_[^"]*"[^>]*>(.*)', segment, re.S)
        content_text = clean_text(content_match.group(1)) if content_match else ""
        if not content_text:
            content_text = " / ".join(badges)
        title_prefix = " / ".join(badges)
        title = "%s: %s" % (title_prefix, content_text) if title_prefix else content_text
        if len(title) > 180:
            title = title[:177].rstrip() + "..."
        raw_entries.append({"date": published[:10], "badges": badges, "published": published, "title": title})
    counts = {}
    for entry in reversed(raw_entries):
        key = (entry["date"], tuple(entry["badges"]))
        ordinal = counts.get(key, 0)
        counts[key] = ordinal + 1
        entry["ordinal"] = ordinal
    items = []
    seen = set()
    base = "https://developers.openai.com/api/docs/changelog"
    for entry in raw_entries:
        badge_slug = re.sub(r"[^a-z0-9]+", "-", "-".join(entry["badges"]).lower()).strip("-")
        fragment = entry["date"] + ("-" + badge_slug if badge_slug else "") + "-" + str(entry["ordinal"])
        url = base + "#" + fragment
        if url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": entry["title"], "url": url, "published": entry["published"]})
    return items


def parse_openai_alignment(data):
    text = data.decode("utf-8", "replace")
    items = []
    seen = set()
    for match in re.finditer(r"<li\b[^>]*>(.*?)</li>", text, re.S | re.I):
        li = match.group(1)
        href_match = re.search(r'<a\b[^>]*href="([^"]+)"', li)
        if not href_match:
            continue
        href = html.unescape(href_match.group(1))
        url = urllib.parse.urljoin("https://openai.com", href)
        path = urllib.parse.urlsplit(url).path.rstrip("/")
        if not re.match(r"^/safety-alignment/(?:misalignment-reports/)?[^/]+$", path):
            continue
        if path == "/safety-alignment/misalignment-reports":
            continue
        time_match = re.search(r'<time[^>]*dateTime="([^"]+)"', li, re.I)
        title_match = re.search(r'<span[^>]*text-h5[^>]*>\s*<span>(.*?)</span>', li, re.S)
        if not time_match or not title_match:
            continue
        title = clean_text(title_match.group(1))
        published = parse_iso_or_rfc(time_match.group(1))
        if not title or not published or url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_aa_articles(data):
    text = data.decode("utf-8", "replace")
    items = []
    seen = set()
    for match in re.finditer(r'<a\b[^>]*href="(/articles/[^"#?]+)"[^>]*>(.*?)</a>', text, re.S | re.I):
        inner = match.group(2)
        heading = re.search(r"<h3[^>]*>(.*?)</h3>", inner, re.S)
        date_match = re.search(r"text-muted-foreground[^>]*>(.*?)</p>", inner, re.S)
        if not heading or not date_match:
            continue
        title = clean_text(heading.group(1))
        published = parse_iso_or_rfc(clean_text(date_match.group(1)))
        url = urllib.parse.urljoin("https://artificialanalysis.ai", html.unescape(match.group(1)))
        if not title or not published or url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_kimi_blog(data):
    text = data.decode("utf-8", "replace")
    pattern = re.compile(
        r'<a href="(/blog/[^"#?]+)" aria-label="([^"]*)"[^>]*>\s*</a>.*?'
        r'<h2 class="card-title[^"]*">(.*?)</h2>\s*'
        r'<p class="card-date[^"]*">(.*?)</p>',
        re.S,
    )
    items = []
    seen = set()
    for match in pattern.finditer(text):
        url = urllib.parse.urljoin("https://www.kimi.ai", match.group(1))
        title = clean_text(match.group(3))
        published = parse_iso_or_rfc(clean_text(match.group(4)))
        if not title or not published or url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_github_org_repos(data):
    records = json.loads(data.decode("utf-8", "replace"))
    if not isinstance(records, list):
        raise RuntimeError("invalid GitHub repositories payload")
    items = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        url = str(record.get("html_url") or "").strip()
        created = parse_iso_or_rfc(record.get("created_at") or "")
        if not url or not created or url in seen:
            continue
        full_name = str(record.get("full_name") or record.get("name") or url).strip()
        description = clean_text(record.get("description") or "")
        title = ("%s: %s" % (full_name, description)) if description else full_name
        seen.add(url)
        items.append({"id": url, "title": clean_text(title), "url": url, "published": created})
    return items


def parse_ai_tldr_primary(html_text, base_url):
    text = html_text or ""
    scope = None
    match = re.search(r'<ul[^>]*class="[^"]*\brls-links\b[^"]*"[^>]*>(.*?)</ul>', text, re.S | re.I)
    if match:
        scope = match.group(1)
    else:
        match = re.search(r'<section[^>]*class="[^"]*\brls-sources\b[^"]*"[^>]*>(.*?)</section>', text, re.S | re.I)
        if match:
            scope = match.group(1)
    if not scope:
        return ""
    for link in re.finditer(r'<a\b[^>]*href="([^"]+)"', scope, re.S | re.I):
        href = html.unescape(link.group(1)).strip()
        if not href or href.startswith("#") or href.startswith("mailto:"):
            continue
        full = urllib.parse.urljoin(base_url, href)
        parts = urllib.parse.urlsplit(full)
        if parts.scheme not in ("http", "https"):
            continue
        if parts.netloc.lower().endswith("ai-tldr.dev"):
            continue
        return full
    return ""


def resolve_ai_tldr_primary(url):
    if not url:
        return url
    try:
        data = fetch(url, tries=1, timeout=AI_TLDR_RESOLVE_TIMEOUT)
        primary = parse_ai_tldr_primary(data.decode("utf-8", "replace"), url)
        return primary or url
    except Exception:  # noqa: BLE001
        return url


def resolve_ai_tldr_links(new_items, cap=AI_TLDR_RESOLVE_CAP):
    pending = []
    for source, item in new_items:
        if source.get("resolve_links") and len(pending) < cap:
            pending.append(item)
    if not pending:
        return 0, 0
    resolved = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(pending))) as pool:
        futures = {pool.submit(resolve_ai_tldr_primary, item["url"]): item for item in pending}
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            try:
                primary = future.result()
            except Exception:  # noqa: BLE001
                primary = item["url"]
            if primary and primary != item["url"]:
                item["url"] = primary
                resolved += 1
    return resolved, len(pending)


def parse_anthropic(data):
    text = data.decode("utf-8", "replace")
    items = []
    seen = set()
    for article in re.findall(r"<article\b.*?</article>", text, re.S | re.I):
        heading = re.search(r"<h([23])\b[^>]*>(.*?)</h\1>", article, re.S | re.I)
        date = re.search(r"<time\b[^>]*>(.*?)</time>", article, re.S | re.I)
        if not heading or not date:
            continue
        title = clean_text(heading.group(2))
        published = parse_iso_or_rfc(clean_text(date.group(1)))
        if not title or not published:
            continue
        href = None
        for match in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', article, re.S | re.I):
            candidate, inner = match.group(1), clean_text(match.group(2))
            if candidate.startswith("#") or candidate.startswith("/search"):
                continue
            if title.lower() in inner.lower():
                href = candidate
                break
        if not href:
            continue
        url = urllib.parse.urljoin("https://www.anthropic.com", href)
        if url in seen:
            continue
        seen.add(url)
        item = {"id": url, "title": title, "url": url, "published": published}
        if detect_video_text(article):
            item["has_video"] = True
        items.append(item)
    return items


def parse_xai(data):
    text = data.decode("utf-8", "replace")
    items = []
    seen = set()
    chunks = re.findall(r"<article\b.*?</article>|<li\b.*?</li>", text, re.S | re.I)
    for chunk in chunks:
        date = re.search(r'<time\b[^>]*dateTime="([^"]+)"', chunk, re.I)
        heading = re.search(r"<h2\b[^>]*>(.*?)</h2>", chunk, re.S | re.I)
        link = re.search(r'href="(/news/[^"#?]+)"', chunk, re.I)
        if not (date and heading and link):
            continue
        title = clean_text(heading.group(1))
        published = parse_iso_or_rfc(date.group(1))
        if not title or not published:
            continue
        url = urllib.parse.urljoin("https://x.ai", link.group(1))
        if url in seen:
            continue
        seen.add(url)
        item = {"id": url, "title": title, "url": url, "published": published}
        if detect_video_text(chunk):
            item["has_video"] = True
        items.append(item)
    return items


def parse_hf_papers(data):
    records = json.loads(data.decode("utf-8", "replace"))
    items = []
    seen = set()
    for record in records:
        paper = record.get("paper") or {}
        paper_id = str(paper.get("id") or "").strip()
        if not paper_id:
            continue
        title = clean_text(record.get("title") or paper.get("title") or "")
        published = parse_iso_or_rfc(paper.get("publishedAt") or record.get("publishedAt") or "")
        if not title or not published:
            continue
        url = "https://huggingface.co/papers/" + paper_id
        if url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_hf_trending(data, kind, top_n):
    records = json.loads(data.decode("utf-8", "replace"))
    records = [record for record in records if record.get("id")]
    records.sort(key=lambda record: float(record.get("trendingScore") or 0), reverse=True)
    items = []
    base = "https://huggingface.co/spaces/" if kind == "space" else "https://huggingface.co/"
    for record in records[:top_n]:
        item_id = str(record.get("id")).strip()
        title = clean_text(item_id)
        url = base + item_id
        published = parse_iso_or_rfc(record.get("createdAt") or "")
        if not published:
            continue
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_github_trending(data):
    text = data.decode("utf-8", "replace")
    repos = []
    seen_repos = set()
    for article in re.findall(r"<article\b.*?</article>", text, re.S | re.I):
        match = re.search(r'<h2\b[^>]*>.*?<a\b[^>]*href="/([^"/]+/[^"/]+)"', article, re.S | re.I)
        if not match:
            continue
        full_name = match.group(1).strip()
        if full_name.count("/") != 1 or full_name in seen_repos:
            continue
        desc_match = re.search(r'<p\b[^>]*class="[^"]*col-9[^"]*"[^>]*>(.*?)</p>', article, re.S | re.I)
        description = clean_text(desc_match.group(1)) if desc_match else ""
        seen_repos.add(full_name)
        repos.append({"full_name": full_name, "description": description})
    meta = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch_github_repo, repo["full_name"]): repo["full_name"] for repo in repos}
        for future in concurrent.futures.as_completed(futures):
            full_name = futures[future]
            try:
                meta[full_name] = future.result()
            except Exception as exc:  # noqa: BLE001
                log("warning: GitHub API failed for %s: %s" % (full_name, exc))
    items = []
    for repo in repos:
        full_name = repo["full_name"]
        info = meta.get(full_name) or {}
        description = clean_text(info.get("description") or repo["description"])
        topics = info.get("topics") or []
        searchable = " ".join([description] + [str(topic) for topic in topics])
        if not AI_RE.search(searchable):
            continue
        published = parse_iso_or_rfc(info.get("created_at") or info.get("pushed_at") or "")
        if not published:
            published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = ("%s: %s" % (full_name, description)) if description else full_name
        url = "https://github.com/" + full_name
        items.append({"id": url, "title": clean_text(title), "url": url, "published": published})
    return items


def parse_source(source, data):
    parser = source["parser"]
    if parser == "feed":
        items = parse_feed(data, source)
        is_release_feed = bool(source.get("release_feed")) or source.get("url", "").rstrip("/").endswith("/releases.atom")
        if source.get("ai_filter"):
            items = [item for item in items if AI_RE.search(item.get("haystack") or item.get("title") or "")]
        newest_n = source.get("newest_n")
        if newest_n:
            items.sort(key=lambda item: item.get("published") or "", reverse=True)
            items = items[:newest_n]
        for item in items:
            if is_release_feed:
                haystack = item.get("haystack") or ""
                title = item.get("title") or ""
                notes = haystack[len(title):].strip() if haystack.startswith(title) else haystack
                if is_empty_prerelease(title, item.get("url") or "", notes):
                    item["webhook_exclude"] = "empty_prerelease"
            item.pop("haystack", None)
        return items
    if parser == "anthropic":
        return parse_anthropic(data)
    if parser == "xai":
        return parse_xai(data)
    if parser == "hf_papers":
        return parse_hf_papers(data)
    if parser == "hf_models":
        return parse_hf_trending(data, "model", source.get("top_n", 10))
    if parser == "hf_spaces":
        return parse_hf_trending(data, "space", source.get("top_n", 10))
    if parser == "github_trending":
        return parse_github_trending(data)
    if parser == "github_org_repos":
        return parse_github_org_repos(data)
    if parser == "sitemap":
        return parse_sitemap(data, source)
    if parser == "devopenai_blog":
        return parse_devopenai_blog(data)
    if parser == "devopenai_changelog":
        return parse_devopenai_changelog(data)
    if parser == "openai_alignment":
        return parse_openai_alignment(data)
    if parser == "aa_articles":
        return parse_aa_articles(data)
    if parser == "kimi_blog":
        return parse_kimi_blog(data)
    raise ValueError("unknown parser: " + parser)


def collect():
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(fetch, source["url"]): source for source in SOURCES}
        for future in concurrent.futures.as_completed(futures):
            source = futures[future]
            try:
                items = parse_source(source, future.result())
                results.append((source, items, None))
            except Exception as exc:  # noqa: BLE001
                results.append((source, [], str(exc)))
    order = {source["key"]: index for index, source in enumerate(SOURCES)}
    results.sort(key=lambda row: order[row[0]["key"]])
    return results


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"version": 1, "sources": {}, "daily_counts": {}}
    with open(STATE_PATH, encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        return {"version": 1, "sources": {}, "daily_counts": {}}
    state.setdefault("version", 1)
    if not isinstance(state.get("sources"), dict):
        state["sources"] = {}
    if not isinstance(state.get("daily_counts"), dict):
        state["daily_counts"] = {}
    return state


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    temp_path = STATE_PATH + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, STATE_PATH)


def make_line(source_name, item, seen_local, kind):
    if kind not in KINDS:
        raise ValueError("bad kind: " + str(kind))
    title = clean_text(item["title"])
    url = item["url"].replace(" ", "%20")
    published = item["published"]
    line = "- %s +07 | %s | %s | %s | published %s | kind %s" % (seen_local.strftime("%H:%M"), source_name, title, url, published, kind)
    if item.get("has_video") is True:
        line += " | has_video: true"
    return line


def line_signature(line):
    parts = line.split(" | ")
    if len(parts) >= 5:
        return (parts[1].strip(), parts[3].strip())
    return (line,)


def run_git(args, cwd=None, timeout=120):
    proc = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args[:3]), (proc.stdout or "").strip()[:400]))
    return proc.stdout


def push_vault_lines(lines, date_str):
    if not lines:
        return []
    if DRY_RUN:
        log("[dry-run] would write %d line(s) to vault 00-inbox/bots/daily/%s-radar.md:" % (len(lines), date_str))
        for line in lines:
            log("[dry-run] " + line)
        return list(lines)
    last_error = None
    for attempt in range(1, 5):
        temp_dir = tempfile.mkdtemp(prefix="radar-vault-")
        try:
            run_git(["clone", "--depth", "1", "--quiet", VAULT_REPO, temp_dir], timeout=180)
            rel_path = os.path.join("00-inbox", "bots", "daily", "%s-radar.md" % date_str)
            target = os.path.join(temp_dir, rel_path)
            existing = []
            if os.path.exists(target):
                with open(target, encoding="utf-8") as handle:
                    existing = [line.rstrip("\n") for line in handle if line.strip()]
            signatures = {line_signature(line) for line in existing}
            missing = []
            for line in lines:
                signature = line_signature(line)
                if signature not in signatures:
                    signatures.add(signature)
                    missing.append(line)
            if not missing:
                log("vault: lines already present in %s; nothing to push" % rel_path)
                return []
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "a", encoding="utf-8") as handle:
                for line in missing:
                    handle.write(line + "\n")
            run_git(["-C", temp_dir, "add", rel_path])
            run_git(["-C", temp_dir, "commit", "-m", "radar: add %d hit(s) for %s" % (len(missing), date_str)])
            run_git(["-C", temp_dir, "push", "--quiet", "origin", "HEAD:main"], timeout=180)
            log("vault: pushed %d hit(s) to %s" % (len(missing), rel_path))
            return missing
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            log("vault push attempt %d failed: %s" % (attempt, exc))
            time.sleep(min(3 * attempt, 10))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
    raise RuntimeError("vault push failed after retries: %s" % last_error)


def utc_stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_stamp(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def normalize_story_url(url):
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except Exception:  # noqa: BLE001
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    pairs = []
    for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        lower = key.lower()
        if lower.startswith("utm_") or lower in ("fbclid", "gclid", "mc_cid", "mc_eid"):
            continue
        pairs.append((key, value))
    pairs.sort()
    return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, urllib.parse.urlencode(pairs), ""))


def normalize_story_title(title):
    text = clean_text(title or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def story_signatures(item):
    signatures = []
    url = normalize_story_url(item.get("url") or "")
    if url:
        signatures.append("u:" + url)
    title = normalize_story_title(item.get("title") or "")
    if len(title) >= 30 and len(title.split()) >= 5:
        signatures.append("t:" + title)
    return signatures


def prune_sent_stories(stories, now_utc):
    if not isinstance(stories, dict):
        return {}
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    cutoff = now_utc.astimezone(timezone.utc) - timedelta(minutes=STORY_DEDUPE_WINDOW_MINUTES)
    kept = {}
    for key, stamp in stories.items():
        when = parse_utc_stamp(stamp)
        if when is not None and when >= cutoff:
            kept[key] = stamp
    return kept


def webhook_exclusion_reason(source, item):
    if source.get("kind") == "roundup":
        return "roundup"
    reason = item.get("webhook_exclude")
    if reason:
        return reason
    return ""


def covered_seen_urls(sources_state, results=None):
    covered = set()
    if not isinstance(sources_state, dict):
        return covered
    baseline_by_key = {}
    for key, entry in sources_state.items():
        if not isinstance(entry, dict):
            continue
        seen = entry.get("seen")
        if not isinstance(seen, dict):
            continue
        baseline = entry.get("baseline_seen")
        baseline = baseline if isinstance(baseline, dict) else {}
        baseline_by_key[key] = baseline
        for item_id in seen:
            if item_id in baseline:
                continue
            url = normalize_story_url(item_id)
            if url:
                covered.add(url)
    if results:
        for source, items, error in results:
            if error:
                continue
            key = source.get("key")
            entry = sources_state.get(key)
            if not isinstance(entry, dict) or not isinstance(entry.get("seen"), dict):
                continue
            seen = entry["seen"]
            baseline = baseline_by_key.get(key, {})
            for item in items:
                item_id = item.get("id")
                if item_id in seen and item_id not in baseline:
                    url = normalize_story_url(item.get("url") or "")
                    if url:
                        covered.add(url)
    return covered


def filter_webhook_lines(lines, line_items, sent_stories, covered_urls=None, stats=None):
    stats = stats if isinstance(stats, dict) else {}
    all_other_sigs = set()
    for line in lines:
        meta = line_items.get(line)
        if not meta or meta[0].get("ai_tldr"):
            continue
        all_other_sigs.update(story_signatures(meta[1]))
    excluded_reasons = {}
    candidates = []
    for line in lines:
        meta = line_items.get(line)
        reason = webhook_exclusion_reason(meta[0], meta[1]) if meta else ""
        if reason:
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
            continue
        candidates.append(line)
    protected = set()
    for line in candidates:
        meta = line_items.get(line)
        if meta and not meta[0].get("story_dedupe") and not meta[0].get("ai_tldr"):
            protected.update(story_signatures(meta[1]))
    seen = set(sent_stories)
    seen.update(protected)
    ai_seen = set(sent_stories)
    ai_seen.update(all_other_sigs)
    if covered_urls:
        for url in covered_urls:
            ai_seen.add("u:" + url)
    kept = []
    deduped = 0
    for line in candidates:
        meta = line_items.get(line)
        if meta and meta[0].get("ai_tldr"):
            signatures = story_signatures(meta[1])
            if any(signature in ai_seen for signature in signatures):
                deduped += 1
                continue
            ai_seen.update(signatures)
            kept.append(line)
            continue
        if meta and meta[0].get("story_dedupe"):
            signatures = story_signatures(meta[1])
            if any(signature in seen for signature in signatures):
                deduped += 1
                continue
            seen.update(signatures)
        kept.append(line)
    excluded_total = sum(excluded_reasons.values())
    stats["excluded"] = excluded_total
    stats["excluded_reasons"] = excluded_reasons
    stats["deduped"] = deduped
    return kept, excluded_total + deduped


def record_sent_stories(sent_stories, lines, line_items, stamp):
    for line in lines:
        meta = line_items.get(line)
        if not meta:
            continue
        for signature in story_signatures(meta[1]):
            sent_stories[signature] = stamp


def heartbeat_due(last_webhook_at, now_utc):
    last = parse_utc_stamp(last_webhook_at)
    if last is None:
        return True
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    elapsed = now_utc.astimezone(timezone.utc) - last
    if elapsed < timedelta(0):
        return False
    return elapsed >= timedelta(minutes=HEARTBEAT_INTERVAL_MINUTES)


def mark_webhook_attempt(state):
    state[LAST_WEBHOOK_KEY] = utc_stamp(datetime.now(timezone.utc))


def post_webhook(radar_rel_path, lines, heartbeat=False):
    if not heartbeat and not lines:
        return False
    label = "heartbeat webhook" if heartbeat else "webhook"
    if DRY_RUN:
        log("[dry-run] would send %s" % label)
        return False
    url = os.environ.get("GROK_RADAR_WEBHOOK_URL", "").strip()
    key = os.environ.get("GROK_RADAR_WEBHOOK_KEY", "").strip()
    if not url:
        log("webhook not configured")
        return False
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ai-news-radar/1.0 (+https://github.com/im-khang/ai-news-radar)",
    }
    if key:
        headers["Authorization"] = "Bearer " + key
    if heartbeat:
        payload = json.dumps({"radar_file": radar_rel_path, "lines": [], "heartbeat": True}).encode("utf-8")
    else:
        payload = json.dumps({"radar_file": radar_rel_path, "lines": lines}).encode("utf-8")
    for attempt in range(2):
        try:
            request = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers=headers,
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                status = response.status
            if status == 200:
                log("%s: HTTP 200" % label)
                return True
            log("%s: HTTP %s" % (label, status))
            return "attempted"
        except urllib.error.HTTPError as exc:
            log("%s: HTTP %s" % (label, exc.code))
            return "attempted"
        except Exception:  # noqa: BLE001
            if attempt == 0:
                time.sleep(2)
                continue
            log("%s: network error after retry" % label)
            return "attempted"
    return "attempted"


def is_fresh_item(item, mode, now_local, now_utc):
    if mode == "none":
        return True
    published = str(item.get("published") or "")
    if mode == "date":
        item_date = published[:10]
        today = now_local.strftime("%Y-%m-%d")
        yesterday = (now_local - timedelta(days=1)).strftime("%Y-%m-%d")
        return item_date in (today, yesterday)
    try:
        published_at = datetime.strptime(published, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return False
    return published_at >= now_utc - timedelta(hours=24)


def main():
    now_local = datetime.now(TZ)
    now_utc = datetime.now(timezone.utc)
    date_str = now_local.strftime("%Y-%m-%d")
    state = load_state()
    sources_state = state["sources"]
    daily_counts = state["daily_counts"]
    raw_sent_stories = state.get(SENT_STORIES_KEY)
    sent_stories = prune_sent_stories(raw_sent_stories, now_utc)
    stories_pruned = raw_sent_stories is not None and sent_stories != raw_sent_stories
    results = collect()

    failed = [source["key"] for source, _items, error in results if error]
    ok_count = sum(1 for _source, _items, error in results if not error)
    if ok_count == 0:
        log("all sources failed; nothing updated")
        return 1

    new_items = []
    seen_updates = []
    baseline_counts = {}
    counts = {}
    skipped_by_cap = {}
    stale_skipped = {}
    flood_guarded = {}
    meta_dirty = False
    for source, items, error in results:
        key = source["key"]
        if error:
            log("warning: %s failed: %s" % (key, error))
            continue
        if source.get("first_seen"):
            for item in items:
                if not item.get("published"):
                    item["published"] = utc_stamp(now_utc)
        counts[key] = len(items)
        if not items:
            log("warning: %s parsed 0 items" % key)
            continue
        entry = sources_state.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("seen"), dict):
            seen = {item["id"]: item["published"] for item in items}
            new_entry = {"seen": seen, "baseline_seen": dict(seen)}
            if source.get("page_guard"):
                new_entry["item_count"] = len(items)
            sources_state[key] = new_entry
            baseline_counts[key] = len(items)
            continue
        previous_count = entry.get("item_count")
        if (
            source.get("page_guard")
            and isinstance(previous_count, int)
            and previous_count >= 2
            and len(items) < max(2, previous_count // 2)
        ):
            log("warning: %s item count dropped from %d to %d; skipped" % (key, previous_count, len(items)))
            continue
        if source.get("page_guard") and entry.get("item_count") != len(items):
            entry["item_count"] = len(items)
            meta_dirty = True
        seen = entry["seen"]
        all_new = [item for item in items if item["id"] not in seen]
        if not all_new:
            continue
        mode = source.get("freshness", "exact")
        fresh = []
        stale = 0
        for item in all_new:
            if is_fresh_item(item, mode, now_local, now_utc):
                fresh.append(item)
            else:
                stale += 1
        if stale:
            stale_skipped[key] = stale
        if fresh and source.get("page_guard"):
            new_count = len(fresh)
            total_count = len(items)
            if (
                new_count > FLOOD_GUARD_MAX_NEW
                or (total_count >= 3 and new_count == total_count and new_count >= 3)
                or new_count > max(3, total_count // 3)
            ):
                flood_guarded[key] = new_count
                fresh = []
        if fresh:
            cap = source.get("daily_cap")
            if cap:
                day = daily_counts.get(key)
                if not isinstance(day, dict) or day.get("date") != date_str:
                    day = {"date": date_str, "count": 0}
                used = int(day.get("count", 0) or 0)
                remaining = max(0, int(cap) - used)
                take = fresh[:remaining]
                skipped = fresh[remaining:]
                if take:
                    day["count"] = used + len(take)
                    daily_counts[key] = day
                if skipped:
                    skipped_by_cap[key] = len(skipped)
                new_items.extend((source, item) for item in take)
            else:
                new_items.extend((source, item) for item in fresh)
        seen_updates.extend((source, item) for item in all_new)

    for key, skipped_count in flood_guarded.items():
        log("warning: %s flood guard skipped %d new item(s)" % (key, skipped_count))
    resolved_links, attempted_links = resolve_ai_tldr_links(new_items)
    if attempted_links:
        log("ai-tldr: resolved %d/%d primary link(s)" % (resolved_links, attempted_links))

    lines = []
    line_items = {}
    for source, item in new_items:
        line = make_line(source["name"], item, now_local, source["kind"])
        lines.append(line)
        line_items[line] = (source, item)

    if TEST_HIT:
        test_item = {
            "title": "Forced test hit (remove after test)",
            "url": "https://github.com/im-khang/ai-news-radar/actions",
            "published": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        lines.append(make_line("radar test", test_item, now_local, "lab"))

    log("checked %d/%d sources: %s" % (ok_count, len(SOURCES), ", ".join("%s=%d" % (k, counts.get(k, 0)) for k in [s["key"] for s in SOURCES] if k in counts)))
    if failed:
        log("failed sources: " + ", ".join(failed))
    if baseline_counts:
        log("baseline recorded (no hits): " + ", ".join("%s=%d" % (k, v) for k, v in baseline_counts.items()))
    if skipped_by_cap:
        log("daily cap reached, skipped and marked seen: " + ", ".join("%s=%d" % (k, v) for k, v in skipped_by_cap.items()))
    if stale_skipped:
        log("stale skipped and marked seen: " + ", ".join("%s=%d" % (k, v) for k, v in stale_skipped.items()))
    log("new items: %d" % len(new_items))

    state_dirty = bool(baseline_counts or seen_updates or stories_pruned or meta_dirty)
    if stories_pruned:
        state[SENT_STORIES_KEY] = sent_stories
    radar_rel_path = "00-inbox/bots/daily/%s-radar.md" % date_str
    webhook_attempted = False
    webhook_ready = True

    if lines:
        try:
            appended = push_vault_lines(lines, date_str)
        except Exception as exc:  # noqa: BLE001
            log("error: " + str(exc))
            return 1
        for line in lines:
            log("hit: " + line)
        if appended and not DRY_RUN:
            filter_stats = {}
            webhook_lines, _dropped = filter_webhook_lines(
                appended,
                line_items,
                sent_stories,
                covered_seen_urls(sources_state, results),
                filter_stats,
            )
            if filter_stats.get("excluded"):
                reasons = ", ".join("%s=%d" % (name, count) for name, count in sorted(filter_stats.get("excluded_reasons", {}).items()))
                log("webhook exclusions: %d line(s) kept in vault only (%s)" % (filter_stats["excluded"], reasons))
            if filter_stats.get("deduped"):
                log("story dedupe: %d repeat(s) kept in vault, skipped webhook" % filter_stats["deduped"])
            if webhook_lines:
                result = post_webhook(radar_rel_path, webhook_lines)
                if result:
                    webhook_attempted = True
                    mark_webhook_attempt(state)
                    state_dirty = True
                    if result is True:
                        record_sent_stories(sent_stories, webhook_lines, line_items, state[LAST_WEBHOOK_KEY])
                        state[SENT_STORIES_KEY] = sent_stories
                else:
                    webhook_ready = False

    if webhook_ready and not webhook_attempted and heartbeat_due(state.get(LAST_WEBHOOK_KEY), now_utc):
        if DRY_RUN:
            log("[dry-run] heartbeat webhook due (not sent)")
        elif post_webhook(radar_rel_path, [], heartbeat=True):
            mark_webhook_attempt(state)
            state_dirty = True

    if DRY_RUN:
        if lines or state_dirty:
            log("[dry-run] state not written")
        return 0

    for source, item in seen_updates:
        entry = sources_state.setdefault(source["key"], {"seen": {}})
        entry.setdefault("seen", {})[item["id"]] = item["published"]
    if state_dirty:
        save_state(state)
        log("state updated: %s" % STATE_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
