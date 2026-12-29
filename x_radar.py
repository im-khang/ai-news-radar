"""One-shot local intake. No scheduler, outbound webhook or publication client."""

import json
import os
import secrets
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import x_sources as source
from radar import STORY_DEDUPE_WINDOW_MINUTES
from x_journal import INTERVAL, TERM, locked
from x_sources import RUN, UNIT, WINDOW, require

ROOT = Path(__file__).resolve().parent
ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"
PREFIX = "x-review-v1-"


def precheck_command(primary, root, python=sys.executable):
    """Keep the trusted GitHub shell fragment independent of X availability."""
    runner = shlex.join([python, "-E", "-s", "-B", str(root / "x_radar.py"), "tick"])
    return f"""(
{primary}
) >/dev/null 2>&1 &
radar_pid=$!
radar_rc=1
radar_x_code=0
radar_x_marker=$({runner} 2>/dev/null) || radar_x_code=$?
wait "$radar_pid" || radar_rc=$?
if [ "$radar_x_code" -eq 0 ] && [ "${{#radar_x_marker}}" -eq 44 ] && printf '%s\\n' "$radar_x_marker" | /usr/bin/grep -Eq '^x-review-v1-[a-f0-9]{{32}}$'; then
    printf '%s\\n' "$radar_x_marker"
    exit 0
fi
exit "$radar_rc" """.strip()


def repin(state, root, route, before, shared=None):
    require(before == state.setup["command"] and route in ("combined", "x-only"))
    if shared is not None:
        require(shared["RADAR_AUTOMATION_ID"] == state.setup["automation"])
        require(shared["RADAR_AUTOMATION_NAME"] in ("radar-cloudflare", "radar-hit"))
        require(set(shared) == {"RADAR_AUTOMATION_ID", "RADAR_AUTOMATION_NAME", "RADAR_HOOK_ID",
                                "RADAR_CLAIM_DIR", "RADAR_CLAIM_STORE", "RADAR_REVISION",
                                "RADAR_GENERATION", "RADAR_FROM_UTC", "RADAR_UNTIL_UTC"})
        require(all(isinstance(v, str) and v for v in shared.values()))
        require(Path(shared["RADAR_CLAIM_DIR"]).is_absolute())
    command = state.original if route == "combined" else shlex.join(
        [sys.executable, "-E", "-s", "-B", str(root / "x_radar.py"), "tick"])
    state.append("route", before=before, command=command, route=route, shared=shared)


def coverage(state, now):
    result = {}
    for name in state.authors:
        stats = state.coverage.get(name, {"scans": 0, "ok": 0, "last_ok": 0})
        gap = now - (stats["last_ok"] or state.cutover or state.started or now)
        result[name] = {**stats, "gap_seconds": int(gap), "warning": gap >= 180,
                        "ratio": stats["ok"] / stats["scans"] if stats["scans"] else None}
    return result


def safely(fn, *args):
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 - never expose service bodies, account data or stderr
        return None


def finish_paid(state, name, data, rows, health):
    if data is None:
        return
    reservation = state.calls[name]
    try:
        source.verify_run(data, reservation["run"], name)
        require(abs(source.seconds(data["createdAt"]) - reservation["at"]) <= 30)
        if data["status"] not in ("COMPLETED", "FAILED", "TIMED_OUT", "STOPPED", "BLOCKED"):
            return
        cost = source.money(data["cost"])
        accepted = data["status"] == "COMPLETED" and cost == UNIT and not source.refused(data)
    except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError):
        if not state.paid_hold:
            state.append("hold", reason="unverifiable-run")
        return
    posts = None
    if accepted and isinstance(data.get("output"), dict):
        posts = safely(source.posts, name, data["output"].get("rows"), state.floor[name], True)
    items = [i for i in posts or [] if state.fresh(i, time.time())
             and source.digest("x:" + i["id"]) not in state.keys]
    state.append("result", name=name, run=reservation["run"], cost=cost, status=data["status"], items=items)
    if not accepted:
        health[name] = "failed"
        if data["status"] == "BLOCKED" and not state.paid_hold:
            state.append("hold", reason="provider-blocked")
        return
    if posts:
        rows.extend(posts)
        health[name] = "monid"
    elif health[name] != "fx":
        health[name] = "invalid"


