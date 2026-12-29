"""Public, read-only evidence for the local review sources."""

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from radar import SOURCES, normalize_story_url, story_signatures

AUTHORS = {"OpenAIDevs": "1633874951508721686", "poteto": "2832427459"}
WATCH = {
    "sama": "1605", "sundarpichai": "14130366", "karpathy": "33836629",
    "satyanadella": "20571756", "lexfridman": "427089628", "AndrewYNg": "216939636",
    "naval": "745273", "demishassabis": "1482581556", "DarioAmodei": "874126509245476864",
    "mustafasuleyman": "2314443930",
}
IDENTITIES = AUTHORS | WATCH
UNIT = 130  # micro-USD
ENDPOINT = "/x/user-tweets"
MONID = str(Path.home() / ".local/bin/monid")
SAFE_ENV = {k: os.environ[k] for k in ("HOME", "TMPDIR") if k in os.environ}
SAFE_ENV["PATH"] = f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin"
GH = "/opt/homebrew/bin/gh"
POST = re.compile(r"https://(?:www\.)?(?:twitter|x)\.com/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{17,19})")
RUN = re.compile("[a-zA-Z0-9_-]{10,120}")
WINDOW = 300
CREATE_WINDOW = 30


def require(ok):
    if not ok:
        raise ValueError("hold")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(data):
    return json.loads(data, object_pairs_hook=unique, parse_float=Decimal)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def seconds(ts):
    require(isinstance(ts, str) and ts.endswith("Z"))
    return datetime.fromisoformat(ts[:-1] + "+00:00").timestamp()


def budget(deadline, cap):
    left = min(cap, deadline - time.monotonic())
    if left < 0.4:
        raise TimeoutError
    return left


def command(args, deadline, cap):
    return subprocess.run(args, env=SAFE_ENV, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=budget(deadline, cap), check=True).stdout


def fx(path, deadline):
    require(re.fullmatch(r"profile/(" + "|".join(IDENTITIES) + r")/statuses\?count=20|status/[1-9][0-9]{17,19}", path))
    raw = command(["/usr/bin/curl", "-q", "--silent", "--show-error", "--proto", "=https",
                   "--max-time", "5", "--max-filesize", "5000000", "-A", "curl/8.7.1",
                   "-w", "\n%{http_code}\n%header{date}\n%header{age}",
                   "https://api.fxtwitter.com/2/" + path], deadline, 5.5)
    payload, http, date, age = raw.rsplit(b"\n", 3)
    if http != b"200":
        raise ConnectionError(int(http))
    require(0 <= int(age or b"0") <= 120)
    require(-30 <= time.time() - parsedate_to_datetime(date.decode()).timestamp() <= 120)
    obj = decode(payload)
    require(obj["code"] == 200)
    return obj


def identity(name, row, paid=False):
    ident = row["id"]
    match = POST.fullmatch(row["url"])
    require(isinstance(ident, str) and match and match[2] == ident and match[1].lower() == name.lower())
    if paid:
        require(row["author"].lower() == name.lower())
        require(all(type(row[k]) is bool for k in ("is_reply", "is_retweet", "is_quote")))
        require(not row["is_reply"] and not row["is_retweet"] and
                not row.get("in_reply_to_id") and not row.get("in_reply_to_user"))
        created = seconds(row["created"])
        quote = row["is_quote"]
    else:
        author = row["author"]
        require(author["screen_name"].lower() == name.lower() and author["id"] == IDENTITIES[name])
        require(author["protected"] is False and row["type"] == "status")
        require(row["replying_to"] is None and row["reposted_by"] is None)
        created = row["created_timestamp"]
        require(type(created) is int and parsedate_to_datetime(row["created_at"]).timestamp() == created)
        quote = row.get("quote") is not None
    # Cross-check second precision from both readers against the original ID.
    stamp = ((int(ident) >> 22) + 1288834974657) / 1000
    require(int(stamp) == created and stamp <= time.time())
    return {"author": name, "id": ident, "created": stamp, "quote": quote}


def posts(name, rows, floor, paid=False):
    require(isinstance(rows, list) and 0 < len(rows) <= 100)
    parsed = {}
    for row in rows:
        try:
            item = identity(name, row, paid)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        require(item["id"] not in parsed or parsed[item["id"]] == item)
        parsed[item["id"]] = item
    require(parsed and max(map(int, parsed)) >= int(floor))
    return list(parsed.values())


