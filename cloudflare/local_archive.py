"""Local-only private archive adapter. Caller holds the shared reviewer lock."""

import base64
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timezone
from urllib.parse import quote


def check(ok):
    if not ok:
        raise ValueError("archive held")


def exclusive(path, data):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def private_data(path):
    fd = os.open(path, os.O_NOFOLLOW | os.O_RDONLY)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(fd)
        check(
            stat.S_ISREG(s.st_mode)
            and s.st_uid == os.getuid()
            and s.st_nlink == 1
            and stat.S_IMODE(s.st_mode) == 0o600
        )
        return f.read()


def gh_api(args, data=None):
    # Only the local gh session is allowed. Do not inherit token, proxy,
    # host or debug overrides from an automation environment.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    return subprocess.run(
        ["gh", "api", "--hostname", "github.com", *args],
        input=data,
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def put_daily(path, update):
    # Caller-supplied lines never enter argv or a shell.
    gh_api(["--method", "PUT", path, "--input", "-"], json.dumps(update).encode())


def sync_link(record_hash, policy, call_id, received_at):
    return {
        "record": record_hash,
        "generation": int(policy["RADAR_GENERATION"]),
        "revision": policy["RADAR_REVISION"],
        "repository": int(policy["RADAR_VAULT_ID"]),
        "author": int(policy["RADAR_SYNC_AUTHOR_ID"]),
        "call_id": call_id,
        "received_at": received_at,
    }


def saved_receipt(root, key, link, earliest, latest):
    from verify_hit import distinct, utc

    proof = json.loads(private_data(root / (key + ".synced")), object_pairs_hook=distinct)
    check(proof["link"] == link and all(re.fullmatch("[a-f0-9]{40}", proof[k]) for k in ("commit", "blob")))
    check(utc(earliest) <= utc(proof["synced_at"]) <= latest)
    return proof


def sync_or_check(root, event, policy, write, get, put=put_daily, now=None):
    from verify_hit import compact, distinct, file_at, sha256, utc

    from radar import line_signature

    repo = policy["RADAR_VAULT_REPOSITORY"]
    check(re.fullmatch("im-khang/[A-Za-z0-9_-]+", repo))
    base = "repos/" + repo
    info = get(base)
    check(info["private"] is True and info["default_branch"] == "main" and info["full_name"] == repo)
    check(type(info["id"]) is int and info["id"] == int(policy["RADAR_VAULT_ID"]) > 0)
    author = int(policy["RADAR_SYNC_AUTHOR_ID"])
    check(author > 0)
    daily, line = event["daily"], event["line"]
    check(re.fullmatch(r"00-inbox/bots/daily/[0-9]{4}-[0-9]{2}-[0-9]{2}-radar\.md", daily))
    check(line.startswith("- ") and line.splitlines() == [line] and not line.endswith(("\r", "\n")))
    key = sha256(event["event_id"])
    original, receipt = root / (key + ".before"), root / (key + ".synced")
    link = sync_link(event["record_hash"], policy, event.get("call_id"), event["receipt"])
    endpoint = base + "/contents/" + daily

    def head():
        sha = get(base + "/commits/main")["sha"]
        check(re.fullmatch("[a-f0-9]{40}", sha))
        return sha

    def validate(sha):
        check(re.fullmatch("[a-f0-9]{40}", sha))
        commit = get(base + "/commits/" + sha)
        check(commit["sha"] == sha and type(commit["author"]["id"]) is int and commit["author"]["id"] == author)
        check(any(f["filename"] == daily and f["status"] in ("added", "modified") for f in commit["files"]))
        blob, saved = file_at(get, base, daily, sha)
        check(saved == expected)
        main = head()
        comparison = get(base + "/compare/" + sha + "..." + main)
        check(comparison["status"] in ("identical", "ahead") and comparison["merge_base_commit"]["sha"] == sha)
        _, current = file_at(get, base, daily, main)
        check(current.startswith(expected))
        check([row for row in current.splitlines() if line_signature(row) == line_signature(line)] == [line])
        return blob

    first = not original.exists()
    if first:
        check(write and not receipt.exists() and policy.get("RADAR_LOCAL_SYNC") == "approved")
        identity = get("user")["id"]
        check(info["permissions"]["push"] is True and type(identity) is int and identity == author)
        prior = head()
        parent, name = daily.rsplit("/", 1)
        entries = get(base + "/contents/" + parent + "?ref=" + prior)
        check(isinstance(entries, list) and len(entries) < 1000)
        hits = [f for f in entries if f["name"] == name]
        check(len(hits) <= 1)
        blob, text = file_at(get, base, daily, prior) if hits else (None, "")
        check(not hits or (hits[0]["type"] == "file" and hits[0]["sha"] == blob))
        check(all(line_signature(old) != line_signature(line) for old in text.splitlines()))
        backup = compact({"link": link, "head": prior, "blob": blob, "text": text}).encode()
        exclusive(original, backup)
        check(private_data(original) == backup)
    before = json.loads(private_data(original), object_pairs_hook=distinct)
    check(before["link"] == link)
    text = before["text"]
    expected = text + ("\n" if text and not text.endswith("\n") else "") + line + "\n"
    if first:
        update = {
            "message": "radar: archive verified observation",
            "branch": "main",
            "content": base64.b64encode(expected.encode()).decode(),
        }
        if before["blob"]:
            update["sha"] = before["blob"]
        check((now or datetime.now(timezone.utc)) < utc(policy["RADAR_UNTIL_UTC"]))
        put(endpoint, update)
    if not receipt.exists():
        # On a lost PUT response, read and compare. Never issue another PUT.
        check(write)
        changes = get(base + "/commits?sha=main&per_page=1&path=" + quote(daily, safe=""))
        check(type(changes) is list and len(changes) == 1)
        sha = changes[0]["sha"]
        check(sha != before["head"])
        blob = validate(sha)
        at = (now or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
        exclusive(receipt, compact({"link": link, "commit": sha, "blob": blob, "synced_at": at}).encode())
        return at
    proof = saved_receipt(
        root, key, link, event["receipt"] or event["persisted_at"], now or datetime.now(timezone.utc)
    )
    check(validate(proof["commit"]) == proof["blob"])
    return proof["synced_at"]
