"""Offline operator controls. No network, prompts or automated handoff."""

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from local_archive import exclusive, private_data

MODES = {"locked", "legacy", "cloud", "durable-v2"}


def require(ok):
    if not ok:
        raise ValueError("invalid claim store")


def create(root):
    require(root.is_absolute() and root.parent.is_dir() and root.resolve() == root)
    root.mkdir(mode=0o700, exist_ok=False)


def encoded(row):
    return (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode()


def initialize(root, store):
    require(re.fullmatch("[a-zA-Z0-9_-]{8,100}", store))
    create(root)
    header = {"kind": "radar_claims_v1", "store": store}
    first = {"kind": "authority", "mode": "locked", "generation": 0, "revision": "locked"}
    data = encoded(header) + encoded(first)
    exclusive(root / "claims.backup", data)
    exclusive(root / "claims.jsonl", data)


def validate(journal, store):
    from verify_hit import distinct, utc

    active, claims = None, []
    mirrored = False
    for raw in journal:
        require(raw.endswith(b"\n"))
        row = json.loads(raw, object_pairs_hook=distinct)
        if active is None:
            require(store and row == {"kind": "radar_claims_v1", "store": store})
            active = {"generation": -1}
        elif row.get("kind") == "authority":
            require(set(row) == {"kind", "mode", "revision", "generation"})
            require(type(row["generation"]) is int and row["generation"] > active["generation"])
            require(row["mode"] in MODES and type(row["revision"]) is str and row["revision"])
            mirrored |= row["mode"] == "durable-v2" or (row["mode"] == "locked" and row["generation"] == 0)
            active = row
        else:
            require(set(row) == {"kind", "keys", "stories", "at"} and row["kind"] == "claimed")
            require(type(row["keys"]) is list and row["keys"] and type(row["stories"]) is list)
            require(all(re.fullmatch("[a-f0-9]{64}", k) for k in row["keys"] + row["stories"]))
            utc(row["at"])
            claims.append(row)
    require(active and active["generation"] >= 0)
    return active, claims, mirrored


@contextmanager
def locked(root, store):
    require(root.is_absolute() and root.is_dir() and root.resolve() == root)
    require(root.stat().st_uid == os.getuid() and stat.S_IMODE(root.stat().st_mode) == 0o700)
    path = root / "claims.jsonl"
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as journal:
        fcntl.flock(fd, fcntl.LOCK_EX)
        meta = os.fstat(fd)
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.getuid())
        require(stat.S_IMODE(meta.st_mode) == 0o600 and os.path.samestat(meta, path.stat()))
        active, claims, mirrored = validate(journal, store)
        # New stores start locked. A crash or truncation on either side must
        # hold even if the shorter file happens to end at a valid newline.
        if mirrored or (root / "claims.backup").exists():
            require(private_data(root / "claims.backup") == private_data(path))
        yield journal, active, claims


def append(root, journal, row):
    # The mirror preserves each preimage as a prefix. Write it first so an
    # interrupted append can never silently give an old event a second claim.
    fd = journal.fileno()
    data = private_data(root / "claims.jsonl")
    raw = encoded(row)
    backup = root / "claims.backup"
    if backup.exists():
        require(private_data(backup) == data)
        mirror = os.open(backup, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            require(os.write(mirror, raw) == len(raw))
            os.fsync(mirror)
        finally:
            os.close(mirror)
        require(private_data(backup) == data + raw)
    else:
        # Existing v1 journals have no mirror. Keep their preimage convention.
        require(row.get("mode") != "durable-v2")
        prior = root / (hashlib.sha256(data).hexdigest() + ".journal-backup")
        if not prior.exists():
            exclusive(prior, data)
        require(private_data(prior) == data)
    require(os.write(fd, raw) == len(raw))
    os.fsync(fd)
    require(private_data(root / "claims.jsonl") == data + raw)


def change(root, store, mode, generation, revision):
    with locked(root, store) as (journal, active, _):
        require(mode in MODES and generation > active["generation"] and revision)
        require(mode == "locked" or active["mode"] == "locked")
        append(root, journal, {"kind": "authority", "mode": mode, "generation": generation, "revision": revision})


def copy_state(source, dest, store, expected=None):
    # Quiesce the consumer first. Never replace a working or partial store.
    with locked(source, store) as (_, active, _):
        require(active["mode"] == "locked")
        require(source not in dest.parents)
        files = {}
        for path in source.iterdir():
            require(path.is_file() and not path.is_symlink())
            files[path.name] = hashlib.sha256(private_data(path)).hexdigest()
        digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        require(expected is None or digest == expected)
        create(dest)
        for name, checksum in files.items():
            exclusive(dest / name, private_data(source / name))
            require(hashlib.sha256(private_data(dest / name)).hexdigest() == checksum)
        with locked(dest, store) as (_, restored, _):
            require(active == restored)
        return digest


def main(args, env):
    root, store = Path(env["RADAR_CLAIM_DIR"]), env["RADAR_CLAIM_STORE"]
    if args == ["init"]:
        initialize(root, store)
    elif args == ["check"]:
        with locked(root, store) as (_, active, claims):
            print(active["mode"], active["generation"], len(claims))
            return
    elif args == ["backup"]:
        print(copy_state(root, Path(env["RADAR_STORE_BACKUP"]), store))
        return
    elif args == ["restore"]:
        print(copy_state(Path(env["RADAR_STORE_BACKUP"]), root, store, env["RADAR_STORE_BACKUP_SHA256"]))
        return
    elif len(args) == 1 and args[0] in MODES:
        change(root, store, args[0], int(env["RADAR_GENERATION"]), env["RADAR_REVISION"])
    else:
        raise ValueError("unknown command")
    print("ok")


if __name__ == "__main__":
    try:
        main(sys.argv[1:], os.environ)
    except Exception:  # noqa: BLE001 - keep the private store and paths out of logs
        sys.exit("hold")
