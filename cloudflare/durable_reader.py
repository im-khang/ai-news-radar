"""Read a pinned controller through the local Wrangler session. No caller-supplied SQL."""

import json
import os
import re
import subprocess

WORKER = "ai-news-radar-observer"
OBJECT = "registry-75"
WRANGLER = ["npx", "--offline", "--yes", "wrangler@4.177.0"]
SEALED = "SELECT part, chunk, hash, bookmark FROM radar_seal_v1 WHERE part >= ? ORDER BY part LIMIT 8"
SELECT = "SELECT record, status FROM radar_attempt_v2 WHERE delivery_id = ? LIMIT 2"
INVENTORY = "SELECT rowid, delivery_id, status, record FROM radar_attempt_v2 WHERE rowid > ? ORDER BY rowid LIMIT 100"


def check(ok):
    if not ok:
        raise ValueError("untrusted management response")


def unique(pairs):
    out = dict(pairs)
    check(len(out) == len(pairs))
    return out


def session():
    # Use only the existing approved local OAuth session, never an env override.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}
    env.update(
        WRANGLER_SEND_METRICS="false",
        WRANGLER_WRITE_LOG="false",
        WRANGLER_HIDE_BANNER="true",
        CI="true",
        WRANGLER_LOAD_DEV_VARS_FROM_DOT_ENV="false",
    )
    raw = subprocess.run(WRANGLER + ["whoami", "--json"], capture_output=True, env=env, timeout=25, check=True).stdout
    user = json.loads(raw, object_pairs_hook=unique)
    check(user["loggedIn"] is True and "oauth" in str(user["authType"]).lower())
    check(len(user["accounts"]) == 1)
    account = user["accounts"][0]["id"]
    check(re.fullmatch("[a-f0-9]{32}", account))
    return account, env


def request(account, env, resource, body=None):
    # Only curl reads the authorization pipe. Avoid shell expansion, curlrc,
    # proxy overrides, redirects, debug logs, credential files and URL inputs.
    check(re.fullmatch("[a-f0-9]{32}", account))
    check(resource in ("namespaces", "deployment") or re.fullmatch("[a-f0-9]{32}", resource))
    url = "https://api.cloudflare.com/client/v4/accounts/" + account + "/workers/"
    if resource == "deployment":
        url += "scripts/" + WORKER + "/deployments"
    else:
        url += "durable_objects/namespaces"
        if resource != "namespaces":
            url += "/" + resource + "/query/v2"
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"Authorization: Bearer ")
        subprocess.run(
            WRANGLER + ["auth", "token"],
            stdout=write_fd,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            check=True,
            env=env,
            timeout=25,
        )
        os.close(write_fd)
        write_fd = None
        args = [
            "/usr/bin/curl",
            "-q",
            "--silent",
            "--proto",
            "=https",
            "--max-time",
            "20",
            "--header",
            f"@/dev/fd/{read_fd}",
            "--write-out",
            "\n%{http_code}",
            url,
        ]
        if body is not None:
            args.extend(["--header", "Content-Type: application/json", "--data-binary", "@-"])
        result = subprocess.run(
            args,
            input=json.dumps(body).encode() if body else b"",
            env=env,
            pass_fds=(read_fd,),
            capture_output=True,
            timeout=25,
            check=True,
        )
    finally:
        if write_fd is not None:
            os.close(write_fd)
        os.close(read_fd)
    raw, http = result.stdout.rsplit(b"\n", 1)
    response = json.loads(raw, object_pairs_hook=unique)
    if http != b"200" or response.get("success") is not True or response.get("errors"):
        codes = [e.get("code") for e in response.get("errors", []) if type(e.get("code")) is int]
        raise ValueError(f"management HTTP {int(http)} {codes}")
    return response["result"]


