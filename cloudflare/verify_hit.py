"""Verify one server call from trusted local input. Never follow webhook URLs or paths."""
import argparse
import base64
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radar  # noqa: E402

FIELDS = ("kind", "event_id", "source", "generation", "detected_at", "radar_file", "lines")
SOURCES = {s["key"]: s for s in radar.SOURCES}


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
    result = subprocess.run(["gh", "api", path], capture_output=True, timeout=15, check=True)
    return json.loads(result.stdout, object_pairs_hook=distinct)


def file_at(get, base, path, commit):
    record = get(base + "/contents/" + path + "?ref=" + commit)
    require(record["type"] == "file" and record["encoding"] == "base64" and record["path"] == path)
    return record["sha"], base64.b64decode("".join(record["content"].split()), validate=True).decode("utf-8")


def verify(body, received_at, policy, get=read_api):
    """Policy, receiver time and GitHub read identity must come from outside the webhook."""
    require(type(body) is dict and set(body) == set(FIELDS) and body["kind"] == "radar_cloud_hit_v1")
    source = SOURCES[body["source"]]
    generation = body["generation"]
    require(type(generation) is int and generation > 0 and generation == int(policy["RADAR_GENERATION"]))
    require(type(body["lines"]) is list and len(body["lines"]) == 1)
    line = body["lines"][0]
    require(type(line) is str and len(line) <= 10000 and len(line.splitlines()) == 1 and line == line.strip())
    event_id = body["event_id"]
    require(re.fullmatch(r"radar:[a-f0-9]{64}|github:[1-9]\d{0,18}:[1-9]\d{0,18}", event_id))
    detected, received = utc(body["detected_at"]), utc(received_at)
    require(utc(policy["RADAR_FROM_UTC"]) <= detected <= received < utc(policy["RADAR_UNTIL_UTC"]))
    require(received - detected <= timedelta(days=1))
    local = detected.astimezone(radar.TZ)
    daily = "00-inbox/bots/daily/" + local.strftime("%Y-%m-%d") + "-radar.md"
    require(body["radar_file"] == daily)
    repo = policy["RADAR_VAULT_REPOSITORY"]
    require(re.fullmatch(r"im-khang/[A-Za-z0-9_-]+", repo))
    base = "repos/" + repo
    info = get(base)
    require(info["private"] is True and info["default_branch"] == "main" and info["full_name"] == repo)
    key = sha256(event_id)
    proof = "radar-evidence/v1/" + str(generation) + "/" + key + ".json"
    history = get(base + "/commits?sha=main&per_page=2&path=" + quote(proof, safe=""))
    require(type(history) is list and len(history) == 1)
    change = history[0]
    commit = change["sha"]
    require(re.fullmatch(r"[0-9a-f]{40}", commit))
    require(change["author"]["id"] == int(policy["RADAR_AUTHOR_ID"]))
    require(change["commit"]["verification"]["verified"] is True)
    authorized = utc(change["commit"]["committer"]["date"])
    require(detected.replace(microsecond=0) <= authorized <= received)
    _, raw = file_at(get, base, proof, commit)
    record = json.loads(raw, object_pairs_hook=distinct)
    require(record["kind"] == "radar_send_authorization_v1" and record["generation"] == generation)
    require(record["revision"] == policy["RADAR_REVISION"] and record["event_id"] == event_id)
    require(record["source"] == source["key"] and record["detected_at"] == body["detected_at"])
    require(record["sha256"] == sha256(compact({key: body[key] for key in FIELDS})))
    if source["url"].endswith("/releases.atom"):
        parts = event_id.split(":")
        require(parts[0] == "github" and record["source_id"].startswith("tag:github.com,2008:Repository/" + parts[1] + "/"))
    else:
        require(event_id == "radar:" + sha256(compact([source["key"], record["source_id"]])))
    blob, text = file_at(get, base, daily, commit)
    require(blob == record["blob"] and text.splitlines().count(line) == 1)
    fields = line.split(" | ")
    require(len(fields) == 6 or (len(fields) == 7 and fields[-1] == "has_video: true"))
    require(fields[0] == local.strftime("- %H:%M +07") and fields[1] == source["name"])
    require(fields[4] == "published " + record["published"] and fields[5] == "kind " + source["kind"])
    require(source["kind"] != "roundup" and fields[3].startswith(("https://", "http://")))
    require(radar.is_fresh_item(dict(published=record["published"]), source.get("freshness", "exact"), local, received))
    return key


def claim(directory, key):
    # A single persistent directory across generations. Never replace an
    # existing marker, including after a local interruption or rollback.
    root = Path(directory)
    require(root.is_absolute() and root.is_dir() and not root.is_symlink())
    require(root.stat().st_uid == os.getuid() and not (root.stat().st_mode & 0o077))
    fd = os.open(root / key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--claim", action="store_true")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read(65537)
        require(len(data) <= 65536)
        envelope = json.loads(data, object_pairs_hook=distinct)
        require(set(envelope) == {"receivedAt", "body"})
        key = verify(envelope["body"], envelope["receivedAt"], os.environ)
        if args.claim:
            claim(os.environ["RADAR_CLAIM_DIR"], key)
        print("claimed" if args.claim else "verified-only")
        return 0
    except Exception:
        print("hold")
        return 1


if __name__ == "__main__":
    sys.exit(main())
