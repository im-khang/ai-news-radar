"""Private, append-only state for the local precheck."""

import fcntl
import json
import os
import stat
import time
from contextlib import contextmanager

from x_sources import AUTHORS, UNIT, WATCH, WINDOW, require, unique

TERM = 14 * 86400
INTERVAL = 180
CAP = 6720
BUDGET = 1_750_000
FILES = ("backup.jsonl", "events.jsonl")


def encode(event):
    return (json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n").encode()


def check_dir(root):
    require(root.is_absolute() and root.resolve() == root and root.is_dir())
    info = root.stat()
    require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)


def open_file(path):
    fd = os.open(path, os.O_NOFOLLOW | os.O_RDWR | os.O_APPEND)
    stream = os.fdopen(fd, "r+b", buffering=0)
    info = os.fstat(fd)
    if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and os.path.samestat(info, path.stat())):
        stream.close()
        raise PermissionError
    return stream


def create(root, setup):
    check_dir(root)
    require(not any(os.path.lexists(root / p) for p in FILES))
    payload = encode({"kind": "setup", **setup})
    for name in FILES:
        fd = os.open(root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(fd)
        require((root / name).read_bytes() == payload)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class State:
    def __init__(self, streams, data):
        self.streams = streams
        self.started = None
        self.stopped = False
        self.paid_hold = False
        self.limit = 0
        self.keys = set()
        self.pending = {}
        self.assigned = {}
        self.story_times = {}
        self.coverage = {}
        self.route = "combined"
        self.shared = None
        self.detected = {}
        self.skipped = set()
        self.calls = {}
        self.previous = {}
        self.run_ids = set()
        self.wakes = {}
        self.taken = set()
        self.latest = {}
        self.checked_at = None
        self.counts = {n: 0 for n in AUTHORS}
        self.last = {n: 0 for n in AUTHORS}
        self.spent = self.reserved = 0
        require(data.endswith(b"\n"))
        lines = data.splitlines()
        self.setup = json.loads(lines[0], object_pairs_hook=unique)
        require(self.setup["kind"] == "setup" and set(self.setup["baseline"]) == set(AUTHORS))
        self.original = self.setup["command"]
        self.authors = AUTHORS
        self.cutover = 0
        self.floor = {}
        for name, base in self.setup["baseline"].items():
            require(base["cost"] == UNIT and isinstance(base["id"], str) and base["id"].isdigit())
            self.floor[name] = base["id"]
            if "run" in base:
                require(base["run"] not in self.run_ids)
                self.previous[name] = base["run"]
                self.run_ids.add(base["run"])
            self.last[name] = base["time"]
            self.counts[name] = 1
            self.spent += UNIT
        self.baseline = self.floor.copy()
        for line in lines[1:]:
            self.apply(json.loads(line, object_pairs_hook=unique))

    def active(self, now):
        return not self.stopped and self.started is not None and self.started <= now < self.started + TERM

    def fresh(self, item, now):
        return (self.active(now) and item["author"] in self.authors and max(self.started, self.cutover) < item["created"] <= now
                and now - item["created"] <= WINDOW
                and item["id"] not in self.skipped
                and int(item["id"]) > int(self.baseline[item["author"]]))

    def allowed(self, name, now):
        return (self.active(now) and name in self.authors and not self.paid_hold
                and (not self.cutover or now - max(self.last.values()) >= 100) and name not in self.calls
                and self.counts[name] < CAP and now - self.last[name] >= INTERVAL
                and self.spent + self.reserved + UNIT <= self.limit)

    def apply(self, e):
        kind, at = e["kind"], e["at"]
        if kind == "start":
            require(self.started is None)
            self.started = at
        elif kind == "route":
            require(not self.pending and self.wakes.keys() == self.taken and not self.calls)
            require(e["before"] == self.setup["command"] and e["route"] in ("combined", "x-only"))
            require(e["command"] and (e["route"] != "combined" or e["command"] == self.original))
            self.setup["command"] = e["command"]
            self.route = e["route"]
            self.shared = e.get("shared")
        elif kind == "switch":
            require(self.active(at) and not self.calls and not self.pending and self.wakes.keys() == self.taken)
            target = WATCH if self.authors == AUTHORS else AUTHORS
            require(e["authors"] == target and list(e["baseline"]) == list(target))
            for name, ident in e["baseline"].items():
                require(isinstance(ident, str) and ident.isascii() and ident.isdigit() and 18 <= len(ident) <= 20)
                require(ident[0] != "0" and (int(ident) >> 22) + 1288834974657 <= at * 1000)
                # A first late submission can use the last verified account-wide run as anchor.
                if self.previous:
                    self.previous.setdefault(name, self.previous[max(self.previous, key=self.last.get)])
                self.last.setdefault(name, 0)
                self.counts.setdefault(name, 0)
            self.authors = target
            self.baseline = e["baseline"].copy()
            self.floor = self.baseline.copy()
            self.cutover = at
            self.coverage = {}
            self.latest = {}
            self.checked_at = None
        elif kind == "stop":
            self.stopped = True
        elif kind == "hold":
            self.paid_hold = True
        elif kind == "budget":
            require(not self.limit and not self.stopped and not self.paid_hold)
            require(type(e["total"]) is int and self.spent < e["total"] <= BUDGET)
            self.limit = e["total"]
        elif kind == "reserve":
            name = e["name"]
            require(self.allowed(name, at) and e["cost"] == UNIT)
            self.last[name] = at
            self.counts[name] += 1
            self.reserved += UNIT
            self.calls[name] = e
        elif kind == "submitted":
            name = e["name"]
            require(self.calls[name]["kind"] == "reserve" and e["run"] not in self.run_ids)
            self.run_ids.add(e["run"])
            self.calls[name] = e
            self.last[name] = at
        elif kind == "result":
            name = e["name"]
            require(self.calls[name]["run"] == e["run"])
            self.calls.pop(name)
            self.previous[name] = e["run"]
            self.spent += e["cost"]
            self.reserved -= UNIT
            if e["cost"] != (UNIT if e["status"] == "COMPLETED" else 0):
                self.paid_hold = True
        elif kind == "scan":
            for name, value in e["health"].items():
                stat = self.coverage.setdefault(name, {"scans": 0, "ok": 0, "last_ok": 0})
                stat["scans"] += 1
                if name in e.get("readable", []) or value in ("fx", "fx-unchanged", "monid"):
                    stat["ok"] += 1
                    stat["last_ok"] = at
            self.latest.update(e["health"])
            self.checked_at = at
        elif kind == "decision":
            for ident in e["skip"]:
                self.pending.pop(ident, None)
                self.skipped.add(ident)
            if e["batch"]:
                require(e["token"] not in self.wakes)
                self.wakes[e["token"]] = e
                for item in e["batch"]:
                    if e.get("deferred"):
                        require(item["id"] in self.pending and item["id"] not in self.assigned)
                        self.assigned[item["id"]] = e["token"]
                    else:
                        self.pending.pop(item["id"])
                        self.keys.update(item["keys"])
        elif kind == "settle":
            token = e["token"]
            require(token in self.wakes and token not in self.taken)
            for item in self.wakes[token]["batch"]:
                ident = item["id"]
                if ident in e["accepted"] or ident in e["excluded"]:
                    require(self.assigned.pop(ident) == token)
                    self.pending.pop(ident)
                    if ident in e["accepted"]:
                        self.keys.update(set(item["keys"]) - set(item.get("stories", [])))
                        self.story_times.update(dict.fromkeys(item.get("stories", []), at))
                    else:
                        self.skipped.add(ident)
            if token not in self.assigned.values():
                self.taken.add(token)
        elif kind == "take":
            require(e["token"] in self.wakes and e["token"] not in self.taken)
            self.taken.add(e["token"])
        else:
            raise ValueError("unknown event")
        if kind in ("result", "scan"):
            for item in e["items"]:
                self.pending.setdefault(item["id"], item)
                self.detected.setdefault(item["id"], at)
                name = item["author"]
                if int(item["id"]) > int(self.floor[name]):
                    self.floor[name] = item["id"]

    def append(self, kind, **values):
        self.append_records([{"kind": kind, **values}])

    def append_records(self, records):
        # A recovered ID and its verified result must survive together.
        events = [{**row, "at": time.time()} for row in records]
        data = b"".join(map(encode, events))
        for event in events:
            self.apply(event)
        # Both files matched on open under flock. Every previous state remains
        # an exact prefix. Any interrupted write fences the next invocation.
        for stream in self.streams:
            end = stream.seek(0, os.SEEK_END)
            require(stream.write(data) == len(data))
            os.fsync(stream.fileno())
            stream.seek(end)
            require(stream.read() == data)


@contextmanager
def locked(root):
    check_dir(root)
    with open_file(root / FILES[1]) as live, open_file(root / FILES[0]) as backup:
        fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = live.read()
        require(data == backup.read())
        yield State((backup, live), data)