def query(account, env, namespace, sql, params, columns, revision=None):
    check(sql in (SELECT, INVENTORY, SEALED) and len(params) == 1)
    obj = OBJECT
    if sql == SEALED:
        check(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", revision))
        obj = "backup:" + revision
    else:
        check(revision is None)
    check(re.fullmatch("[a-f0-9]{32}", namespace))
    if sql == SELECT:
        check(re.fullmatch("[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", params[0]))
    else:
        check(type(params[0]) is int and 0 <= params[0] < 2**53)
    body = {"durable_object_name": obj, "jurisdiction": "none", "queries": [{"sql": sql, "params": params}]}
    data = request(account, env, namespace, body)
    check(not data.get("error") and not data.get("errors") and len(data["results"]) == 1)
    result = data["results"][0]
    check(not result.get("error") and not result.get("errors") and result.get("success", True) is True)
    check(
        result["columns"] == columns
        and type(result["meta"]["rows_written"]) is int
        and result["meta"]["rows_written"] == 0
        and type(result["rows"]) is list
    )
    check(len(result["rows"]) <= (2 if sql == SELECT else 100))
    check(all(type(row) is list and len(row) == len(columns) for row in result["rows"]))
    return result["rows"]


def namespace_for(account, env):
    matches = [
        n["id"]
        for n in request(account, env, "namespaces")
        if n.get("script") == WORKER and n.get("class") == "Radar" and n.get("use_sqlite") is True
    ]
    check(len(matches) == 1 and re.fullmatch("[a-f0-9]{32}", matches[0]))
    return matches[0]


def target(policy):
    account, env = session()
    check(account == policy["RADAR_CF_ACCOUNT_ID"])
    ns = namespace_for(account, env)
    check(ns == policy["RADAR_CF_NAMESPACE_ID"])
    active = request(account, env, "deployment")["deployments"][0]["versions"]
    check(len(active) == 1 and active[0]["percentage"] == 100 and active[0]["version_id"] == policy["RADAR_REVISION"])
    return account, env, ns


def read_attempt(policy, delivery_id):
    account, env, ns = target(policy)
    rows = query(account, env, ns, SELECT, [delivery_id], ["record", "status"])
    check(len(rows) == 1 and len(rows[0]) == 2)
    data, status = rows[0]
    return json.loads(data, object_pairs_hook=unique), status


def sealed(policy):
    from pathlib import Path

    from local_archive import exclusive

    dest = Path(policy["RADAR_SEALED_FILE"])
    check(dest.is_absolute() and dest.parent.resolve() == dest.parent and not dest.exists())
    check(dest.parent.stat().st_uid == os.getuid() and dest.parent.stat().st_mode & 0o777 == 0o700)
    backup, entries = read_seal(policy)
    exclusive(dest, json.dumps(backup).encode())
    return len(entries)


def read_seal(policy):
    from verify_hit import sha256

    account, env, ns = target(policy)
    chunks, bookmark = [], None
    digest = policy["RADAR_BACKUP_SHA256"]
    while True:
        rows = query(account, env, ns, SEALED, [len(chunks)], ["part", "chunk", "hash", "bookmark"],
                     policy["RADAR_SEAL_REVISION"])
        for part, chunk, checksum, mark in rows:
            check(part == len(chunks) < 200 and mark and mark == (bookmark or mark) and checksum == digest)
            chunks.append(chunk)
            bookmark = mark
        if len(rows) < 8:
            break
    data = "".join(chunks)
    check(bookmark and sha256(data) == digest)
    entries = unique(json.loads(data, object_pairs_hook=unique))
    check(entries["controller"]["revision"] == policy["RADAR_PRIOR_REVISION"])
    return {"bookmark": bookmark, "data": data, "hash": digest}, entries


def inventory(policy):
    from pathlib import Path

    from local_archive import exclusive

    target_path = Path(policy["RADAR_INVENTORY"])
    check(
        target_path.is_absolute() and not target_path.exists() and target_path.parent.resolve() == target_path.parent
    )
    mode = target_path.parent.stat()
    check(mode.st_uid == os.getuid() and mode.st_mode & 0o777 == 0o700)
    account, env, ns = target(policy)
    after = int(policy.get("RADAR_AFTER_ROW", "0"))
    rows = query(account, env, ns, INVENTORY, [after], ["rowid", "delivery_id", "status", "record"])
    entries = []
    for number, attempt, status, data in rows:
        check(type(number) is int and number > after)
        after = number
        record = json.loads(data, object_pairs_hook=unique)
        wire = record["envelope"]
        check(wire["delivery_id"] == attempt and wire["kind"] == "radar_cloud_hit_v2")
        hit = wire["hit"]
        entries.append(
            {
                "delivery_id": attempt,
                "status": status,
                "source": hit["source"],
                "event_id": hit["event_id"],
                "revision": record["revision"],
                "generation": record["generation"],
                "detected_at": hit["detected_at"],
                "persisted_at": record["persisted_at"],
                "sent_at": record["sent_at"],
                "disposition": record["disposition"],
            }
        )
    exclusive(
        target_path, json.dumps({"entries": entries, "after": after, "more_possible": len(rows) == 100}).encode()
    )
    return len(rows)


if __name__ == "__main__":
    import sys

    try:
        check(sys.argv[1:] in (["--inventory"], ["--sealed"]) and os.environ["RADAR_PROOF_MODE"] == "durable-v2")
        print("records", (sealed if sys.argv[1] == "--sealed" else inventory)(os.environ))
    except Exception:  # noqa: BLE001 - never print CLI arguments or management data
        sys.exit("hold")
