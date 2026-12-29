"""Local radar-hit adapter. No request input, webhook URL or publication client."""
import time
import json
import os
import re
import subprocess
import sys

from verify_hit import distinct, normalize, process, require

ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"


def local(*args):
    return subprocess.run([ORCA, *args, "--environment", "local", "--json"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True).stdout


def result(raw):
    obj = json.loads(raw, object_pairs_hook=distinct)
    require(obj["ok"] is True and not obj.get("error"))
    return obj["result"]


def verify_binding(policy, read=local):
    hook, automation = policy["RADAR_HOOK_ID"], policy["RADAR_AUTOMATION_ID"]
    name = policy["RADAR_AUTOMATION_NAME"]
    require(name in ("radar-hit", "radar-cloudflare") and automation and re.fullmatch("wh_[a-zA-Z0-9_-]+", hook))
    hooks = result(read("webhooks", "list", "--bot", "marketing"))["hooks"]
    binding, = [h for h in hooks if h["hookId"] == hook or h.get("automationId") == automation]
    require(binding["automationId"] == automation and binding["hookId"] == hook
            and binding["automationName"] == name and binding["state"] == "live")
    return hook, automation


def select(policy, read=local, *, retired=False, now=None):
    hook, automation = verify_binding(policy, read)
    session = policy["RADAR_RETIRED_SESSION" if retired else "ORCA_AGENT_SESSION_ID"].removeprefix("orca_session_id:")
    require(session)
    runs = result(read("automations", "runs", "--id", automation, "--limit", "100"))["runs"]
    run, = [r for r in runs if r.get("chatSessionId") == session]
    if retired:
        require(run["status"] in ("completed", "failed") and run["id"] == policy["RADAR_RUN_ID"])
        require(str(run["runNumber"]) == policy["RADAR_RUN_NUMBER"])
    else:
        require(run["status"] in ("running", "dispatched") and run["sessionKind"] == "chat")
        require(not any(run.get(k) is not None for k in ("completedAt", "endedAt", "error", "outputSnapshot")))
        current = (now.timestamp() if now else time.time()) * 1000
        require(type(run["startedAt"]) is int and type(run["dispatchedAt"]) is int)
        require(run["startedAt"] <= run["dispatchedAt"] <= current)
        require(run["triggeredBy"] == {"source": "webhook", "event": "call"})
    require(run["trigger"] == "event" and run["automationId"] == automation)
    require(isinstance(run["id"], str) and run["id"] and type(run["runNumber"]) is int and run["runNumber"] > 0)
    require(sum(r["id"] == run["id"] or r["runNumber"] == run["runNumber"] for r in runs) == 1)
    args = ("webhooks", "calls", "--hook", hook)
    calls = result(read(*args))["calls"]
    call, = [r for r in calls if r.get("runId") == run["id"] or r.get("runNumber") == run["runNumber"]]
    require(call["runId"] == run["id"] and type(call["runNumber"]) is int and call["runNumber"] == run["runNumber"])
    ident, ms = call["callId"], call["receivedAt"]
    require(type(ms) is int and 0 < ms <= run["startedAt"] and call["state"] != "ignored")
    require(re.fullmatch("call_[a-zA-Z0-9_-]+", ident) and sum(c["callId"] == ident for c in calls) == 1)
    if retired:
        require(ident == policy["RADAR_CALL_ID"] and str(ms) == policy["RADAR_RECEIVED_MS"])
    else:
        event = run["event"]
        require(call["state"] in ("started", "running"))
        require(event["source"] == "webhook" and event["event"] == "call")
        require(event["webhook"]["hookId"] == hook and event["webhook"]["callId"] == event["key"] == ident)
        require(event["occurredAt"] == run["scheduledFor"] == ms and current - ms <= 300000)
    pins = dict(policy, RADAR_CALL_ID=ident, RADAR_RECEIVED_MS=str(ms),
                RADAR_RUN_ID=run["id"], RADAR_RUN_NUMBER=str(run["runNumber"]))
    raw = read(*args, "--call", ident)
    normalize(raw, pins, True)
    if not retired:
        require((now.timestamp() if now else time.time()) * 1000 - ms <= 300000)
    return raw, pins


def intake(policy, action, cli=local, **dependencies):
    require(policy["RADAR_PROOF_MODE"] == "durable-v2" and action in ("inspect", "sync", "review"))
    raw, pins = select(policy, cli, now=dependencies.get("now"))

    def guard():
        latest, current = select(policy, cli, now=dependencies.get("now"))
        require(current == pins and normalize(latest, current, True) == normalize(raw, pins, True))

    dependencies["guard"] = guard
    if action == "inspect":
        return process(raw, pins, "verify", **dependencies)
    require(process(raw, pins, "sync", **dependencies) == "synced")
    if action == "sync":
        return "synced"
    require(process(raw, pins, "claim", **dependencies) == "claimed")
    body, received = normalize(raw, pins, True)
    return {"status": "claimed", "received_at": received, "delivery_id": body["delivery_id"], "hit": body["hit"]}


def recover(policy, cli=local, now=None, **transport):
    """Archive one confirmed receipt under a newer lock. No claim or dispatch."""
    from datetime import datetime, timezone
    from pathlib import Path

    from claim_store import locked
    from durable_reader import read_seal
    from local_archive import sync_or_check
    from verify_hit import read_api, sha256, utc, verify

    require(policy["RADAR_PROOF_MODE"] == "durable-v2" and policy["RADAR_LOCAL_SYNC"] == "approved")
    require(policy["RADAR_DRAINED"] == "confirmed")
    generation = int(policy["RADAR_GENERATION"])
    shadow = int(policy["RADAR_SHADOW_GENERATION"])
    prior = policy["RADAR_PRIOR_REVISION"]
    seal = policy["RADAR_SEAL_REVISION"]
    require(shadow > generation > 0 and len({prior, seal, policy["RADAR_REVISION"]}) == 3)
    root = Path(policy["RADAR_CLAIM_DIR"])
    with locked(root, policy["RADAR_CLAIM_STORE"]) as (journal, active, claims):
        require(active == {"kind": "authority", "mode": "locked", "generation": shadow, "revision": policy["RADAR_LOCK_REVISION"]})
        journal.seek(0)
        authorities = [row for row in map(json.loads, journal) if row["kind"] == "authority"]
        require(authorities[-2] == {"kind": "authority", "mode": "durable-v2",
                                    "generation": generation, "revision": policy["RADAR_REVISION"]})
        _, state = read_seal(dict(policy, RADAR_REVISION=seal))
        owner = state["authority"]
        require(owner["mode"] == "shadow" and owner["generation"] == shadow and owner["revision"] == prior)
        require(state["evidence-table"] == "radar_attempt_v2")
        require(not any(k.startswith(("pending:", "unknown:")) or
                        (k.startswith("attempt:") and v["status"] == "unknown") or
                        (k.startswith("event:") and v.get("state") in (None, "unknown", "ready", "retry", "archiving"))
                        for k, v in state.items()))
        raw, pins = select(policy, cli, retired=True)
        wire, received = normalize(raw, pins, True)
        attempt = policy["RADAR_DELIVERY_ID"]
        require(wire["delivery_id"] == attempt)
        entry = state["attempt:" + attempt]
        record = entry["record"]
        hit = wire["hit"]
        event = state["event:" + hit["event_id"]]
        require(event["state"] == entry["status"] == "confirmed" and event["delivery_id"] == attempt)
        require(event["event_id"] == hit["event_id"] and event["source"] == hit["source"])
        require(event["generation"] == generation and event["revision"] == policy["RADAR_REVISION"])
        require(event["item"]["id"] == record["source_id"] and event["item"]["published"] == record["published"])
        require(event["sent_at"] == record["sent_at"] and event["persisted_at"] == record["persisted_at"])
        require(event["detected"] == round(utc(hit["detected_at"]).timestamp() * 1000))
        instant = now or datetime.now(timezone.utc)
        require(int(policy["RADAR_RECEIVED_MS"]) <= state["controller"]["last"] <= instant.timestamp() * 1000)
        require(utc(policy["RADAR_RECOVERY_FROM"]) <= instant < utc(policy["RADAR_RECOVERY_UNTIL"]))
        evidence = {"call_id": pins["RADAR_CALL_ID"]}
        get = transport.pop("get", read_api)
        verify(wire, received, pins, get, utc(received), evidence,
               read=lambda *_: (record, entry["status"]), storage=True)
        tokens = {sha256("delivery:" + attempt), sha256("call:" + evidence["call_id"])}
        require(not any(tokens.intersection(row["keys"]) for row in claims))
        write_policy = dict(policy, RADAR_UNTIL_UTC=policy["RADAR_RECOVERY_UNTIL"])
        sync_or_check(root, evidence, write_policy, True, get, now=now, **transport)
    return "synced"


if __name__ == "__main__":
    try:
        action, = sys.argv[1:]
        if action == "recover":
            print(recover(os.environ))
        else:
            print(json.dumps(intake(os.environ, action), ensure_ascii=False))
    except Exception:  # noqa: BLE001 - no server data on refusal
        sys.exit("hold")
