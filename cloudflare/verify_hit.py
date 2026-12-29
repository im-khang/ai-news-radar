"""Verify one server call from trusted local input. Never follow webhook URLs or paths."""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radar
from x_sources import url_key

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
    from local_archive import gh_api
    return json.loads(gh_api([path]), object_pairs_hook=distinct)


def record_hash(record):
    return sha256(json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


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
        require(not claiming and policy.get("RADAR_PROOF_MODE") != "durable-v2")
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


def verify_commit(body, policy, detected, received, daily, source, get):
    event_id, generation, line = body["event_id"], body["generation"], body["lines"][0]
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
    return record


def verify_durable(wire, policy, detected, received, read, archive_only, shadow):
    from durable_reader import read_attempt
    delivery_id = wire["delivery_id"]
    require(type(delivery_id) is str and re.fullmatch(
        "[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", delivery_id))
    record, status = (read or read_attempt)(policy, delivery_id)
    require(type(record) is dict and set(record) == {
        "envelope", "source_id", "published", "revision", "base", "generation",
        "persisted_at", "sent_at", "disposition"})
    require(record["envelope"] == wire and type(record["generation"]) is int)
    require(type(record["envelope"]["hit"]["generation"]) is int)
    require(record["generation"] == wire["hit"]["generation"])
    require(record["revision"] == policy["RADAR_REVISION"] and bool(record["revision"]))
    require(record["base"] == policy["RADAR_HANDOFF_SHA"] and re.fullmatch("[a-f0-9]{40}", record["base"]))
    require(type(record["source_id"]) is str and 0 < len(record["source_id"]) <= 4096)
    persisted = utc(record["persisted_at"])
    require(detected <= persisted <= received)
    if shadow or archive_only:
        require(status == record["disposition"] == ("shadow" if shadow else "archive-only"))
        require(record["sent_at"] is None)
    else:
        require(status in ("accepted", "confirmed") and record["disposition"] == "review")
        require(persisted <= utc(record["sent_at"]) <= received)
    return record


def verify(body, received_at, policy, get=read_api, now=None, evidence=None, read=None, archive_only=False, shadow=False, storage=False):
    """Policy, receiver time and GitHub read identity must come from outside the webhook."""
    method = policy.get("RADAR_PROOF_MODE", "github-v1")
    durable = method == "durable-v2"
    require(durable or (method == "github-v1" and not archive_only and not shadow))
    require(not shadow or (archive_only and evidence is None))
    if durable:
        wire = body
        require(type(wire) is dict and set(wire) == {"kind", "delivery_id", "hit"})
        require(wire["kind"] == "radar_cloud_hit_v2")
        body = wire["hit"]
    require(type(body) is dict and set(body) == set(FIELDS) and body["kind"] == "radar_cloud_hit_v1")
    require(body["source"] in SOURCES)
    source = SOURCES[body["source"]]
    generation = body["generation"]
    require(type(generation) is int and generation >= (0 if shadow else 1) and generation == int(policy["RADAR_GENERATION"]))
    require(type(body["lines"]) is list and len(body["lines"]) == 1)
    line = body["lines"][0]
    require(type(line) is str and len(line) <= 10000 and len(line.splitlines()) == 1 and line == line.strip())
    event_id = body["event_id"]
    require(re.fullmatch(r"radar:[a-f0-9]{64}|github:[1-9]\d{0,18}:[1-9]\d{0,18}", event_id))
    detected = utc(body["detected_at"])
    processed = now or datetime.now(timezone.utc)
    received = processed if archive_only else utc(received_at)
    require(utc(policy["RADAR_FROM_UTC"]) <= detected <= received <= processed < utc(policy["RADAR_UNTIL_UTC"]))
    require(storage or archive_only or processed - detected <= timedelta(days=1))
    local = detected.astimezone(radar.TZ)
    daily = "00-inbox/bots/daily/" + local.strftime("%Y-%m-%d") + "-radar.md"
    require(body["radar_file"] == daily)
    key = sha256(event_id)
    if durable:
        record = verify_durable(wire, policy, detected, received, read, archive_only, shadow)
    else:
        record = verify_commit(body, policy, detected, received, daily, source, get)
    fields = line.split(" | ")
    require(len(fields) == 6 or (len(fields) == 7 and fields[-1] == "has_video: true"))
    require(fields[0] == local.strftime("- %H:%M +07") and fields[1] == source["name"])
    require(fields[4] == "published " + record["published"] and fields[5] == "kind " + source["kind"])
    require((archive_only or source["kind"] != "roundup") and fields[3].startswith(("https://", "http://")))
    parsed = urlsplit(fields[3])
    require(parsed.hostname and parsed.username is None and parsed.password is None and fields[2].strip())
    require(not any(c.isspace() or ord(c) < 32 for c in fields[3]))
    if source["url"].endswith("/releases.atom"):
        verify_release(get, body["source"], event_id, record, fields[3])
    else:
        require(event_id == "radar:" + sha256(compact([source["key"], record["source_id"]])))
    processed = now or datetime.now(timezone.utc)
    require(received <= processed < utc(policy["RADAR_UNTIL_UTC"]))
    require(storage or archive_only or processed - detected <= timedelta(days=1))
    mode = source.get("freshness", "exact")
    published = utc(record["published"])
    if mode != "date":
        require(published <= detected and (storage or archive_only or processed - timedelta(days=1) <= published))
    else:
        require(published.date() <= local.date())
    require(storage or archive_only or radar.is_fresh_item({"published": record["published"]}, mode, processed.astimezone(radar.TZ), processed))
    if evidence is not None:
        evidence.update(source=source["key"], source_id=record["source_id"], event_id=event_id,
                        title=fields[2], url=fields[3])
        if durable:
            evidence.update(line=line, daily=daily, delivery_id=wire["delivery_id"], record_hash=record_hash(record),
                            published=record["published"], detected_at=body["detected_at"],
                            persisted_at=record["persisted_at"], sent_at=record["sent_at"],
                            receipt=received_at if not archive_only else None, disposition=record["disposition"])
    return key


def aliases(event):
    """Same keys for independently verified legacy and cloud observations."""
    source, item = event["source"], event["source_id"]
    require(source in SOURCES and type(item) is str and item)
    require(type(event["title"]) is str and event["title"].strip())
    url = radar.normalize_story_url(event["url"])
    require(url)
    keys = {sha256(compact([source, item])), *url_key(event["url"])}
    if event.get("event_id"):
        keys.add(sha256(event["event_id"]))
    stories = {sha256(sig) for sig in radar.story_signatures(event) if sig.startswith("t:")}
    return keys, stories


def available(claims, keys, stories, instant):
    for row in claims:
        age = instant - utc(row["at"])
        require(age >= timedelta(0))
        if keys.intersection(row["keys"]) or (stories.intersection(row["stories"]) and
                age <= timedelta(minutes=radar.STORY_DEDUPE_WINDOW_MINUTES)):
            raise FileExistsError("held")


def claim_x(item, policy, now=None, guard=None):
    """Only for the local scheduled consumer after identity and status readback."""
    from claim_store import append, locked

    from x_sources import IDENTITIES, WINDOW
    root = Path(policy["RADAR_CLAIM_DIR"])
    stories = set(item["stories"])
    keys = set(item["keys"]) - stories
    require(item["author"] in IDENTITIES and item["url"] == f'https://x.com/{item["author"]}/status/{item["id"]}')
    require(url_key(item["url"]) <= keys and sha256("x:" + item["origin"]) in keys)
    require(all(re.fullmatch("[0-9a-f]{64}", k) for k in keys | stories))
    with locked(root, policy["RADAR_CLAIM_STORE"]) as (journal, active, claims):
        instant = now or datetime.now(timezone.utc)
        require(utc(policy["RADAR_FROM_UTC"]) <= instant < utc(policy["RADAR_UNTIL_UTC"]))
        require(active["mode"] in ("legacy", "durable-v2", "cloud"))
        require(active["generation"] == int(policy["RADAR_GENERATION"]) and active["revision"] == policy["RADAR_REVISION"])
        require(0 <= instant.timestamp() - item["created"] <= WINDOW)
        require(not any((root / k).exists() for k in keys))
        available(claims, keys, stories, instant)
        if guard:
            guard()
            instant = now or datetime.now(timezone.utc)
            require(instant < utc(policy["RADAR_UNTIL_UTC"]))
        append(root, journal, {"kind": "claimed", "keys": sorted(keys), "stories": sorted(stories),
                               "at": instant.isoformat().replace("+00:00", "Z")})


def claim(directory, event, policy, mode="cloud", now=None, sync=False, get=read_api, put=None, guard=None):
    """One append under an exclusive local lock. A crash means hold, never replay."""
    from claim_store import append, locked
    from local_archive import sync_or_check
    root = Path(directory)
    require(mode in ("cloud", "durable-v2", "legacy"))
    durable = mode == "durable-v2"
    require(durable or not sync)
    require(durable == ("delivery_id" in event))
    if mode != "legacy":
        require(policy.get("RADAR_PROOF_MODE", "github-v1") == ("durable-v2" if durable else "github-v1"))
    keys, stories = aliases(event)
    if durable:
        require(sync or event["disposition"] == "review")
        keys.add(sha256("delivery:" + event["delivery_id"]))
        if event["disposition"] == "review":
            keys.add(sha256("call:" + event["call_id"]))
    require(sync or not any((root / k).exists() for k in keys))
    with locked(root, policy["RADAR_CLAIM_STORE"]) as (journal, active, claims):
        instant = now or datetime.now(timezone.utc)
        require(utc(policy["RADAR_FROM_UTC"]) <= instant < utc(policy["RADAR_UNTIL_UTC"]))
        epoch = int(policy["RADAR_GENERATION"])
        require(epoch > 0 and active == {"kind": "authority", "mode": mode,
                                       "revision": policy["RADAR_REVISION"], "generation": epoch})
        if not sync:
            available(claims, keys, stories, instant)
        if durable:
            options = {"put": put} if put is not None else {}
            if guard and sync:
                from local_archive import put_daily

                def guarded_put(path, update):
                    guard()
                    require((now or datetime.now(timezone.utc)) < utc(policy["RADAR_UNTIL_UTC"]))
                    return (put or put_daily)(path, update)

                options["put"] = guarded_put
            synced = sync_or_check(root, event, policy, sync, get, now=now, **options)
            if sync:
                return synced
            instant = now or datetime.now(timezone.utc)
            require(instant < utc(policy["RADAR_UNTIL_UTC"]))
            require(instant - utc(event["detected_at"]) <= timedelta(days=1))
            if SOURCES[event["source"]].get("freshness") != "date":
                require(instant - utc(event["published"]) <= timedelta(days=1))
            else:
                require(radar.is_fresh_item(event, "date", instant.astimezone(radar.TZ), instant))
        if guard:
            guard()
            instant = now or datetime.now(timezone.utc)
            require(instant < utc(policy["RADAR_UNTIL_UTC"]))
        append(root, journal, {"kind": "claimed", "keys": sorted(keys), "stories": sorted(stories),
                                   "at": instant.isoformat().replace("+00:00", "Z")})


def process(data, policy, action="verify", get=read_api, now=None, read=None, put=None, guard=None):
    """Local entry point. Only server-detail input can enter the review path."""
    require(action in ("verify", "sync", "claim", "archive-only", "inspect-shadow"))
    durable = policy.get("RADAR_PROOF_MODE") == "durable-v2"
    shadow = action == "inspect-shadow"
    archival = shadow or action == "archive-only"
    if archival:
        from durable_reader import read_attempt
        require(durable and len(data) <= 128)
        attempt = data.decode("ascii").strip()
        require(re.fullmatch("[a-f0-9-]{36}", attempt))
        record, status = (read or read_attempt)(policy, attempt)
        body, received = record["envelope"], None
        require(body["delivery_id"] == attempt and status == ("shadow" if shadow else "archive-only"))

        def read(_policy, _attempt):
            return record, status
    else:
        body, received = normalize(data, policy, action != "verify")
    event = {}
    verify(body, received, policy, get, now, None if shadow else event, read=read, archive_only=archival, shadow=shadow,
           storage=durable and action == "sync")
    if shadow:
        return "shadow-only"
    if action == "verify":
        return "verified-only"
    if durable and not archival:
        event["call_id"] = policy["RADAR_CALL_ID"]
    sync = action in ("sync", "archive-only")
    claim(policy["RADAR_CLAIM_DIR"], event, policy, "durable-v2" if durable else "cloud",
          now=now, sync=sync, get=get, put=put, guard=guard)
    return "synced" if sync else "claimed"


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group()
    for name in ("claim", "sync", "archive-only", "inspect-shadow"):
        actions.add_argument("--" + name, dest="action", action="store_const", const=name)
    args = parser.parse_args()
    try:
        print(process(sys.stdin.buffer.read(65537), os.environ, args.action or "verify"))
        return 0
    except Exception:  # noqa: BLE001 - never print receiver or management data
        print("hold")
        return 1


if __name__ == "__main__":
    sys.exit(main())