def recovery_records(state, requests, matches, *, archive_only=False):
    """Prepare both ledger lines together, after rechecking the reservation."""
    require(requests.keys() == matches.keys() and state.active(time.time()))
    records = []
    used = state.run_ids.copy()
    for name, (at, previous) in requests.items():
        reservation = state.calls[name]
        require(reservation["kind"] == "reserve" and reservation["at"] == at and reservation["cost"] == UNIT)
        require(state.previous[name] == previous)
        data = matches[name]
        run = data["runId"]
        source.verify_run(data, run, name)
        require(run not in used and data["status"] == "COMPLETED" and source.money(data["cost"]) == UNIT)
        require(0 <= source.seconds(data["createdAt"]) - at <= source.CREATE_WINDOW)
        used.add(run)
        posts = source.posts(name, data["output"]["rows"], state.floor[name], True)
        items = [p for p in posts if state.fresh(p, time.time()) and source.digest("x:" + p["id"]) not in state.keys]
        require(not archive_only or not items)
        records.extend([
            {"kind": "submitted", "name": name, "run": run, "reserved_at": at,
             "provider_created": data["createdAt"], "recovered": True},
            {"kind": "result", "name": name, "run": run, "cost": UNIT, "status": "COMPLETED",
             "provider_completed": data["completedAt"], "items": items},
        ])
    return records


def collect(state, pool, deadline):
    rows, health = [], {}
    free = {name: pool.submit(safely, source.timeline, name, state.floor[name], deadline) for name in state.authors}
    pending = {n: pool.submit(safely, source.fetch_run, row["run"], deadline)
               for n, row in state.calls.items() if row["kind"] == "submitted"
               and time.time() - row["at"] < WINDOW}
    # Only new reservations opt in. Earlier unknown charges require manual evidence.
    requests = {n: (r["at"], state.previous[n]) for n, r in state.calls.items()
                if r["kind"] == "reserve" and r.get("reconcile") and n in state.previous
                and source.CREATE_WINDOW <= time.time() - r["at"] < WINDOW}
    if requests:
        recovery = pool.submit(safely, source.late_runs, requests, state.run_ids.copy(), deadline - 7)
    missing = []
    state.readable = []
    for name in state.authors:
        posts = free[name].result()
        health[name] = "fx" if posts else "unavailable"
        if posts:
            state.readable.append(name)
            rows.extend(posts)
        if name in state.calls:
            if name in pending:
                finish_paid(state, name, pending[name].result(), rows, health)
            if name in state.calls and not posts:
                health[name] = "pending" if name in pending else "unknown"
        elif not posts or time.time() - max(p["created"] for p in posts) > INTERVAL:
            # A recent HTTP Date alone cannot prove a cached timeline is current.
            if posts:
                health[name] = "fx-unchanged"
            if state.allowed(name, time.time()):
                missing.append(name)
    if requests:
        matches = recovery.result()
        records = safely(recovery_records, state, requests, matches) if matches else None
        if records:
            state.append_records(records)
            health.update(dict.fromkeys(requests, "monid"))
    if missing and state.cutover:
        missing = [min(missing, key=lambda n: (n in state.readable,
                       max(state.coverage.get(n, {}).get("last_ok", 0), state.last[n])))]
    if missing and deadline - time.monotonic() > 9:
        rate = pool.submit(safely, source.price, deadline)
        balance = pool.submit(safely, source.funds, deadline)
        approved = rate.result()
        if approved != UNIT:
            if approved is not None:
                state.append("hold", reason="price")
            return rows, health
        funds = balance.result()
        if funds is None or funds < UNIT * len(missing):
            return rows, health
        jobs = {}
        keep = 7 if state.pending or any(state.fresh(r, time.time()) for r in rows) else 1
        submit_by = deadline - keep
        for name in missing:
            if state.allowed(name, time.time()) and submit_by - time.monotonic() > 9:
                state.append("reserve", name=name, cost=UNIT, reconcile=True)
                jobs[pool.submit(source.submit, name, submit_by)] = name
        for job in as_completed(jobs):
            name = jobs[job]
            try:
                result = job.result()
            except (subprocess.TimeoutExpired, TimeoutError):
                health[name] = "unknown-timeout"
                continue
            except Exception:  # noqa: BLE001 - never log service bodies or credentials
                health[name] = "unknown-error"
                continue
            run = result.get("runId") if isinstance(result, dict) else None
            if not isinstance(run, str) or not RUN.fullmatch(run) or run in state.run_ids:
                health[name] = "unknown-id"
                continue
            state.append("submitted", name=name, run=result["runId"])
            health[name] = "pending"
            if result.get("input") and result.get("createdAt") and result.get("cost"):
                finish_paid(state, name, result, rows, health)
        # Spend only the unused part of this precheck on a bounded read.
        # Never wait here when either source already has a possible new item.
        wait = min(12, int(deadline - time.monotonic()) - 8)
        if wait > 0 and not state.pending and not any(state.fresh(r, time.time()) for r in rows):
            reads = {n: pool.submit(safely, source.fetch_run, state.calls[n]["run"], deadline - 7, wait)
                     for n in jobs.values() if n in state.calls and state.calls[n]["kind"] == "submitted"}
            for name, read in reads.items():
                finish_paid(state, name, read.result(), rows, health)
    return rows, health


