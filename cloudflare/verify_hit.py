"""Verify one server call from trusted local input. Never follow webhook URLs or paths."""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radar  # noqa: E402

FIELDS = ("kind", "event_id", "source", "generation", "detected_at", "radar_file", "lines")
SOURCES = {s["key"]: s for s in radar.SOURCES}


RELEASES = {
    "claude-code": ("anthropics/claude-code", 937253475),
    "codex": ("openai/codex", 965415649),
    "opencode": ("anomalyco/opencode", 975734319),
    "gemini-cli": ("google-gemini/gemini-cli", 968197216),
    "ollama": ("ollama/ollama", 658928958),
    "vllm": ("vllm-project/vllm", 599547518),
}


def require(condition):
    if not condition:
        raise ValueError("rejected")


def distinct(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def utc(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value))
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def read_api(path):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", path], capture_output=True, timeout=15, check=True)
    return json.loads(result.stdout, object_pairs_hook=distinct)


def file_at(get, base, path, commit):
    record = get(base + "/contents/" + path + "?ref=" + commit)
    require(record["type"] == "file" and record["encoding"] == "base64" and record["path"] == path)
    require(re.fullmatch("[a-f0-9]{40}", record["sha"]))
    return record["sha"], base64.b64decode("".join(record["content"].split()), validate=True).decode("utf-8")