def timeline(name, floor, deadline):
    return posts(name, fx("profile/" + name + "/statuses?count=20", deadline)["results"], floor)


def url_key(url):
    canonical = normalize_story_url(url)
    if not canonical:
        return set()
    keys = {digest("u:" + canonical)}
    parts = urlsplit(canonical)
    match = re.fullmatch(r"/(?:\w{1,15}|i/web)/status/([1-9][0-9]{17,19})(?:/(?:photo|video)/\d+)?", parts.path)
    if match and parts.netloc in {"x.com", "twitter.com", "mobile.twitter.com"}:
        keys.add(digest("x:" + match[1]))
    match = re.fullmatch(r"/([^/]+/[^/]+)/releases/tag/(.+)", parts.path)
    if match and parts.netloc == "github.com":
        repo = match[1].lower()
        if repo == "sst/opencode":
            repo = "anomalyco/opencode"
        keys.add(digest("release:" + repo + "/" + match[2]))
    return keys


def seen_keys(source, key):
    if key.startswith(("https://", "http://")):
        return url_key(key)
    # Release feeds store Atom IDs, not the public URL printed in a post.
    match = re.fullmatch(r"tag:github.com,2008:Repository/[0-9]+/(.+)", key)
    if match:
        base = source["url"].removesuffix(".atom")
        return url_key(base + "/tag/" + quote(match[1]))
    if source["key"] == "apple-ml" and re.fullmatch(r"[\w-]+", key):
        return url_key("https://machinelearning.apple.com/research/" + key)
    return set()


def signatures(title, url):
    return url_key(url) | {digest(s) for s in story_signatures({"title": title, "url": url})}


def readback(item, deadline):
    """Only an independent public status response supplies origin and evidence."""
    name, ident = item["author"], item["id"]
    row = fx("status/" + ident, deadline)["status"]
    require(identity(name, row) == item)
    text = row["text"]
    require(isinstance(text, str) and text.strip() and not row.get("article"))
    keys = signatures(text, row["url"])
    stories = keys - url_key(row["url"])
    origin = ident
    if item["quote"]:
        source = row["quote"]
        match = POST.fullmatch(source["url"])
        require(match and match[2] == source["id"] and match[1].lower() == source["author"]["screen_name"].lower())
        require(source["id"] != ident)
        origin = source["id"]
        quoted = signatures(source["text"], source["url"])
        keys.update(quoted)
        stories.update(quoted - url_key(source["url"]))
    for status in (row, row.get("quote") or {}):
        for facet in status.get("raw_text", {}).get("facets", []):
            if facet["type"] in ("link", "url"):
                url = facet["replacement"]
                require(urlsplit(url).scheme in ("http", "https") and urlsplit(url).hostname != "t.co")
                keys.update(url_key(url))
        for url in re.findall(r"https?://[^\s<>]+", status.get("text", "")):
            keys.update(url_key(url.rstrip(".,!);")))
    return {**item, "url": f"https://x.com/{name}/status/{ident}", "origin": origin,
            "stories": sorted(stories), "text_sha256": digest(text), "keys": sorted(keys)}


def main_keys(deadline):
    state = decode(command([GH, "api", "-H", "Accept: application/vnd.github.raw+json",
                            "repos/im-khang/ai-news-radar/contents/state/seen.json?ref=main"], deadline, 6))
    require(len(SOURCES) == 75 and isinstance(state["sent_stories"], dict))
    keys = set()
    for sig in state["sent_stories"]:
        keys.add(digest(sig))
        if sig.startswith("u:"):
            keys.update(url_key(sig[2:]))
    for source in SOURCES:
        seen = state["sources"][source["key"]]["seen"]
        require(isinstance(seen, dict) and seen)
        for key in seen:
            keys.update(seen_keys(source, key))
    return keys


def money(obj):
    require(obj["currency"] == "USD" and type(obj["value"]) in (int, Decimal))
    amount = obj["value"] * 1_000_000
    require(amount >= 0 and int(amount) == amount)
    return int(amount)


