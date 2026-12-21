#!/usr/bin/env python3
"""Merge a stale local radar state into the latest remote state without losing seen items."""

import copy
import json
import os
import re
import sys
from datetime import datetime

LAST_WEBHOOK_KEY = "last_webhook_at"
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
KNOWN_KEYS = {"version", "sources", "daily_counts", LAST_WEBHOOK_KEY}
MISSING = object()


def valid_stamp(value):
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not STAMP_RE.match(text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def valid_date(value):
    if not isinstance(value, str) or not DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def valid_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def valid_version(value):
    return isinstance(value, int) and not isinstance(value, bool)


def merge_values(local, remote):
    """Keep both sides, with remote winning conflicts and local-only keys preserved."""
    if isinstance(local, dict) and isinstance(remote, dict):
        merged = {}
        for key in sorted(set(local) | set(remote)):
            if key in local and key in remote:
                merged[key] = merge_values(local[key], remote[key])
            elif key in remote:
                merged[key] = copy.deepcopy(remote[key])
            else:
                merged[key] = copy.deepcopy(local[key])
        return merged
    return copy.deepcopy(remote)


def merge_sources(local, remote):
    local_map = local if isinstance(local, dict) else {}
    remote_map = remote if isinstance(remote, dict) else {}
    merged = {}
    for key in sorted(set(local_map) | set(remote_map)):
        if key in local_map and key in remote_map:
            merged[key] = merge_values(local_map[key], remote_map[key])
        elif key in remote_map:
            merged[key] = copy.deepcopy(remote_map[key])
        else:
            merged[key] = copy.deepcopy(local_map[key])
    return merged


def merge_daily_entry(local_entry, remote_entry):
    if not isinstance(local_entry, dict) or not isinstance(remote_entry, dict):
        return copy.deepcopy(remote_entry if isinstance(remote_entry, dict) else local_entry)
    local_date = local_entry.get("date")
    remote_date = remote_entry.get("date")
    local_date_ok = valid_date(local_date)
    remote_date_ok = valid_date(remote_date)
    if local_date_ok and remote_date_ok and local_date != remote_date:
        newer, older = (local_entry, remote_entry) if local_date > remote_date else (remote_entry, local_entry)
        entry = merge_values(older, newer)
        entry["date"] = newer["date"]
        if valid_count(newer.get("count")):
            entry["count"] = newer["count"]
        else:
            entry.pop("count", None)
        return entry
    if local_date_ok and not remote_date_ok:
        entry = merge_values(remote_entry, local_entry)
        entry["date"] = local_date
        if valid_count(local_entry.get("count")):
            entry["count"] = local_entry["count"]
        else:
            entry.pop("count", None)
        return entry
    if remote_date_ok and not local_date_ok:
        entry = merge_values(local_entry, remote_entry)
        entry["date"] = remote_date
        if valid_count(remote_entry.get("count")):
            entry["count"] = remote_entry["count"]
        else:
            entry.pop("count", None)
        return entry
    entry = merge_values(local_entry, remote_entry)
    counts = [value for value in (local_entry.get("count"), remote_entry.get("count")) if valid_count(value)]
    if counts:
        entry["count"] = max(counts)
    return entry


def merge_daily_counts(local, remote):
    local_map = local if isinstance(local, dict) else {}
    remote_map = remote if isinstance(remote, dict) else {}
    merged = {}
    for key in sorted(set(local_map) | set(remote_map)):
        if key in local_map and key in remote_map:
            merged[key] = merge_daily_entry(local_map[key], remote_map[key])
        elif key in remote_map:
            merged[key] = copy.deepcopy(remote_map[key])
        else:
            merged[key] = copy.deepcopy(local_map[key])
    return merged


def merge_states(local, remote):
    if not isinstance(local, dict) or not isinstance(remote, dict):
        raise ValueError("state must be a JSON object")
    merged = {}
    if "sources" in local or "sources" in remote:
        merged["sources"] = merge_sources(local.get("sources"), remote.get("sources"))
    if "daily_counts" in local or "daily_counts" in remote:
        merged["daily_counts"] = merge_daily_counts(local.get("daily_counts"), remote.get("daily_counts"))

    local_stamp = local.get(LAST_WEBHOOK_KEY, MISSING)
    remote_stamp = remote.get(LAST_WEBHOOK_KEY, MISSING)
    local_stamp_ok = local_stamp is not MISSING and valid_stamp(local_stamp)
    remote_stamp_ok = remote_stamp is not MISSING and valid_stamp(remote_stamp)
    if local_stamp_ok and remote_stamp_ok:
        if local_stamp.strip() > remote_stamp.strip():
            merged[LAST_WEBHOOK_KEY] = copy.deepcopy(local_stamp)
        else:
            merged[LAST_WEBHOOK_KEY] = copy.deepcopy(remote_stamp)
    elif remote_stamp_ok:
        merged[LAST_WEBHOOK_KEY] = copy.deepcopy(remote_stamp)
    elif local_stamp_ok:
        merged[LAST_WEBHOOK_KEY] = copy.deepcopy(local_stamp)
    elif remote_stamp is not MISSING:
        merged[LAST_WEBHOOK_KEY] = copy.deepcopy(remote_stamp)

    local_version = local.get("version", MISSING)
    remote_version = remote.get("version", MISSING)
    versions = [value for value in (local_version, remote_version) if valid_version(value)]
    if versions:
        merged["version"] = max(versions)
    elif remote_version is not MISSING:
        merged["version"] = copy.deepcopy(remote_version)
    elif local_version is not MISSING:
        merged["version"] = copy.deepcopy(local_version)

    for key in sorted((set(local) | set(remote)) - KNOWN_KEYS):
        if key in local and key in remote:
            merged[key] = merge_values(local[key], remote[key])
        elif key in remote:
            merged[key] = copy.deepcopy(remote[key])
        else:
            merged[key] = copy.deepcopy(local[key])
    return merged


def canonical_json(state):
    return json.dumps(state, indent=2, sort_keys=True) + "\n"


def load_state_file(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("state file is not a JSON object: %s" % path)
    return data


def write_state_file(state, output_path):
    directory = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(directory, exist_ok=True)
    temp_path = output_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        handle.write(canonical_json(state))
    os.replace(temp_path, output_path)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("usage: python3 merge_state.py <local.json> <remote.json> <output.json>", file=sys.stderr)
        return 2
    local_path, remote_path, output_path = args
    try:
        local = load_state_file(local_path)
        remote = load_state_file(remote_path)
        write_state_file(merge_states(local, remote), output_path)
    except (OSError, ValueError) as exc:
        print("merge_state error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