def normalize(data, policy, claiming=False):
    """Only the trusted calls listing supplies the independent ID and receipt time."""
    require(0 < len(data) <= 65536)
    outer = json.loads(data.decode("utf-8"), object_pairs_hook=distinct)
    require(type(outer) is dict)
    if set(outer) == {"receivedAt", "body"}:
        # Legacy envelopes have no independent call ID. They can be inspected only.
        require(not claiming)
        utc(outer["receivedAt"])
        return outer["body"], outer["receivedAt"]
    require(outer.get("ok", True) is True and outer.get("success", True) is True)
    require("result" in outer and not any(k in outer for k in ("body", "receivedAt", "callId", "error")))
    result = outer["result"]
    require(type(result) is dict and not {"body", "receivedAt", "error"}.intersection(result))
    call_id = result["callId"]
    require(type(call_id) is str and re.fullmatch(r"[a-zA-Z0-9._:-]{1,200}", call_id))
    require(call_id == policy["RADAR_CALL_ID"])
    lines = result["text"].split("\n")
    lines = [line.removesuffix("\r") for line in lines]
    require(lines.count("<<<") == lines.count(">>>") == 1)
    first, last = lines.index("<<<"), lines.index(">>>")
    require(first < last)
    call = json.loads("\n".join(lines[first+1:last]), object_pairs_hook=distinct)
    require(type(call) is dict and call.get("callId", call_id) == call_id and call.get("id", call_id) == call_id)
    ms = call["receivedAt"]
    require(type(ms) is int and 0 < ms < 10**13 and str(ms) == policy["RADAR_RECEIVED_MS"])
    received = datetime.fromtimestamp(ms // 1000, timezone.utc) + timedelta(milliseconds=ms % 1000)
    body = call["body"]
    require(type(body) is dict and set(body) == {"kind", "value"} and body["kind"] == "json")
    require(type(body["value"]) is dict)
    return body["value"], received.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def verify_release(get, source, event_id, record, url):
    repo, repo_id = RELEASES[source]
    kind, numeric, rid = event_id.split(":")
    require(kind == "github" and numeric == str(repo_id))
    prefix = f"tag:github.com,2008:Repository/{repo_id}/"
    tag = record["source_id"].removeprefix(prefix)
    require(record["source_id"] == prefix + tag and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}", tag))
    require(url == f"https://github.com/{repo}/releases/tag/{tag}")
    info = get("repos/" + repo)
    require(info["id"] == repo_id and info["full_name"].lower() == repo and info["private"] is False)
    path = f"repos/{repo}/releases/{rid}"
    release = get(path)
    require(type(release["id"]) is int and release["id"] == int(rid) and release["draft"] is False and release["tag_name"] == tag)
    require(release["html_url"] == url and release["url"] == "https://api.github.com/" + path)
    require(release["published_at"] == record["published"])


def verify(body, received_at, policy, get=read_api, now=None, evidence=None):
    """Policy, receiver time and GitHub read identity must come from outside the webhook."""
    require(type(body) is dict and set(body) == set(FIELDS) and body["kind"] == "radar_cloud_hit_v1")
    require(body["source"] in SOURCES)
    source = SOURCES[body["source"]]
    generation = body["generation"]
    require(type(generation) is int and generation > 0 and generation == int(policy["RADAR_GENERATION"]))
    require(type(body["lines"]) is list and len(body["lines"]) == 1)
    line = body["lines"][0]
    require(type(line) is str and len(line) <= 10000 and len(line.splitlines()) == 1 and line == line.strip())
    event_id = body["event_id"]
    require(re.fullmatch(r"radar:[a-f0-9]{64}|github:[1-9]\d{0,18}:[1-9]\d{0,18}", event_id))
    detected, received = utc(body["detected_at"]), utc(received_at)
    processed = now or datetime.now(timezone.utc)
    require(utc(policy["RADAR_FROM_UTC"]) <= detected <= received <= processed < utc(policy["RADAR_UNTIL_UTC"]))
    require(processed - detected <= timedelta(days=1))
    local = detected.astimezone(radar.TZ)
    daily = "00-inbox/bots/daily/" + local.strftime("%Y-%m-%d") + "-radar.md"
    require(body["radar_file"] == daily)
    repo = policy["RADAR_VAULT_REPOSITORY"]
    require(re.fullmatch(r"im-khang/[A-Za-z0-9_-]+", repo))
    base = "repos/" + repo
    info = get(base)
    require(type(info["id"]) is int and info["id"] == int(policy["RADAR_VAULT_ID"]) > 0)
    require(info["private"] is True and info["default_branch"] == "main" and info["full_name"] == repo)
    key = sha256(event_id)
    proof = "radar-evidence/v1/" + str(generation) + "/" + key + ".json"
    history = get(base + "/commits?sha=main&per_page=2&path=" + quote(proof, safe=""))
    require(type(history) is list and len(history) == 1)
    change = history[0]
    commit = change["sha"]
    require(re.fullmatch(r"[0-9a-f]{40}", commit))
    require(type(change["author"]["id"]) is int and change["author"]["id"] == int(policy["RADAR_AUTHOR_ID"]) > 0)
    require(change["commit"]["verification"]["reason"] == "valid")
    require(change["commit"]["verification"]["verified"] is True)
    authorized = utc(change["commit"]["committer"]["date"])
    require(detected.replace(microsecond=0) <= authorized <= received)
    _, raw = file_at(get, base, proof, commit)
    record = json.loads(raw, object_pairs_hook=distinct)
    require(set(record) == {"kind", "generation", "revision", "event_id", "source", "source_id",
                            "detected_at", "published", "sha256", "blob"})
    require(type(record["source_id"]) is str and 0 < len(record["source_id"]) <= 4096)
    require(type(record["generation"]) is int and bool(policy["RADAR_REVISION"]))
    require(record["kind"] == "radar_send_authorization_v1" and record["generation"] == generation)
    require(record["revision"] == policy["RADAR_REVISION"] and record["event_id"] == event_id)
    require(record["source"] == source["key"] and record["detected_at"] == body["detected_at"])
    require(record["sha256"] == sha256(compact({key: body[key] for key in FIELDS})))
    blob, text = file_at(get, base, daily, commit)
    require(blob == record["blob"] and text.splitlines().count(line) == 1)
    fields = line.split(" | ")
    require(len(fields) == 6 or (len(fields) == 7 and fields[-1] == "has_video: true"))
    require(fields[0] == local.strftime("- %H:%M +07") and fields[1] == source["name"])
    require(fields[4] == "published " + record["published"] and fields[5] == "kind " + source["kind"])
    require(source["kind"] != "roundup" and fields[3].startswith(("https://", "http://")))
    parsed = urlsplit(fields[3])
    require(parsed.hostname and parsed.username is None and parsed.password is None and fields[2].strip())
    require(not any(c.isspace() or ord(c) < 32 for c in fields[3]))
    if source["url"].endswith("/releases.atom"):
        verify_release(get, body["source"], event_id, record, fields[3])
    else:
        require(event_id == "radar:" + sha256(compact([source["key"], record["source_id"]])))
    processed = now or datetime.now(timezone.utc)
    require(received <= processed < utc(policy["RADAR_UNTIL_UTC"]) and processed - detected <= timedelta(days=1))
    mode = source.get("freshness", "exact")
    published = utc(record["published"])
    if mode != "date":
        require(processed - timedelta(days=1) <= published <= detected)
    else:
        require(published.date() <= local.date())
    require(radar.is_fresh_item(dict(published=record["published"]), mode, processed.astimezone(radar.TZ), processed))
    if evidence is not None:
        evidence.update(source=source["key"], source_id=record["source_id"], event_id=event_id,
                        title=fields[2], url=fields[3])
    return key


def aliases(event):
    """Same keys for independently verified legacy and cloud observations."""
    source, item = event["source"], event["source_id"]
    require(source in SOURCES and type(item) is str and item)
    require(type(event["title"]) is str and event["title"].strip())
    url = radar.normalize_story_url(event["url"])
    require(url)
    keys = {sha256(compact([source, item])), sha256("u:" + url)}
    if event.get("event_id"):
        keys.add(sha256(event["event_id"]))
    stories = {sha256(sig) for sig in radar.story_signatures(event) if sig.startswith("t:")}
    return keys, stories


def claim(directory, event, policy, mode="cloud", now=None):
    """One append under an exclusive local lock. A crash means hold, never replay."""
    root = Path(directory)
    require(root.is_absolute() and root.is_dir() and not root.is_symlink())
    require(root.stat().st_uid == os.getuid() and stat.S_IMODE(root.stat().st_mode) == 0o700)
    require(mode in ("cloud", "legacy"))
    keys, stories = aliases(event)
    require(not any((root / k).exists() for k in keys))
    fd = os.open(root / "claims.jsonl", os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as journal:
        fcntl.flock(fd, fcntl.LOCK_EX)
        meta = os.fstat(fd)
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.getuid())
        require(stat.S_IMODE(meta.st_mode) == 0o600 and os.path.samestat(meta, (root / "claims.jsonl").stat()))
        instant = now or datetime.now(timezone.utc)
        require(utc(policy["RADAR_FROM_UTC"]) <= instant < utc(policy["RADAR_UNTIL_UTC"]))
        epoch = int(policy["RADAR_GENERATION"])
        require(epoch > 0 and policy["RADAR_REVISION"] and policy["RADAR_CLAIM_STORE"])
        active = None
        for raw in journal:
            require(raw.endswith(b"\n"))
            row = json.loads(raw, object_pairs_hook=distinct)
            if active is None:
                require(row == {"kind": "radar_claims_v1", "store": policy["RADAR_CLAIM_STORE"]})
                active = {"generation": -1}
            elif row.get("kind") == "authority":
                require(set(row) == {"kind", "mode", "revision", "generation"})
                require(type(row["generation"]) is int and row["generation"] > active["generation"])
                active = row
            else:
                require(set(row) == {"kind", "keys", "stories", "at"} and row["kind"] == "claimed")
                require(type(row["keys"]) is list and row["keys"] and type(row["stories"]) is list)
                require(all(re.fullmatch("[a-f0-9]{64}", k) for k in row["keys"] + row["stories"]))
                age = instant - utc(row["at"])
                require(age >= timedelta(0))
                if keys.intersection(row["keys"]) or (stories.intersection(row["stories"]) and
                        age <= timedelta(minutes=radar.STORY_DEDUPE_WINDOW_MINUTES)):
                    raise FileExistsError("held")
        require(active == {"kind": "authority", "mode": mode, "revision": policy["RADAR_REVISION"],
                           "generation": epoch})
        row = dict(kind="claimed", keys=sorted(keys), stories=sorted(stories),
                   at=instant.isoformat().replace("+00:00", "Z"))
        data = (compact(row) + "\n").encode()
        require(os.write(fd, data) == len(data))
        os.fsync(fd)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--claim", action="store_true")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read(65537)
        body, received = normalize(data, os.environ, args.claim)
        event = {}
        verify(body, received, os.environ, evidence=event)
        if args.claim:
            claim(os.environ["RADAR_CLAIM_DIR"], event, os.environ)
        print("claimed" if args.claim else "verified-only")
        return 0
    except Exception:
        print("hold")
        return 1


if __name__ == "__main__":
    sys.exit(main())
