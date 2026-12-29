"""Local radar-hit adapter. No request input, webhook URL or publication client."""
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


def select(policy, read=local):
    hook, automation = verify_binding(policy, read)
    session = policy["ORCA_AGENT_SESSION_ID"].removeprefix("orca_session_id:")
    require(session)
    runs = result(read("automations", "runs", "--id", automation, "--limit", "100"))["runs"]
    run, = [r for r in runs if r.get("chatSessionId") == session]
    require(run["status"] == "running" and run["trigger"] == "event" and run["automationId"] == automation)
    require(run["id"] and type(run["runNumber"]) is int and run["runNumber"] > 0)
    require(sum(r["id"] == run["id"] or r["runNumber"] == run["runNumber"] for r in runs) == 1)
    args = ("webhooks", "calls", "--hook", hook)
    calls = result(read(*args))["calls"]
    call, = [r for r in calls if r.get("runId") == run["id"] or r.get("runNumber") == run["runNumber"]]
    require(call["runId"] == run["id"] and type(call["runNumber"]) is int and call["runNumber"] == run["runNumber"])
    ident, ms = call["callId"], call["receivedAt"]
    require(type(ms) is int and 0 < ms <= run["startedAt"] and call["state"] != "ignored")
    require(re.fullmatch("call_[a-zA-Z0-9_-]+", ident) and sum(c["callId"] == ident for c in calls) == 1)
    pins = dict(policy, RADAR_CALL_ID=ident, RADAR_RECEIVED_MS=str(ms))
    raw = read(*args, "--call", ident)
    normalize(raw, pins, True)
    return raw, pins


def intake(policy, action, cli=local, **dependencies):
    require(policy["RADAR_PROOF_MODE"] == "durable-v2" and action in ("inspect", "sync", "review"))
    raw, pins = select(policy, cli)
    if action == "inspect":
        return process(raw, pins, "verify", **dependencies)
    require(process(raw, pins, "sync", **dependencies) == "synced")
    if action == "sync":
        return "synced"
    require(process(raw, pins, "claim", **dependencies) == "claimed")
    body, received = normalize(raw, pins, True)
    return {"status": "claimed", "received_at": received, "delivery_id": body["delivery_id"], "hit": body["hit"]}


if __name__ == "__main__":
    try:
        action, = sys.argv[1:]
        print(json.dumps(intake(os.environ, action), ensure_ascii=False))
    except Exception:  # noqa: BLE001 - no server data on refusal
        sys.exit("hold")
