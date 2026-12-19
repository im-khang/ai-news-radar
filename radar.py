#!/usr/bin/env python3
"""Official AI news radar: checks feeds and pages without AI and logs new items to the vault."""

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

FEEDS = [
    {"key": "claude-code", "name": "Claude Code releases", "url": "https://github.com/anthropics/claude-code/releases.atom", "kind": "atom"},
    {"key": "codex", "name": "Codex releases", "url": "https://github.com/openai/codex/releases.atom", "kind": "atom"},
    {"key": "openai", "name": "OpenAI news", "url": "https://openai.com/news/rss.xml", "kind": "rss"},
    {"key": "deepmind", "name": "Google DeepMind blog", "url": "https://deepmind.google/blog/rss.xml", "kind": "rss"},
    {"key": "googleai", "name": "Google AI blog", "url": "https://blog.google/technology/ai/rss/", "kind": "rss"},
    {"key": "mistral", "name": "Mistral news", "url": "https://mistral.ai/news/rss", "kind": "rss"},
]

PAGES = [
    {"key": "anthropic", "name": "Anthropic news", "url": "https://www.anthropic.com/news", "kind": "anthropic"},
    {"key": "xai", "name": "xAI news", "url": "https://x.ai/news", "kind": "xai"},
]

ALL_SOURCES = FEEDS + PAGES


def log(message):
    print(message, flush=True)


def fetch(url, tries=3, timeout=30):
    last = None
    headers = {
        "User-Agent": "ai-news-radar/1.0 (+https://github.com/im-khang/ai-news-radar)",
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
    }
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
        for name in ("pubdate", "published", "updated", "date"):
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
        items.append({"id": item_id, "title": title, "url": link, "published": published})
    return items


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
        items.append({"id": url, "title": title, "url": url, "published": published})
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
        items.append({"id": url, "title": title, "url": url, "published": published})
    return items


def parse_source(source, data):
    kind = source["kind"]
    if kind in ("atom", "rss"):
        return parse_feed(data, source)
    if kind == "anthropic":
        return parse_anthropic(data)
    if kind == "xai":
        return parse_xai(data)
    raise ValueError("unknown source kind: " + kind)


def collect():
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch, source["url"]): source for source in ALL_SOURCES}
        for future in concurrent.futures.as_completed(futures):
            source = futures[future]
            try:
                items = parse_source(source, future.result())
                results.append((source, items, None))
            except Exception as exc:  # noqa: BLE001
                results.append((source, [], str(exc)))
    order = {source["key"]: index for index, source in enumerate(ALL_SOURCES)}
    results.sort(key=lambda row: order[row[0]["key"]])
    return results


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"version": 1, "sources": {}}
    with open(STATE_PATH, encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        return {"version": 1, "sources": {}}
    state.setdefault("version", 1)
    if not isinstance(state.get("sources"), dict):
        state["sources"] = {}
    return state


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    temp_path = STATE_PATH + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, STATE_PATH)


def make_line(source_name, item, seen_local):
    title = clean_text(item["title"])
    url = item["url"].replace(" ", "%20")
    published = item["published"]
    return "- %s +07 | %s | %s | %s | published %s" % (seen_local.strftime("%H:%M"), source_name, title, url, published)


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
        return
    if DRY_RUN:
        log("[dry-run] would write %d line(s) to vault 00-inbox/bots/daily/%s-radar.md:" % (len(lines), date_str))
        for line in lines:
            log("[dry-run] " + line)
        return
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
                return
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "a", encoding="utf-8") as handle:
                for line in missing:
                    handle.write(line + "\n")
            run_git(["-C", temp_dir, "add", rel_path])
            run_git(["-C", temp_dir, "commit", "-m", "radar: add %d hit(s) for %s" % (len(missing), date_str)])
            run_git(["-C", temp_dir, "push", "--quiet", "origin", "HEAD:main"], timeout=180)
            log("vault: pushed %d hit(s) to %s" % (len(missing), rel_path))
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            log("vault push attempt %d failed: %s" % (attempt, exc))
            time.sleep(min(3 * attempt, 10))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
    raise RuntimeError("vault push failed after retries: %s" % last_error)


def main():
    now_local = datetime.now(TZ)
    now_utc = datetime.now(timezone.utc)
    date_str = now_local.strftime("%Y-%m-%d")
    state = load_state()
    sources_state = state["sources"]
    results = collect()

    failed = [source["key"] for source, _items, error in results if error]
    ok_count = sum(1 for _source, _items, error in results if not error)
    if ok_count == 0:
        log("all sources failed; nothing updated")
        return 1

    new_items = []
    baseline_counts = {}
    counts = {}
    for source, items, error in results:
        key = source["key"]
        if error:
            log("warning: %s failed: %s" % (key, error))
            continue
        counts[key] = len(items)
        entry = sources_state.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("seen"), dict):
            seen = {item["id"]: item["published"] for item in items}
            sources_state[key] = {"seen": seen}
            baseline_counts[key] = len(items)
            continue
        seen = entry["seen"]
        for item in items:
            if item["id"] not in seen:
                new_items.append((source, item))

    lines = []
    for source, item in new_items:
        lines.append(make_line(source["name"], item, now_local))

    test_line = None
    if TEST_HIT:
        test_item = {
            "title": "Forced test hit (remove after test)",
            "url": "https://github.com/im-khang/ai-news-radar/actions",
            "published": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        test_line = make_line("radar test", test_item, now_local)
        lines.append(test_line)

    log("checked %d/%d sources: %s" % (ok_count, len(ALL_SOURCES), ", ".join("%s=%d" % (k, counts.get(k, 0)) for k in [s["key"] for s in ALL_SOURCES] if k in counts)))
    if failed:
        log("failed sources: " + ", ".join(failed))
    if baseline_counts:
        log("baseline recorded (no hits): " + ", ".join("%s=%d" % (k, v) for k, v in baseline_counts.items()))
    log("new items: %d" % len(new_items))

    if lines:
        try:
            push_vault_lines(lines, date_str)
        except Exception as exc:  # noqa: BLE001
            log("error: " + str(exc))
            return 1
        for line in lines:
            log("hit: " + line)

    if DRY_RUN:
        if lines or baseline_counts or new_items:
            log("[dry-run] state not written")
        return 0

    for source, item in new_items:
        entry = sources_state.setdefault(source["key"], {"seen": {}})
        entry.setdefault("seen", {})[item["id"]] = item["published"]
    if baseline_counts or new_items:
        save_state(state)
        log("state updated: %s" % STATE_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