def tick(state, deadline):
    if state.started is None and not state.stopped:
        state.append("start")
    if not state.active(time.time()):
        return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        rows, health = collect(state, pool, deadline)
        # Never use the moving high-water mark to discard late arrivals.
        fresh = {r["id"]: r for r in rows if state.fresh(r, time.time()) and
                 source.digest("x:" + r["id"]) not in state.keys}
        state.append("scan", health=health, readable=state.readable, items=list(fresh.values()))
        now = time.time()
        skip = [ident for ident, row in state.pending.items() if ident not in state.assigned and not state.fresh(row, now)]
        queue = [row for ident, row in state.pending.items() if ident not in skip and ident not in state.assigned]
        if not queue and not skip:
            return None
        batch = []
        if queue:
            main = pool.submit(safely, source.main_keys, deadline)
            reads = [pool.submit(safely, source.readback, row, deadline) for row in queue]
            shared = main.result()
            if shared is None:
                return None
            used = shared | state.keys | {k for k, at in state.story_times.items()
                                          if now - at <= STORY_DEDUPE_WINDOW_MINUTES * 60}
            for token in set(state.assigned.values()):
                for row in state.wakes[token]["batch"]:
                    used.update(row["keys"])
            for read in reads:
                item = read.result()
                if not item:
                    continue
                if used.intersection(item["keys"]) or not state.fresh(item, time.time()):
                    skip.append(item["id"])
                    continue
                batch.append(item)
                used.update(item["keys"])
        if not state.active(time.time()) or not (batch or skip):
            return None
        token = PREFIX + secrets.token_hex(16) if batch else None
        state.append("decision", deferred=True, batch=batch, token=token, skip=skip)
        return token


def scheduled(state, history, session, now):
    require(session and state.active(now))
    rows = [r for r in history if r.get("chatSessionId") == session]
    require(len(rows) == 1)
    run = rows[0]
    require(run["automationId"] == state.setup["automation"] and run["trigger"] == "scheduled")
    require(run["status"] in ("running", "dispatched") and run["sessionKind"] == "chat")
    require(not any(run.get(k) is not None for k in ("completedAt", "endedAt", "error", "outputSnapshot", "event")))
    require(type(run["runNumber"]) is int and run["runNumber"] > 0)
    require(sum(r.get("runNumber") == run["runNumber"] for r in history) == 1)
    require(type(run["dispatchedAt"]) is int and run["startedAt"] <= run["dispatchedAt"] <= now * 1000)
    require(isinstance(run["id"], str) and run["id"])
    require(sum(r.get("id") == run["id"] for r in history) == 1)
    require(type(run["scheduledFor"]) is int and 0 <= run["startedAt"] - run["scheduledFor"] < 60000)
    check = run["precheckResult"]
    require(check["command"] == state.setup["command"] and check["timedOut"] is False and not check.get("error"))
    require(type(check["exitCode"]) is int and check["exitCode"] == 0 and check["stdoutTruncated"] is False)
    token = check["stdout"].removesuffix("\n")
    require(token in state.wakes and token not in state.taken)
    require(sum(((r.get("precheckResult") or {}).get("stdout") or "").strip() == token for r in history) == 1)
    event = state.wakes[token]
    require(run["startedAt"] <= check["startedAt"] <= event["at"] * 1000 <= check["completedAt"] <= now * 1000)
    require(type(check["completedAt"]) is int and check["completedAt"] - check["startedAt"] <= 35000)
    require(0 <= now - event["at"] <= WINDOW)
    return token, run["id"]


