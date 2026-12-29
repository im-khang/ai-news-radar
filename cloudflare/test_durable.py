"""In-process Orca detail, actual JS sender and SQLite, isolated archive transport."""

import base64
import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import claim_store
import durable_reader
import registry
import verify_hit as gate

ROOT = Path(__file__).resolve().parent


def sample(exclude):
    script = 'import {example} from "./attempt-fixture.mjs"; process.stdout.write(JSON.stringify(await example(process.argv[1])))'
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, exclude], cwd=ROOT, check=True, capture_output=True, timeout=15
    )
    return json.loads(result.stdout)


class Archive:
    """Minimal local Contents transport with immutable revisions and conditional writes."""

    def __init__(self, path):
        self.path = path
        self.text = "earlier history\n"
        self.commit = "a" * 40
        self.blob = "c" * 40
        self.writes = 0
        self.author = 9

    def get(self, path):
        base = "repos/im-khang/example"
        if path == "user":
            return {"id": self.author}
        if path == base:
            return {
                "private": True,
                "id": 7,
                "full_name": "im-khang/example",
                "default_branch": "main",
                "permissions": {"push": True},
            }
        if path == base + "/commits/main":
            return {"sha": self.commit}
        if path == base + "/commits/" + self.commit:
            return {
                "sha": self.commit,
                "author": {"id": self.author},
                "files": [{"filename": self.path, "status": "modified"}],
            }
        if path == base + "/compare/" + self.commit + "..." + self.commit:
            return {"status": "identical", "merge_base_commit": {"sha": self.commit}}
        if path.startswith(base + "/commits?sha=main&per_page=1&path="):
            return [{"sha": self.commit}]
        if path == base + "/contents/" + self.path.rsplit("/", 1)[0] + "?ref=" + self.commit:
            return [{"name": self.path.split("/")[-1], "type": "file", "sha": self.blob}]
        if path == base + "/contents/" + self.path + "?ref=" + self.commit:
            return {
                "type": "file",
                "path": self.path,
                "sha": self.blob,
                "encoding": "base64",
                "content": base64.b64encode(self.text.encode()).decode(),
            }
        raise AssertionError("unapproved endpoint")

    def put(self, path, update):
        if (
            path != "repos/im-khang/example/contents/" + self.path
            or update["sha"] != self.blob
            or update["branch"] != "main"
            or self.writes
        ):
            raise AssertionError("unexpected update")
        self.writes += 1
        self.text = base64.b64decode(update["content"]).decode()
        self.commit = "b" * 40
        self.blob = "e" * 40


class DurableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.example = sample("")
        cls.excluded = sample("duplicate")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / ".wrangler")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "store"
        self.policy = {
            "RADAR_CLAIM_STORE": "test-only",
            "RADAR_CLAIM_DIR": str(self.root),
            "RADAR_GENERATION": "3",
            "RADAR_VAULT_REPOSITORY": "im-khang/example",
            "RADAR_VAULT_ID": "7",
            "RADAR_SYNC_AUTHOR_ID": "9",
            "RADAR_LOCAL_SYNC": "approved",
            "RADAR_REVISION": "approved",
            "RADAR_HANDOFF_SHA": "d" * 40,
            "RADAR_CALL_ID": "call_123",
            "RADAR_PROOF_MODE": "durable-v2",
            "RADAR_FROM_UTC": "2026-12-29T11:00:00Z",
            "RADAR_UNTIL_UTC": "2026-12-29T12:00:00Z",
        }
        self.now = gate.utc("2026-12-29T11:02:08Z")
        self.ms = int(self.now.timestamp() * 1000) - 1000
        self.policy["RADAR_RECEIVED_MS"] = str(self.ms)
        self.wire = deepcopy(self.example["sent"])
        self.record = deepcopy(self.example["record"])
        self.state = self.example["status"]
        self.archive = Archive(self.wire["hit"]["radar_file"])
        self.store = self.policy["RADAR_CLAIM_STORE"]
        claim_store.initialize(self.root, self.store)
        claim_store.change(self.root, self.store, "durable-v2", 3, "approved")

    def read(self, policy, attempt):
        if attempt != self.record["envelope"]["delivery_id"]:
            raise ValueError("wrong attempt")
        return self.record, self.state

    def execute(self, action="verify", put=None):
        inner = {"receivedAt": self.ms, "body": {"kind": "json", "value": self.wire}}
        outer = {"result": {"callId": "call_123", "text": "<<<\n" + json.dumps(inner) + "\n>>>"}}
        return gate.process(
            json.dumps(outer).encode(),
            self.policy,
            action,
            self.archive.get,
            self.now,
            self.read,
            put or self.archive.put,
        )

    def test_sender_to_independent_read_then_archive_then_one_claim(self):
        self.assertEqual(self.execute(), "verified-only")
        with self.assertRaises(ValueError):
            self.execute("claim")
        self.assertEqual(self.archive.writes, 0)
        self.assertEqual(self.execute("sync"), "synced")
        self.assertEqual(self.execute("sync"), "synced")
        self.assertEqual(self.archive.writes, 1)
        self.assertEqual(self.archive.text, "earlier history\n" + self.wire["hit"]["lines"][0] + "\n")
        self.assertEqual(self.execute("claim"), "claimed")
        with self.assertRaises(FileExistsError):
            self.execute("claim")
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.root.iterdir()))

    def test_drain_requires_same_attempt_local_sync_and_claim(self):
        self.execute("sync")
        self.execute("claim")
        event = deepcopy(self.example["event"])
        obj = {("cursor:" if k in gate.RELEASES else "feed:") + k: {"baseline": 1} for k in gate.SOURCES}
        obj.update(
            {
                "authority": {"mode": "shadow", "revision": "paused"},
                "controller": {"revision": "paused", "last": self.ms},
                "evidence-table": "radar_attempt_v2",
                "event:" + event["event_id"]: event,
                "attempt:" + event["delivery_id"]: {"record": self.record, "status": "accepted"},
            }
        )
        baseline = {
            "sources": {k: {"seen": {"base": "earlier"}} for k in gate.SOURCES},
            "daily_counts": {},
            "sent_stories": {},
        }
        row = {
            "source": event["source"],
            "source_id": event["item"]["id"],
            "origin": "cloud",
            "event_id": event["event_id"],
            "delivery_id": event["delivery_id"],
            "title": event["item"]["title"],
            "url": event["item"]["url"],
            "stored": True,
            "review": "reviewed",
            "at": "2026-12-29T11:02:10Z",
            "received_at": "2026-12-29T11:02:07.000Z",
            "call_id": "call_123",
            "sync_commit": self.archive.commit,
            "sync_blob": self.archive.blob,
        }

        def audit():
            data = gate.compact(list(obj.items()))
            backup = {"bookmark": "sealed", "data": data, "hash": gate.sha256(data)}
            packet = {
                "from": self.policy["RADAR_FROM_UTC"],
                "until": self.policy["RADAR_UNTIL_UTC"],
                "base": baseline,
                "main": baseline,
                "backup": backup,
                "drained": True,
                "evidence": [row],
            }
            return registry.rehearse(packet, backup["hash"], self.policy)

        self.assertIsNone(audit()[1])
        claim_store.change(self.root, self.store, "locked", 4, "paused")
        self.assertTrue(audit()[0]["ready"])
        for update in (
            {"call_id": "other"},
            {"sync_commit": "a" * 40},
            {"delivery_id": "wrong"},
            {"received_at": "2026-12-29T11:02:06.000Z"},
            {"review": "excluded"},
        ):
            with patch.dict(row, update):
                self.assertIn("unproven-durable-attempt", audit()[0]["issues"])
        with patch.dict(self.record, published="2026-12-29T11:01:01Z"):
            self.assertIsNone(audit()[1])
        del obj["attempt:" + event["delivery_id"]]
        self.assertIsNone(audit()[1])

    def test_complete_line_truncation_is_not_a_new_claim(self):
        self.execute("sync")
        journal = self.root / "claims.jsonl"
        before = journal.read_bytes()
        self.execute("claim")
        self.assertEqual((self.root / "claims.backup").read_bytes(), journal.read_bytes())
        journal.write_bytes(before)
        with self.assertRaises(ValueError):
            self.execute("claim")
        with self.assertRaises(ValueError):
            claim_store.change(self.root, self.store, "locked", 4, "paused")

    def test_missing_backup_blocks_rollback_to_legacy(self):
        claim_store.change(self.root, self.store, "locked", 4, "paused")
        (self.root / "claims.backup").unlink()
        with self.assertRaises(FileNotFoundError):
            claim_store.change(self.root, self.store, "legacy", 5, "main")

    def test_identity_freshness_and_local_write_permission_are_required(self):
        for update in ({"RADAR_SYNC_AUTHOR_ID": "10"}, {"RADAR_VAULT_ID": "8"}, {"RADAR_LOCAL_SYNC": ""}):
            with patch.dict(self.policy, update), self.assertRaises(ValueError):
                self.execute("sync")
        for update in (
            {"sent_at": "2026-12-29T11:02:08Z"},
            {"persisted_at": "2026-12-29T11:02:05Z"},
            {"source_id": "other"},
            {"generation": True},
        ):
            with patch.dict(self.record, update), self.assertRaises(ValueError):
                self.execute("sync")
        self.assertEqual(self.archive.writes, 0)
        self.execute("sync")
        self.archive.author = 10
        with self.assertRaises(ValueError):
            self.execute("claim")

    def test_wrong_content_sender_or_policy_never_falls_back(self):
        for change in (
            {"delivery_id": "wrong"},
            {"kind": "radar_cloud_hit_v1"},
            {"hit": {**self.wire["hit"], "generation": 5}},
            {"hit": {**self.wire["hit"], "lines": ["modified"]}},
        ):
            with self.subTest(change=list(change)):
                self.wire = {**self.example["sent"], **change}
                with self.assertRaises(ValueError):
                    self.execute("sync")
        self.wire = self.example["sent"]
        for name, value in [
            ("RADAR_REVISION", "retired"),
            ("RADAR_HANDOFF_SHA", "a" * 40),
            ("RADAR_PROOF_MODE", "github-v1"),
            ("RADAR_PROOF_MODE", ""),
            ("RADAR_CALL_ID", "another"),
            ("RADAR_RECEIVED_MS", "0"),
            ("RADAR_FROM_UTC", "2026-12-29T11:02:05Z"),
        ]:
            with patch.dict(self.policy, {name: value}), self.assertRaises(ValueError):
                self.execute("sync")
        for status in ("retry", "error", "absent", "unknown", "archive-only"):
            self.state = status
            with self.assertRaises(ValueError):
                self.execute("sync")
        self.assertEqual(self.archive.writes, 0)

    def test_unavailable_management_reader_or_ambiguous_rows_hold(self):
        with patch.object(self, "read", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.execute("sync")
        with (
            patch.object(durable_reader, "session", return_value=("b" * 32, {})),
            patch.dict(self.policy, RADAR_CF_ACCOUNT_ID="c" * 32),
            self.assertRaises(ValueError),
        ):
            durable_reader.read_attempt(self.policy, self.wire["delivery_id"])
        with (
            patch.object(durable_reader, "session", return_value=("b" * 32, {})),
            patch.object(durable_reader, "target", return_value=("b" * 32, {}, "a" * 32)),
            patch.dict(self.policy, RADAR_CF_ACCOUNT_ID="b" * 32, RADAR_CF_NAMESPACE_ID="a" * 32),
        ):

            def result(rows):
                return {"results": [{"columns": ["record", "status"], "meta": {"rows_written": 0}, "rows": rows}]}

            row = [json.dumps(self.record), self.state]
            for rows in ([], [row, row]):
                with (
                    patch.object(durable_reader, "request", return_value=result(rows)),
                    self.assertRaises(ValueError),
                ):
                    durable_reader.read_attempt(self.policy, self.wire["delivery_id"])
            with patch.object(durable_reader, "request", return_value=result([row])) as query:
                self.assertEqual(
                    durable_reader.read_attempt(self.policy, self.wire["delivery_id"]), (self.record, "accepted")
                )
                payload = query.call_args.args[3]
                self.assertEqual(payload["durable_object_name"], "registry-75")
                self.assertEqual(
                    payload["queries"], [{"sql": durable_reader.SELECT, "params": [self.wire["delivery_id"]]}]
                )

    def test_lost_archive_response_rechecks_without_second_write(self):
        def lost(*args):
            self.archive.put(*args)
            raise TimeoutError()

        with self.assertRaises(TimeoutError):
            self.execute("sync", lost)
        with self.assertRaisesRegex(ValueError, "archive held"):
            self.execute("claim")
        self.assertEqual(self.execute("sync"), "synced")
        self.assertEqual(self.archive.writes, 1)
        self.archive.text += "unexpected\n"
        with self.assertRaises(ValueError):
            self.execute("claim")

    def test_failed_archive_write_cannot_claim_or_blindly_retry(self):
        def fail(*args):
            raise PermissionError()

        with self.assertRaises(PermissionError):
            self.execute("sync", fail)
        with self.assertRaises(ValueError):
            self.execute("sync")
        with self.assertRaisesRegex(ValueError, "archive held"):
            self.execute("claim")
        self.assertEqual(self.archive.writes, 0)

    def test_excluded_event_can_archive_without_a_review_claim(self):
        self.assertIsNone(self.excluded.get("sent"))
        self.record = self.excluded["record"]
        self.wire = self.record["envelope"]
        self.state = self.excluded["status"]
        self.assertEqual(
            gate.process(
                self.wire["delivery_id"].encode(),
                self.policy,
                "archive-only",
                self.archive.get,
                self.now,
                self.read,
                self.archive.put,
            ),
            "synced",
        )
        with self.assertRaises(ValueError):
            self.execute("claim")

    def test_shadow_never_supplies_production_or_archive_authority(self):
        shadow = sample("shadow")
        self.assertIsNone(shadow.get("sent"))
        self.record = shadow["record"]
        self.wire = self.record["envelope"]
        self.state = shadow["status"]
        self.policy.update(RADAR_GENERATION="4", RADAR_REVISION="inspect")
        with self.assertRaises(ValueError):
            self.execute("sync")
        data = self.wire["delivery_id"].encode()
        self.assertEqual(
            gate.process(data, self.policy, "inspect-shadow", self.archive.get, self.now, self.read), "shadow-only"
        )
        with self.assertRaises(ValueError):
            gate.process(data, self.policy, "archive-only", self.archive.get, self.now, self.read)
        self.assertEqual(self.archive.writes, 0)

    def test_management_response_cannot_hide_errors_or_writes(self):
        item = {
            "columns": ["record", "status"],
            "rows": [[json.dumps(self.record), self.state]],
            "meta": {"rows_written": 0},
        }
        with patch.object(durable_reader, "target", return_value=("b" * 32, {}, "a" * 32)):
            for change in (
                {"error": "failed"},
                {"success": False},
                {"meta": {"rows_written": 1}},
                {"meta": {"rows_written": False}},
                {"columns": ["status", "record"]},
            ):
                with (
                    patch.object(durable_reader, "request", return_value={"results": [{**item, **change}]}),
                    self.assertRaises(ValueError),
                ):
                    durable_reader.read_attempt(self.policy, self.wire["delivery_id"])

    def test_inventory_is_private_and_wrong_deployment_blocks_access(self):
        dest = self.root / "batch"
        policy = dict(
            self.policy, RADAR_CF_ACCOUNT_ID="b" * 32, RADAR_CF_NAMESPACE_ID="a" * 32, RADAR_INVENTORY=str(dest)
        )
        response = {"deployments": [{"versions": [{"version_id": "wrong", "percentage": 100}]}]}
        with (
            patch.object(durable_reader, "session", return_value=("b" * 32, {})),
            patch.object(durable_reader, "namespace_for", return_value="a" * 32),
            patch.object(durable_reader, "request", return_value=response),
            patch.object(durable_reader, "query") as query,
        ):
            with self.assertRaises(ValueError):
                durable_reader.inventory(policy)
            query.assert_not_called()
            response["deployments"][0]["versions"][0]["version_id"] = "approved"
            query.return_value = [[2, self.wire["delivery_id"], "accepted", json.dumps(self.record)]]
            self.assertEqual(durable_reader.inventory(policy), 1)
            data = json.loads(dest.read_bytes())
            self.assertEqual(data["after"], 2)
            self.assertNotIn("lines", dest.read_text())
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                durable_reader.inventory(policy)

    def test_backup_restore_locked_legacy_replay(self):
        self.execute("sync")
        self.execute("claim")
        with self.assertRaises(ValueError):
            claim_store.change(self.root, self.store, "legacy", 4, "main")
        claim_store.change(self.root, self.store, "locked", 4, "stop")
        dest = self.root.parent / "backup"
        digest = claim_store.copy_state(self.root, dest, self.store)
        restored = self.root.parent / "restored"
        with self.assertRaises(ValueError):
            claim_store.copy_state(dest, restored, self.store, "0" * 64)
        self.assertEqual(claim_store.copy_state(dest, restored, self.store, digest), digest)
        claim_store.change(restored, self.store, "legacy", 5, "main")
        policy = dict(self.policy, RADAR_GENERATION="5", RADAR_REVISION="main")
        event = {
            "source": "hn",
            "source_id": "secondary",
            "title": "Other",
            "url": "https://example.invalid/isolated-1?utm_source=repeat",
        }
        with self.assertRaises(FileExistsError):
            gate.claim(restored, event, policy, "legacy", now=self.now)
        with self.assertRaises(FileExistsError):
            claim_store.initialize(restored, self.store)


if __name__ == "__main__":
    unittest.main()