def price(deadline):
    raw = command([MONID, "inspect", "-p", "crawl4ai", "-e", ENDPOINT, "--json"], deadline, 5)
    try:
        data = decode(raw)
        require(data["provider"] == "crawl4ai" and data["endpoint"] == ENDPOINT)
        require(data["price"]["type"] == "PER_CALL")
        return money(data["price"]["amount"])
    except (ValueError, ArithmeticError, KeyError, TypeError):
        return -1


def funds(deadline):
    data = decode(command([MONID, "balance", "--json"], deadline, 5))
    return money(data["balance"]) - money(data["held"])


def run_result(args, deadline, cap):
    try:
        return decode(command(args, deadline, cap))
    except subprocess.CalledProcessError as exc:
        # The CLI also exits nonzero for terminal, potentially billed errors.
        data = decode(exc.stdout)
        require(data["status"] in ("FAILED", "TIMED_OUT", "BLOCKED", "STOPPED") or refused(data))
        return data


def refused(data):
    return ((data.get("providerResponse") or {}).get("httpStatus") or 0) >= 400


def submit(name, deadline):
    require(name in IDENTITIES)
    body = json.dumps({"username": name, "limit": 20, "timeout": 40})
    # Persist the handle first. A later scheduled turn can finish a slow read.
    return run_result([MONID, "run", "-p", "crawl4ai", "-e", ENDPOINT, "-i", body, "--json"], deadline, 16)


def fetch_run(run_id, deadline, wait=0):
    require(RUN.fullmatch(run_id))
    args = [MONID, "runs", "get", "-r", run_id, "--json"]
    if wait:
        args.extend(["--wait", str(wait)])
    return run_result(args, deadline, wait + 8)


def verify_run(data, run_id, name):
    require(data["runId"] == run_id and RUN.fullmatch(run_id))
    require(data["provider"] == "crawl4ai" and data["endpoint"] == ENDPOINT)
    body = data["input"]["body"]
    require(body["username"].lower() == name.lower() and body["limit"] == 20 and body["timeout"] == 40)


def late_runs(requests, used, deadline):
    """Read-only. Require an older known run in the same page and a bijection.

    A list entry has no input. Inspect every possible ID, never just the first.
    Hold the whole ambiguous group if any matching detail is missing.
    """
    require(requests and requests.keys() <= IDENTITIES.keys())
    now = time.time()
    start = min(at for at, _ in requests.values())
    end = max(at for at, _ in requests.values()) + CREATE_WINDOW
    require(now >= end)
    page = decode(command([MONID, "runs", "list", "--limit", "25", "--json"], deadline, 6))["items"]
    index = {r["runId"]: r for r in page}
    require(len(index) == len(page) <= 25)
    candidates = [r for r in page if r["provider"] == "crawl4ai" and r["endpoint"] == ENDPOINT
                  and start <= seconds(r["createdAt"]) <= end and r["runId"] not in used]
    require(len(candidates) == len(requests))
    matches = {}
    for row in candidates:
        run_id = row["runId"]
        require(RUN.fullmatch(run_id))
        data = fetch_run(run_id, deadline)
        name = data["input"]["body"]["username"]
        require(name in requests and name not in matches)
        at, previous = requests[name]
        anchor = index[previous]
        require(previous in used and seconds(anchor["createdAt"]) < at)
        require(0 <= seconds(row["createdAt"]) - at <= CREATE_WINDOW)
        require(all(data[k] == row[k] == anchor[k] and data[k]
                    for k in ("owner", "caller", "tenantId", "provider", "endpoint")))
        require(all(data[k] == row[k] for k in ("createdAt", "completedAt", "cost", "status", "price")))
        verify_run(data, run_id, name)
        require(data["input"] == {"body": {"username": name, "limit": 20, "timeout": 40}})
        require(data["status"] == "COMPLETED" and data["providerResponse"]["httpStatus"] == 200)
        require(seconds(row["createdAt"]) <= seconds(row["completedAt"]) <= now)
        require(data["price"]["type"] == "PER_CALL" and money(data["price"]["amount"]) == UNIT)
        require(money(data["cost"]) == UNIT)
        rows = data["output"]["rows"]
        require(0 < len(rows) <= 20 and len({item["id"] for item in rows}) == len(rows))
        for item in rows:
            match = POST.fullmatch(item["url"])
            require(match and match[2] == item["id"] and match[1].lower() == item["author"].lower() == name.lower())
        matches[name] = data
    return matches