def take(state, history, session, deadline, refresh=None):
    token, run = scheduled(state, history, session, time.time())
    if state.shared:
        sys.path.insert(0, str(ROOT / "cloudflare"))
        from intake import verify_binding
        require(state.shared["RADAR_AUTOMATION_ID"] == state.setup["automation"])
        verify_binding(state.shared)
    selected = next(r for r in history if r.get("id") == run)
    received_ms = selected["precheckResult"]["completedAt"]
    event = state.wakes[token]
    shared = safely(source.main_keys, deadline)
    require(shared is not None)
    accepted, excluded = [], []
    for item in event["batch"]:
        ident = item["id"]
        if event.get("deferred") and state.assigned.get(ident) != token:
            continue
        if shared.intersection(item["keys"]) or not state.fresh(item, time.time()):
            excluded.append(ident)
            continue
        candidate = {k: item[k] for k in ("author", "id", "created", "quote")}
        checked = safely(source.readback, candidate, deadline)
        if checked is None:
            continue
        if "stories" not in item:
            checked.pop("stories", None)
        if checked != item or not state.fresh(item, time.time()):
            excluded.append(ident)
            continue
        if state.shared:
            from verify_hit import claim_x
            try:
                def guard():
                    verify_binding(state.shared)
                    latest = refresh()
                    require(scheduled(state, latest, session, time.time()) == (token, run))
                    current = next(r for r in latest if r.get("id") == run)
                    require(all(current[k] == selected[k] for k in
                                ("runNumber", "scheduledFor", "startedAt", "dispatchedAt", "precheckResult")))

                require(callable(refresh))
                claim_x(checked, state.shared, guard=guard)
            except FileExistsError:
                excluded.append(ident)
                continue
        accepted.append({k: v for k, v in item.items() if k not in ("keys", "stories")})
    if event.get("deferred"):
        state.append("settle", token=token, run=run, accepted=[i["id"] for i in accepted], excluded=excluded)
    else:
        state.append("take", token=token, run=run, count=len(accepted))
    require(accepted)
    return {"kind": "x_review_only_v1", "run_id": run, "wake_at": state.wakes[token]["at"],
            "items": [{**i, "detected_at": state.detected[i["id"]],
                       "precheck_completed_ms": received_ms,
                       "publication_to_precheck_ms": received_ms - round(i["created"] * 1000)} for i in accepted],
            "spent_micro_usd": state.spent, "reserved_micro_usd": state.reserved}


def history(automation):
    raw = subprocess.run([ORCA, "automations", "runs", "--environment", "local",
                          "--id", automation, "--limit", "20", "--json"],
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=6, check=True)
    result = source.decode(raw.stdout)
    require(result["ok"] is True)
    return result["result"]["runs"]


def main(args):
    deadline = time.monotonic() + 26
    with locked(ROOT) as state:
        if args == ["tick"]:
            result = tick(state, deadline)
            if not result:
                return 1
            print(result)
        elif args == ["take"]:
            session = os.environ["ORCA_AGENT_SESSION_ID"].removeprefix("orca_session_id:")

            def refresh():
                return history(state.setup["automation"])

            print(json.dumps(take(state, refresh(), session, deadline, refresh)))
        elif args == ["health"]:
            print(json.dumps({"active": state.active(time.time()), "started": state.started,
                              "until": state.started + TERM if state.started else None, "stopped": state.stopped,
                              "coverage": coverage(state, time.time()), "route": state.route, "authors": list(state.authors), "cutover": state.cutover, "latest": state.latest, "checked_at": state.checked_at, "paid_hold": state.paid_hold,
                              "limit_micro_usd": state.limit, "calls": state.counts, "pending": len(state.pending),
                              "spent_micro_usd": state.spent, "reserved_micro_usd": state.reserved,
                              "unresolved": len(state.calls), "wakes": len(state.wakes), "taken": len(state.taken)}))
        elif len(args) == 2 and args[0] == "repin":
            config = source.decode(sys.stdin.buffer.read(16385))
            require(set(config) == {"before", "shared"} and config["shared"])
            repin(state, ROOT, args[1], config["before"], config["shared"])
        elif args == ["expire-held"]:
            now = time.time()
            for token in set(state.assigned.values()):
                if now - state.wakes[token]["at"] > WINDOW:
                    ids = [k for k, v in state.assigned.items() if v == token]
                    state.append("settle", token=token, run=None, accepted=[], excluded=ids)
        elif args == ["switch"]:
            baseline = source.decode(sys.stdin.buffer.read(4096))
            target = source.WATCH if state.authors == source.AUTHORS else source.AUTHORS
            state.append("switch", authors=target, baseline=baseline)
        elif args == ["check-main"]:
            story = source.decode(sys.stdin.buffer.read(16385))
            require(set(story) == {"title", "url"} and source.normalize_story_url(story["url"]))
            print("overlap" if source.signatures(story["title"], story["url"]) & state.keys else "no-match")
        elif len(args) == 2 and args[0] == "budget":
            state.append("budget", total=int(args[1]))
        elif args == ["free-only"]:
            if not state.paid_hold:
                state.append("hold", reason="operator")
        elif args == ["stop"]:
            if not state.stopped:
                state.append("stop")
        else:
            raise ValueError
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:  # noqa: BLE001 - fail closed, including an interrupted journal
        sys.exit(2)
