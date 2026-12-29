"""Prepare a private build input from the same registry and published state as radar.py."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radar

root = Path(__file__).resolve().parent.parent


def generate():
    keys = {source["key"] for source in radar.SOURCES}
    assert len(keys) == len(radar.SOURCES) == 75
    sha = os.getenv("RADAR_BASE", "")
    if sha:
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("Expected a pinned public state revision")
        raw = subprocess.check_output([
            "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
            f"repos/im-khang/ai-news-radar/contents/state/seen.json?ref={sha}",
        ], timeout=30)
    else:
        raw = (root / "state" / "seen.json").read_bytes()
    state = json.loads(raw)
    # Never include credentials, environment settings or the private archive.
    seen = {key: state["sources"][key]["seen"] for key in sorted(keys)}
    assert all(isinstance(entry, dict) and entry for entry in seen.values())
    return {"sources": radar.SOURCES, "keywords": radar.AI_KEYWORDS, "seen": seen,
            "daily": state["daily_counts"], "stories": state["sent_stories"],
            "sha": sha, "digest": hashlib.sha256(raw).hexdigest(),
            "window": radar.STORY_DEDUPE_WINDOW_MINUTES, "cap": radar.AI_TLDR_RESOLVE_CAP,
            "drop": radar.PAGE_COUNT_DROP_SKIP_LIMIT, "flood": radar.FLOOD_GUARD_MAX_NEW}


def inspect_paused(packet, digest, policy):
    """Offline incident inventory only. Never supply this as export evidence."""
    from verify_hit import record_hash, require, utc

    require(set(packet) == {"revision", "generation", "hook", "automation", "start", "end", "attempts", "paused"})
    require(record_hash(packet) == digest)
    require(packet["revision"] == policy["RADAR_REVISION"] and
            packet["generation"] == int(policy["RADAR_GENERATION"]) and
            packet["hook"] == policy["RADAR_HOOK_ID"] and
            packet["automation"] == policy["RADAR_AUTOMATION_ID"])
    start, end = utc(packet["start"]), utc(packet["end"])
    require(start < utc(policy["RADAR_FROM_UTC"]) < end)
    attempts, paused = packet["attempts"], packet["paused"]
    require(len(attempts) == len({a["event"] for a in attempts}) ==
            len({a["delivery"] for a in attempts}) == 8)
    require(len(paused) == len(set(paused)) == 7)
    require(all(re.fullmatch(r"call_[A-Za-z0-9_-]+", c) for c in paused))
    for a in attempts:
        require(set(a) == {"delivery", "event", "record", "sent", "status"})
        require(a["status"] == "accepted" and utc(policy["RADAR_FROM_UTC"]) <= utc(a["sent"]) < end)
        require(re.fullmatch(r"[0-9a-f]{64}", a["record"]))
        require(re.fullmatch(r"radar:[0-9a-f]{64}", a["event"]))
        require(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", a["delivery"]))
    return {"ready": False, "issues": ["missing-call-proof"], "digest": digest,
            "unmatched": sorted(a["delivery"] for a in attempts)}


def audit_attempts(cloud, records, start, end, policy, absences):
    """Cross-check final v2 attempts against the locked, independent local journal."""
    from claim_store import locked
    from local_archive import saved_receipt, sync_link
    from verify_hit import aliases, record_hash, require, sha256, utc, verify_durable

    final = {}
    for key, entry in cloud.items():
        if not key.startswith("attempt:"):
            continue
        require(cloud["evidence-table"] == "radar_attempt_v2")
        record, status = entry["record"], entry["status"]
        wire = record["envelope"]
        hit, attempt = wire["hit"], wire["delivery_id"]
        require(key == "attempt:" + attempt and wire["kind"] == "radar_cloud_hit_v2")
        event = cloud["event:" + hit["event_id"]]
        require(hit["event_id"] == event["event_id"] and hit["source"] == event["source"])
        require(hit["generation"] == event["generation"] == record["generation"])
        require(record["source_id"] == event["item"]["id"] and record["published"] == event["item"]["published"])
        require(round(utc(hit["detected_at"]).timestamp() * 1000) == event["detected"])
        require(record["persisted_at"] == event["persisted_at"])
        if status == "shadow":
            require(event["state"] == record["disposition"] == "shadow" and record["sent_at"] is None)
            continue
        require(record["revision"] == event["revision"])
        if status == "retry":
            require(event["delivery_id"] != attempt and utc(record["sent_at"]) <= utc(event["sent_at"]))
            continue
        require(event["delivery_id"] == attempt and status == event["state"])
        require(record["sent_at"] == event.get("sent_at"))
        require(status in ("accepted", "confirmed", "archive-only", "absent", "error"))
        if status in ("absent", "error"):
            require(record_hash(absences) == policy["RADAR_ABSENCE_SHA256"])
            proof = absences[attempt]
            require(proof == {"result": "no-call", "status": status, "record": record_hash(record),
                                  "checked_at": proof["checked_at"]})
            require(record["disposition"] == "review" and utc(hit["detected_at"]) <= utc(record["persisted_at"])
                    <= utc(record["sent_at"]) <= utc(proof["checked_at"]) <= end)
            if status == "error":
                require(400 <= event["http"] < 500 and event["http"] != 408)
        final[attempt] = entry

    pending = []
    for key, event in cloud.items():
        if not key.startswith("event:") or "delivery_id" not in event:
            continue
        entry = final[event["delivery_id"]]
        record = entry["record"]
        require(record["envelope"]["hit"]["event_id"] == event["event_id"])
        ident = event["source"], event["item"]["id"]
        if utc(record["envelope"]["hit"]["detected_at"]) < start and ident not in records:
            continue
        matches = [r for r in records.get(ident, []) if r["origin"] == "cloud"]
        require(len(matches) == 1)
        if entry["status"] not in ("absent", "error"):
            require(matches[0]["stored"])
        pending.append((entry, matches[0]))
    if not pending:
        return
    require(policy["RADAR_PROOF_MODE"] == "durable-v2")
    root = Path(policy["RADAR_CLAIM_DIR"])
    with locked(root, policy["RADAR_CLAIM_STORE"]) as (_, active, claims):
        require(active["mode"] == "locked" and active["generation"] > int(policy["RADAR_GENERATION"]))
        for entry, r in pending:
            record, status = entry["record"], entry["status"]
            wire = record["envelope"]
            hit = wire["hit"]
            require(r["delivery_id"] == wire["delivery_id"] and r["event_id"] == hit["event_id"])
            require(hit["kind"] == "radar_cloud_hit_v1" and hit["generation"] == int(policy["RADAR_GENERATION"]))
            require(len(hit["lines"]) == 1 and hit["lines"][0].split(" | ")[2:4] == [r["title"], r["url"]])
            archived = status == "archive-only"
            call, receipt = r.get("call_id"), r.get("received_at")
            if status in ("absent", "error"):
                require(record["revision"] == policy["RADAR_REVISION"] and record["base"] == policy["RADAR_HANDOFF_SHA"])
                require(call is None and receipt is None and not r["stored"] and r["review"] == "excluded")
                require(not r.get("sync_commit") and not r.get("sync_blob"))
                require(utc(absences[wire["delivery_id"]]["checked_at"]) <= utc(r["at"]))
                require(not any(sha256("delivery:" + r["delivery_id"]) in row["keys"] for row in claims))
                require(not any((root / (sha256(r["event_id"]) + ext)).exists() for ext in (".before", ".synced")))
                continue
            if archived:
                require(call is None and receipt is None and r["review"] == "archive-only")
            else:
                require(re.fullmatch("[a-zA-Z0-9._:-]{1,200}", call) and r["review"] in ("reviewed", "excluded"))
            verify_durable(wire, policy, utc(hit["detected_at"]), end if archived else utc(receipt),
                           lambda *_args, pair=(record, status): pair, archived, False)
            link = sync_link(record_hash(record), policy, call, receipt)
            proof = saved_receipt(root, sha256(r["event_id"]), link, receipt or record["persisted_at"], utc(r["at"]))
            require(proof["commit"] == r["sync_commit"] and proof["blob"] == r["sync_blob"])
            token = sha256("delivery:" + r["delivery_id"])
            found = [row for row in claims if token in row["keys"]]
            require(len(found) == int(r["review"] == "reviewed"))
            if found:
                keys, _ = aliases(r)
                require(keys | {sha256("call:" + call)} <= set(found[0]["keys"]))
                require(utc(proof["synced_at"]) <= utc(found[0]["at"]) <= utc(r["at"]))


def rehearse(packet, expected_digest, policy=None):
    """Compare two frozen paths from a common cutoff. Never dispatch or edit inputs."""
    from copy import deepcopy
    from datetime import datetime, timedelta, timezone

    from verify_hit import (
        RELEASES,
        SOURCES,
        aliases,
        compact,
        distinct,
        require,
        sha256,
        utc,
    )

    start, end = utc(packet["from"]), utc(packet["until"])
    require(start < end)
    backup = packet["backup"]
    require(backup["bookmark"] and sha256(backup["data"]) == backup["hash"] == expected_digest)
    entries = json.loads(backup["data"], object_pairs_hook=distinct)
    cloud = distinct(entries)
    require(cloud["authority"]["mode"] == "shadow" and
            start.timestamp() * 1000 <= cloud["controller"]["last"] <= end.timestamp() * 1000)
    require(cloud["controller"]["revision"] == cloud["authority"]["revision"])
    base = packet["base"]
    merged = deepcopy(packet["main"])
    rows, issues, observations = {}, set(), {}
    if packet["drained"] is not True:
        issues.add("in-flight")
    seen = {}
    for k in SOURCES:
        original = base["sources"][k]["seen"]
        seen[k] = merged["sources"][k]["seen"]
        require(original and original.items() <= seen[k].items())
        marker = cloud[("cursor:" if k in RELEASES else "feed:") + k]
        require(marker["baseline"] > 0)
        for item_id in seen[k].keys() - original.keys():
            rows[k, item_id] = {"legacy"}
        for item_id, published in cloud.get("feed:" + k, {}).get("seen", {}).items():
            if item_id not in original:
                rows.setdefault((k, item_id), set()).add("cloud")
            if seen[k].get(item_id, published) != published:
                issues.add("conflicting-publication")
            seen[k].setdefault(item_id, published)
    for key, event in cloud.items():
        if key.startswith(("unknown:", "pending:")):
            issues.add("unsettled")
        if key.startswith("cursor:") and event.get("queue"):
            issues.add("pending-release")
        if key == "feed:github-trending" and event.get("pendingMeta"):
            issues.add("pending-metadata")
        if not key.startswith("event:"):
            continue
        require(key == "event:" + event["event_id"])
        at = datetime.fromtimestamp(event["detected"] / 1000, timezone.utc)
        require(at <= end)
        k, item = event["source"], event["item"]
        ident = k, item["id"]
        if event.get("state") not in ("shadow", "held", "absent", "error", "confirmed", "accepted", "archive-only", "duplicate"):
            issues.add("unsettled")
        if event.get("state") in ("error", "absent") and not event.get("delivery_id"):
            issues.add("unproven-absence")
        if at < start and item["id"] in base["sources"][k]["seen"]:
            continue
        require(ident not in observations)
        if k in RELEASES:
            repo, number = RELEASES[k]
            require(re.fullmatch(f"github:{number}:[1-9][0-9]*", event["event_id"]))
            prefix = f"tag:github.com,2008:Repository/{number}/"
            require(item["id"].startswith(prefix) and item["url"] ==
                    f"https://github.com/{repo}/releases/tag/" + item["id"].removeprefix(prefix))
        else:
            require(event["event_id"] == "radar:" + sha256(compact(ident)))
        observations[ident] = dict(item, source=k, source_id=item["id"], event_id=event["event_id"],
                                   state=event["state"])
        rows.setdefault(ident, set()).add("cloud")
        if seen[k].get(item["id"], item["published"]) != item["published"]:
            issues.add("conflicting-publication")
        seen[k].setdefault(item["id"], item["published"])

    # Both paths must independently account for any actual archive or review.
    # Evidence comes from trusted archive + review records, never HTTP success.
    records, used, reviewed, claims = {}, {}, {}, []
    for sig, value in base["sent_stories"].items():
        p = merged["sent_stories"].get(sig)
        if not p or utc(p) < utc(value):
            merged["sent_stories"][sig] = value
    for name, history in cloud.items():
        if not name.startswith("stories:"):
            continue
        # Shadow stories are predictions. Only a resolved archive/review
        # record can make a prediction authoritative.
        if type(history) is not dict:
            issues.add("invalid-story-history")
    today = end.astimezone(radar.TZ).date().isoformat()
    for r in packet["evidence"]:
        ident = r["source"], r["source_id"]
        require(ident in rows and r["origin"] in rows[ident])
        require(type(r["stored"]) is bool and r["review"] in
                ("reviewed", "archive-only", "excluded", "unknown", "pending", "absent"))
        when = utc(r["at"])
        require(start <= when <= end)
        keys, stories = aliases(r)
        obs = observations.get(ident)
        if records.get(ident):
            require(radar.normalize_story_url(records[ident][0]["url"]) == radar.normalize_story_url(r["url"]))
            require(r["origin"] not in {prev["origin"] for prev in records[ident]})
        if obs:
            if r["origin"] == "cloud" and r["stored"] and obs["state"] in ("shadow", "held"):
                issues.add("contradictory-archive")
            require(radar.normalize_story_url(obs["url"]) == radar.normalize_story_url(r["url"]))
            require(r.get("event_id", obs["event_id"]) == obs["event_id"])
            more_keys, more_stories = aliases(obs)
            keys.update(more_keys)
            stories.update(more_stories)
        if r["origin"] == "cloud" and r.get("delivery_id") and r["review"] == "reviewed":
            keys.update((sha256("delivery:" + r["delivery_id"]), sha256("call:" + r["call_id"])))
        records.setdefault(ident, []).append(r)
        if r["review"] in ("pending", "unknown", "absent"):
            issues.add("unresolved-review")
        if r["review"] in ("archive-only", "reviewed"):
            require(r["stored"])
        if r["stored"] and when.astimezone(radar.TZ).date().isoformat() == today:
            used.setdefault(r["source"], {}).setdefault(r["origin"], set()).add(ident)
        if r["review"] == "reviewed":
            for key in keys | stories:
                if key in reviewed and (key in keys or
                        abs(when - reviewed[key]) <= timedelta(minutes=radar.STORY_DEDUPE_WINDOW_MINUTES)):
                    issues.add("duplicate-review")
                reviewed[key] = when
            claims.append({"kind": "claimed", "keys": sorted(keys), "stories": sorted(stories), "at": r["at"]})
            for sig in radar.story_signatures(r):
                old = merged["sent_stories"].get(sig)
                if not old or utc(old) < when:
                    merged["sent_stories"][sig] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        audit_attempts(cloud, records, start, end, policy if policy is not None else os.environ, packet.get("absences", {}))
    except (KeyError, ValueError, TypeError, IndexError, OSError, OverflowError):
        issues.add("unproven-durable-attempt")
    result = []
    for ident, origins in sorted(rows.items()):
        evidence = records.get(ident, [])
        if not evidence:
            issues.add("missing-evidence")
        observed = observations.get(ident)
        if "legacy" in origins and not any(r["origin"] == "legacy" for r in evidence):
            issues.add("missing-legacy-proof")
        if observed and observed["state"] in ("accepted", "confirmed", "archive-only") and not any(
                r["origin"] == "cloud" and r["stored"] for r in evidence):
            issues.add("missing-cloud-proof")
        if sum(r["stored"] for r in evidence) > 1:
            issues.add("double-archive")
        subject = observed or (evidence[0] if evidence else None)
        keys, stories = aliases(subject) if subject else (set(), set())
        result.append({"source": ident[0], "item": sha256(compact(ident)), "origins": sorted(origins),
                       "event": observed["event_id"] if observed else None, "aliases": sorted(keys | stories),
                       "state": observed["state"] if observed else None,
                       "evidence": [(r["origin"], r["stored"], r["review"]) for r in evidence]})
    for k, source in SOURCES.items():
        if not source.get("daily_cap"):
            continue
        def count(state, source_key=k):
            day = state["daily_counts"].get(source_key, {})
            return day["count"] if day.get("date") == today else 0
        legacy = used.get(k, {}).get("legacy", set())
        moved = used.get(k, {}).get("cloud", set())
        total = count(base) + len(legacy | moved)
        if count(merged) != count(base) + len(legacy) or total > source["daily_cap"]:
            issues.add("unexplained-cap")
        merged["daily_counts"][k] = {"date": today, "count": total}
    merged["sent_stories"] = radar.prune_sent_stories(merged["sent_stories"], end)
    audit = {"issues": sorted(issues), "rows": result, "claims": [] if issues else claims, "ready": not issues}
    return audit, None if issues else merged


def compare_cli():
    from verify_hit import distinct, require
    try:
        require(sys.argv[1:] in (["--reconcile"], ["--export-state"]))
        packet = json.load(sys.stdin, object_pairs_hook=distinct)
        audit, state = rehearse(packet, os.environ["RADAR_BACKUP_SHA256"])
        if sys.argv[1] == "--export-state":
            require(state and not sys.stdout.isatty())
            print(json.dumps(state, ensure_ascii=False))
        else:
            print(json.dumps(audit))
        return 0 if state else 1
    except Exception:  # noqa: BLE001 - compare input contains private state
        print("hold", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(compare_cli())
    data = generate()
    out = root / "cloudflare" / ".wrangler" / "registry.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("Bundled", len(data["sources"]), "sources, state SHA256", data["digest"])
