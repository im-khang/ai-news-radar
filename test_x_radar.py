"""Isolated precheck tests. Never dispatch or call the provider."""

import json
import subprocess
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import x_journal as journal
import x_radar as radar
import x_sources as source

NAME = "OpenAIDevs"
OTHER = "poteto"
NOW = 1798514250
ID = "2137749795133354178"
ORIGINAL = "2137630422595231887"
ITEM = {"id": ID, "author": OTHER, "created": 1798514243.287, "quote": True}
DEADLINE = time.monotonic() + 3600
REAL_PRICE = source.price
REAL_SUBMIT = source.submit


def status(name=OTHER, ident=ID):
    stamp = ((int(ident) >> 22) + 1288834974657) // 1000
    item = {"id": ident, "url": f"https://x.com/{name}/status/{ident}", "type": "status",
            "author": {"screen_name": name, "id": source.IDENTITIES[name], "protected": False},
            "created_timestamp": stamp, "created_at": time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(stamp)),
            "text": "local fixture", "replying_to": None, "reposted_by": None}
    if ident == ID:
        item["quote"] = status(OTHER, ORIGINAL)
    return item


def paid():
    return {"author": OTHER, "id": ID, "url": f"https://x.com/{OTHER}/status/{ID}",
            "created": "2026-12-29T03:17:23Z", "is_reply": False, "is_retweet": False, "is_quote": True}


class PrecheckTests(unittest.TestCase):
    def test_submit_has_room_for_late_id_but_respects_remaining_deadline(self):
        def delayed(args, **kwargs):
            if kwargs["timeout"] < 8.2:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return subprocess.CompletedProcess(args, 0, stdout=b'{"runId":"late-run-123"}')

        with patch("subprocess.run", side_effect=delayed) as proc:
            self.assertEqual(REAL_SUBMIT(NAME, time.monotonic() + 18)["runId"], "late-run-123")
            with self.assertRaises(subprocess.TimeoutExpired):
                REAL_SUBMIT(NAME, time.monotonic() + 3)
            self.assertLessEqual(proc.call_args.kwargs["timeout"], 3)
            self.assertEqual(proc.call_count, 2)

    def test_primary_runs_independently_and_only_a_valid_marker_wakes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            marker = radar.PREFIX + "a"*32
            for shell in ("/bin/sh", "/bin/zsh"):
                if not Path(shell).exists():
                    continue
                for stdout, code, expected in [("", 1, 2), ("invalid", 0, 2), (marker, 1, 2), (marker, 0, 0)]:
                    program = root / "x_radar.py"
                    program.write_text(f"print({stdout!r})\nraise SystemExit({code})\n")
                    cmd = radar.precheck_command("printf . >> primary; exit 2", root)
                    result = subprocess.run([shell, "-c", cmd], cwd=root, capture_output=True, timeout=3, check=False)
                    self.assertEqual(result.returncode, expected)
                    self.assertEqual(result.stdout.strip(), marker.encode() if expected == 0 else b"")
            self.assertEqual(len((root / "primary").read_text()), 8 if Path("/bin/zsh").exists() else 4)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.setup = {"automation": "checked", "command": "local-check",
                      "baseline": {n: {"id": "2137619257206976604", "time": NOW - 500, "cost": 130,
                                       "run": "previous-run" if n == OTHER else "first-run-123"}
                                   for n in source.AUTHORS}}
        journal.create(self.root, self.setup)
        self.now = NOW - 15
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("no network")))
        self.fx = self.enterContext(patch.object(source, "fx", return_value={"status": status()}))
        self.free = self.enterContext(patch.object(source, "timeline", return_value=[]))
        self.main = self.enterContext(patch.object(source, "main_keys", return_value=set()))
        self.price = self.enterContext(patch.object(source, "price", return_value=130))
        self.funds = self.enterContext(patch.object(source, "funds", return_value=10000000))
        self.submit = self.enterContext(patch.object(source, "submit", side_effect=lambda n, _: {"runId": "local-" + n}))
        self.poll = self.enterContext(patch.object(source, "fetch_run", return_value=None))
        with journal.locked(self.root) as state:
            state.append("budget", total=journal.BUDGET)
            state.append("start")
        self.now = NOW

    def scan(self):
        with journal.locked(self.root) as state:
            return radar.tick(state, DEADLINE)

    def candidate(self):
        self.free.side_effect = lambda name, *_: [ITEM] if name == OTHER else [
            {**ITEM, "author": NAME, "id": self.setup["baseline"][NAME]["id"]}]
        return self.scan()

    def history(self, token):
        return [{"trigger": "scheduled", "status": "dispatched", "sessionKind": "chat", "runNumber": 42, "dispatchedAt": NOW*1000, "id": "job", "automationId": "checked",
                 "chatSessionId": "current", "startedAt": (NOW-3)*1000, "scheduledFor": (NOW-35)*1000,
                 "precheckResult": {
                     "command": "local-check", "timedOut": False, "stdoutTruncated": False, "exitCode": 0,
                     "startedAt": (NOW-2)*1000, "completedAt": NOW*1000, "stdout": token + "\n"}}]

    def test_switch_preserves_term_and_spend_and_limits_fallback(self):
        baseline = dict.fromkeys(source.WATCH, ORIGINAL)
        with journal.locked(self.root) as state:
            start = state.started
            with self.assertRaises(ValueError):
                state.append("switch", authors=source.WATCH, baseline={})
            state.append("switch", authors=source.WATCH, baseline=baseline)
            self.assertEqual(len(state.authors), 10)
            for name in state.authors:
                item = source.identity(name, status(name))
                self.assertFalse(state.fresh(item, NOW))
                self.assertTrue(state.fresh({**item, "created": NOW+1}, NOW+1))
                invalid = status(name)
                invalid["author"]["id"] = "1"
                with self.assertRaises(ValueError):
                    source.identity(name, invalid)
        self.assertIsNone(self.scan())
        self.assertEqual({c.args[0] for c in self.free.call_args_list}, set(source.WATCH))
        self.submit.assert_called_once()
        with journal.locked(self.root) as state:
            self.assertEqual((state.started, state.spent, state.reserved), (start, 260, 130))
            self.assertFalse(state.allowed("naval", NOW+99))
            self.assertTrue(state.allowed("naval", NOW+100))
            self.assertFalse(state.allowed(NAME, NOW+100))
            self.assertFalse(state.active(start+journal.TERM))
            with self.assertRaises(ValueError):
                state.append("switch", authors=source.AUTHORS, baseline=dict.fromkeys(source.AUTHORS, ORIGINAL))
            state.append("result", name="sama", run="local-sama", status="COMPLETED", cost=130, items=[])
            state.append("switch", authors=source.AUTHORS, baseline=dict.fromkeys(source.AUTHORS, ORIGINAL))
        with journal.locked(self.root) as state:
            self.assertEqual((state.authors, state.spent, state.started), (source.AUTHORS, 390, start))

    def test_strict_id_url_time_and_author(self):
        self.assertEqual(source.identity(OTHER, status()), ITEM)
        self.assertEqual(source.identity(OTHER, paid(), True), ITEM)
        for change in ({"id": int(ID)}, {"author": NAME}, {"url": f"https://x.com/{NAME}/status/{ID}"},
                       {"url": f"https://x.com/{OTHER}/status/{ID}?other"}, {"is_quote": 1}, {"is_reply": True},
                       {"is_retweet": True}, {"in_reply_to_id": "3"}, {"created": "2026-12-29T04:17:23Z"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                source.identity(OTHER, {**paid(), **change}, True)
        for change in ({"created_timestamp": 0}, {"reposted_by": {}}, {"replying_to": "user"},
                       {"author": {**status()["author"], "id": source.AUTHORS[NAME]}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                source.identity(OTHER, {**status(), **change})
        with self.assertRaises(ValueError):
            source.posts(OTHER, [status()], str(int(ID)+1))

    def test_free_candidate_one_scheduled_consumption(self):
        token = self.candidate()
        self.assertTrue(token.startswith(radar.PREFIX))
        self.assertIsNone(self.scan())
        self.submit.assert_not_called()
        with journal.locked(self.root) as state:
            result = radar.take(state, self.history(token), "current", DEADLINE)
            self.assertEqual(result["items"][0]["origin"], ORIGINAL)
            self.assertEqual(result["items"][0]["publication_to_precheck_ms"], 6713)
            self.assertNotIn("text", result["items"][0])
        with journal.locked(self.root) as state, self.assertRaises(ValueError):
            radar.take(state, self.history(token), "current", DEADLINE)

    def test_untrusted_run_or_duplicate_receipt_never_claims(self):
        token = self.candidate()
        with journal.locked(self.root) as state:
            valid = self.history(token)
            for patch_run in ({"trigger": "manual"}, {"trigger": "event"}, {"automationId": "other"},
                              {"status": "completed"}, {"chatSessionId": "other"}, {"scheduledFor": 0}):
                with self.assertRaises(ValueError):
                    radar.take(state, [{**valid[0], **patch_run}], "current", DEADLINE)
            for patch_check in ({"exitCode": 2}, {"timedOut": True}, {"command": "changed"},
                                {"stdoutTruncated": True}, {"stdout": "other"}, {"completedAt": 0},
                                {"stdout": token + "\n\n"}, {"error": "timeout"}):
                rows = deepcopy(valid)
                rows[0]["precheckResult"].update(patch_check)
                with self.assertRaises(ValueError):
                    radar.take(state, rows, "current", DEADLINE)
            with self.assertRaises(ValueError):
                radar.take(state, valid + valid, "current", DEADLINE)
            self.assertFalse(state.taken)

    def test_changed_readback_and_missing_receipt_hold(self):
        token = self.candidate()
        self.fx.return_value["status"]["text"] = "changed"
        with journal.locked(self.root) as state:
            with self.assertRaises(ValueError):
                radar.take(state, self.history(token), "current", DEADLINE)
            self.assertIn(token, state.taken)
        self.assertIsNone(self.scan())

    def test_no_backlog_before_activation_and_after_expiration(self):
        with journal.locked(self.root) as state:
            start = state.started
            self.assertFalse(state.fresh({**ITEM, "created": start}, NOW))
            self.assertFalse(state.fresh({**ITEM, "created": NOW+1}, NOW))
            self.assertFalse(state.fresh(ITEM, NOW+301))
            self.assertFalse(state.fresh({**ITEM, "id": self.setup["baseline"][OTHER]["id"]}, NOW))
        self.now = start + journal.TERM
        self.assertIsNone(self.scan())
        self.free.assert_not_called()
        self.submit.assert_not_called()

    def test_origin_and_canonical_link_match_main(self):
        self.main.return_value = source.url_key("https://twitter.com/poteto/status/" + ORIGINAL)
        self.assertIsNone(self.candidate())
        self.fx.return_value["status"]["raw_text"] = {"facets": [
            {"type": "link", "replacement": "https://www.example.invalid/news/?utm_source=x"}]}
        self.main.return_value = source.url_key("https://example.invalid/news")
        self.assertIsNone(self.scan())
        self.main.side_effect = TimeoutError()
        self.assertIsNone(self.scan())

    def test_same_origin_across_accounts_only_one_wake(self):
        other_id = str(int(ID)+1)
        second = {**ITEM, "author": NAME, "id": other_id}
        self.free.side_effect = lambda name, *_: [ITEM] if name == OTHER else [second]
        self.fx.side_effect = lambda path, _: {"status": status() if path.endswith(ID)
                                              else {**status(NAME, other_id), "quote": status(OTHER, ORIGINAL)}}
        token = self.scan()
        with journal.locked(self.root) as state:
            self.assertEqual(len(state.wakes[token]["batch"]), 1)
        self.assertIsNone(self.scan())

    def test_pending_monid_finishes_next_tick_without_a_second_submit(self):
        self.free.side_effect = lambda name, *_: [] if name == OTHER else [
            {**ITEM, "author": NAME, "id": self.setup["baseline"][NAME]["id"]}]
        self.assertIsNone(self.scan())
        self.now += 60
        self.poll.return_value = {"runId": "local-" + OTHER, "provider": "crawl4ai", "endpoint": source.ENDPOINT,
                                  "input": {"body": {"username": OTHER, "limit": 20, "timeout": 40}},
                                  "createdAt": "2026-12-29T03:17:30Z",
                                  "status": "COMPLETED", "cost": {"currency": "USD", "value": source.Decimal("0.00013")},
                                  "output": {"rows": [paid()]}}
        self.assertTrue(self.scan())
        self.assertEqual(self.submit.call_count, 1)
        with journal.locked(self.root) as state:
            self.assertEqual((state.reserved, state.spent), (0, 390))
            self.assertFalse(state.allowed(OTHER, NOW+179))
            self.assertTrue(state.allowed(OTHER, NOW+180))

    def test_no_automatic_resubmit_after_unknown_and_other_source_still_works(self):
        self.submit.side_effect = TimeoutError()
        self.assertIsNone(self.scan())
        self.now += 190
        self.assertTrue(self.candidate())
        self.assertEqual(self.submit.call_count, 2)
        with journal.locked(self.root) as state:
            self.assertEqual((state.reserved, state.spent), (260, 260))
            self.assertFalse(state.allowed(OTHER, self.now))

    def late_run(self):
        # No provider, real credentials, account identifiers or stored responses.
        row = {"runId": "late-run-123", "provider": "crawl4ai", "endpoint": source.ENDPOINT,
               "tenantId": "tenant", "caller": "caller", "owner": "owner",
               "createdAt": "2026-12-29T03:17:38.172Z", "completedAt": "2026-12-29T03:17:51Z",
               "status": "COMPLETED", "cost": {"value": 0.00013, "currency": "USD"},
               "providerResponse": {"httpStatus": 200}}
        row["price"] = {"type": "PER_CALL", "amount": row["cost"]}
        anchor = {**row, "runId": "previous-run", "createdAt": "2026-12-29T03:09:10Z"}
        detail = {**row, "input": {"body": {"username": OTHER, "limit": 20, "timeout": 40}},
                  "output": {"rows": [paid()]}}
        return [anchor, row], source.decode(json.dumps(detail))

    def test_timeout_with_no_id_recovers_once_from_verified_history(self):
        self.submit.side_effect = subprocess.TimeoutExpired("monid", 16)
        self.free.side_effect = lambda n, *_: [] if n == OTHER else [{**ITEM, "author": NAME, "created": NOW-20}]
        self.assertIsNone(self.scan())
        self.now += 60
        listed, detail = self.late_run()
        self.poll.return_value = detail
        with patch.object(source, "command", return_value=json.dumps({"items": listed}).encode()):
            self.assertTrue(self.scan())
            self.assertIsNone(self.scan())
        with journal.locked(self.root) as state:
            self.assertEqual((state.spent, state.reserved, state.counts[OTHER]), (390, 0, 2))
            self.assertFalse(state.allowed(OTHER, self.now))
        self.submit.assert_called_once()

    def test_unmatched_or_ambiguous_history_never_frees_the_reservation(self):
        self.submit.side_effect = lambda *_: {}
        self.free.side_effect = lambda n, *_: [] if n == OTHER else [{**ITEM, "author": NAME, "created": NOW-20}]
        self.assertIsNone(self.scan())
        self.now += 60
        listed, detail = self.late_run()
        anchor, summary = listed
        wrong_user = {"body": {"username": NAME, "limit": 20, "timeout": 40}}
        failures = [
            ([summary], detail), ([anchor], detail), (listed + [summary], detail),
            (listed + [{**summary, "runId": "same-source-2"}], detail),
            ([{**anchor, "owner": "another"}, summary], detail),
            (listed, {**detail, "tenantId": "another"}), (listed, {**detail, "input": wrong_user}),
            (listed, {**detail, "runId": "another-run"}), (listed, {**detail, "endpoint": "/other"}),
            (listed, {**detail, "output": {"rows": [{**paid(), "author": NAME}]}}),
            (listed, {**detail, "status": "RUNNING"}), (listed, {**detail, "providerResponse": {"httpStatus": 429}}),
            (listed, {**detail, "createdAt": "2026-12-29T03:16:30Z"}),
            (listed, {**detail, "cost": {"currency": "USD", "value": source.Decimal("0.00099")}}),
            (listed, None),
        ]
        for index, (page, response) in enumerate(failures):
            self.poll.return_value = response
            with self.subTest(index=index), patch.object(source, "command", return_value=json.dumps({"items": page}).encode()):
                self.assertIsNone(self.scan())
                with journal.locked(self.root) as state:
                    self.assertEqual((state.spent, state.reserved, state.calls[OTHER]["kind"]), (260, 130, "reserve"))
                    self.assertFalse(state.wakes)
        self.submit.assert_called_once()

    def test_recovery_archive_only_restore_and_replay(self):
        listed, detail = self.late_run()
        self.poll.return_value = detail
        with journal.locked(self.root) as state:
            state.append("reserve", name=OTHER, cost=130)
            request = {OTHER: (self.now, state.previous[OTHER])}
            self.now += 60
            with patch.object(source, "command", return_value=json.dumps({"items": listed}).encode()):
                matches = source.late_runs(request, state.run_ids, DEADLINE)
            with self.assertRaises(ValueError):
                radar.recovery_records(state, request, matches, archive_only=True)
            self.now += 300
            records = radar.recovery_records(state, request, matches, archive_only=True)
            state.append_records(records)
        with journal.locked(self.root) as restored:
            self.assertEqual((restored.spent, restored.reserved, restored.counts[OTHER]), (390, 0, 2))
            self.assertFalse(restored.calls or restored.pending or restored.wakes or restored.keys)
            self.assertEqual(restored.previous[OTHER], detail["runId"])
            self.assertFalse(restored.allowed(OTHER, self.now + 179))
            self.assertTrue(restored.allowed(OTHER, self.now + 180))
            self.now += 180
            restored.append("reserve", name=OTHER, cost=130)
            with self.assertRaises(ValueError):
                radar.recovery_records(restored, request, matches, archive_only=True)
            with self.assertRaises(ValueError):
                restored.append("submitted", name=OTHER, run=detail["runId"])
        with journal.locked(self.root) as state:
            self.assertEqual(state.reserved, 130)
            self.assertFalse(state.wakes)

    def test_missing_id_without_a_match_stays_reserved_after_window(self):
        self.submit.side_effect = lambda *_: {"status": "RUNNING"}
        self.assertIsNone(self.scan())
        self.now += source.WINDOW + 1
        with patch.object(source, "late_runs") as lookup:
            self.assertIsNone(self.scan())
            lookup.assert_not_called()
        self.assertEqual(self.submit.call_count, 2)
        with journal.locked(self.root) as state:
            self.assertEqual((state.spent, state.reserved), (260, 260))
            self.assertTrue(all(not state.allowed(n, self.now) for n in source.AUTHORS))

    def test_price_funds_cap_and_stop(self):
        self.funds.return_value = 129
        self.assertIsNone(self.scan())
        self.funds.return_value = 1750000
        self.price.return_value = 140
        self.assertIsNone(self.scan())
        self.submit.assert_not_called()
        with journal.locked(self.root) as state:
            self.assertTrue(state.paid_hold)
            state.paid_hold = False
            state.counts[OTHER] = 6720
            self.assertFalse(state.allowed(OTHER, NOW))
            state.spent = journal.BUDGET - 129
            self.assertFalse(state.allowed(NAME, NOW))
            state.append("stop")
        self.assertIsNone(self.candidate())

    def test_corrupt_or_busy_journal_never_wakes(self):
        with journal.locked(self.root), self.assertRaises(BlockingIOError):
            self.scan()
        with (self.root / journal.FILES[0]).open("ab") as file:
            file.write(b"partial")
        with self.assertRaises(ValueError):
            self.scan()
        self.free.assert_not_called()

    def test_initial_free_only_then_explicit_capped_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            journal.create(root, self.setup)
            with journal.locked(root) as state:
                self.assertIsNone(radar.tick(state, DEADLINE))
                self.submit.assert_not_called()
                self.assertFalse(state.allowed(OTHER, NOW))
                with self.assertRaises(ValueError):
                    state.append("budget", total=journal.BUDGET + 1)
                state.append("budget", total=390)
                with self.assertRaises(ValueError):
                    state.append("budget", total=journal.BUDGET)
                self.assertIsNone(radar.tick(state, DEADLINE))
                self.assertEqual(state.reserved + state.spent, 390)
                self.assertEqual(self.submit.call_count, 1)

    def test_missing_history_id_expired_and_duplicate_marker(self):
        token = self.candidate()
        seen = self.history(token)
        with journal.locked(self.root) as state:
            for rows in ([], [{**seen[0], "id": ""}], [*seen, {**seen[0], "chatSessionId": "different"}]):
                with self.assertRaises(ValueError):
                    radar.take(state, rows, "current", DEADLINE)
            self.now += 301
            with self.assertRaises(ValueError):
                radar.take(state, seen, "current", DEADLINE)

    def test_failed_main_after_wake_retains_marker_without_output(self):
        token = self.candidate()
        self.main.side_effect = TimeoutError()
        with journal.locked(self.root) as state, self.assertRaises(ValueError):
            radar.take(state, self.history(token), "current", DEADLINE)
        with journal.locked(self.root) as state:
            self.assertNotIn(token, state.taken)
            self.assertIn(ID, state.pending)
            self.main.side_effect = None
            self.assertEqual(radar.take(state, self.history(token), "current", DEADLINE)["items"][0]["id"], ID)

    def test_partial_batch_retries_only_unresolved_in_same_session(self):
        other = {**ITEM, "id": str(int(ID)+1), "quote": False}
        self.free.side_effect = lambda n, *_: [ITEM, other] if n == OTHER else [{**ITEM, "author": NAME}]
        self.fx.side_effect = lambda path, _: {"status": status(OTHER, path.split("/")[1])}
        token = self.scan()
        original = source.readback

        def unavailable(candidate, deadline):
            if candidate == other:
                raise TimeoutError
            return original(candidate, deadline)

        with journal.locked(self.root) as state, patch.object(source, "readback", side_effect=unavailable):
            result = radar.take(state, self.history(token), "current", DEADLINE)
            self.assertEqual([r["id"] for r in result["items"]], [ID])
            self.assertEqual(list(state.pending), [other["id"]])
            self.assertNotIn(token, state.taken)
        self.assertIsNone(self.scan())
        with journal.locked(self.root) as state:
            result = radar.take(state, self.history(token), "current", DEADLINE)
            self.assertEqual([r["id"] for r in result["items"]], [other["id"]])
            self.assertIn(token, state.taken)
            self.assertFalse(state.pending)

    def test_rotates_hard_failures_before_quiet_timelines(self):
        with journal.locked(self.root) as state:
            state.append("switch", authors=source.WATCH, baseline=dict.fromkeys(source.WATCH, ORIGINAL))
            state.append("scan", items=[], health={"sama": "fx", "naval": "fx"})
        self.now += 185
        self.free.side_effect = lambda n, *_: [] if n in ("naval", "karpathy") else [
            {**ITEM, "author": n, "created": NOW-500}]
        self.assertIsNone(self.scan())
        self.assertEqual(self.submit.call_args.args[0], "karpathy")
        with journal.locked(self.root) as state:
            stats = radar.coverage(state, self.now)
            self.assertTrue(stats["naval"]["warning"])
            self.assertEqual(stats["naval"]["ratio"], 0.5)
            self.assertEqual(stats["sama"]["ratio"], 1)

    def test_shared_route_requires_exact_live_hook_for_each_name(self):
        pins = {"RADAR_AUTOMATION_ID": "checked", "RADAR_HOOK_ID": "wh_test",
                "RADAR_CLAIM_STORE": "test-only", "RADAR_CLAIM_DIR": str(self.root),
                "RADAR_FROM_UTC": "2026-12-29T00:00:00Z", "RADAR_UNTIL_UTC": "2026-12-30T00:00:00Z",
                "RADAR_GENERATION": "3", "RADAR_REVISION": "test"}
        for route, name in (("x-only", "radar-cloudflare"), ("combined", "radar-hit")):
            pins["RADAR_AUTOMATION_NAME"] = name
            with journal.locked(self.root) as state:
                radar.repin(state, self.root, route, state.setup["command"], pins.copy())
                command = state.setup["command"]
            token = self.candidate() if route == "x-only" else self.scan()
            rows = self.history(token)
            rows[0]["precheckResult"]["command"] = command
            hook = {"hookId": "wh_test", "automationId": "checked", "automationName": name, "state": "live"}
            with journal.locked(self.root) as state, patch("subprocess.run") as proc:
                for bad in ({"automationName": "wrong"}, {"hookId": "wh_other"}, {"automationId": "other"}):
                    proc.return_value.stdout = json.dumps({"ok": True, "result": {"hooks": [{**hook, **bad}]}}).encode()
                    with self.assertRaises(ValueError):
                        radar.take(state, rows, "current", DEADLINE)
                    self.assertTrue(state.pending)
                proc.return_value.stdout = json.dumps({"ok": True, "result": {"hooks": [hook]}}).encode()
                with patch("verify_hit.claim_x", side_effect=lambda *args, guard: guard()) as claim:
                    with self.assertRaises(ValueError):
                        radar.take(state, rows, "current", DEADLINE, lambda: [{**rows[0], "status":"completed"}])
                    claim.reset_mock()
                    radar.take(state, rows, "current", DEADLINE, lambda: rows)
                    with self.assertRaises(ValueError):
                        radar.take(state, rows, "current", DEADLINE)
                    claim.assert_called_once()
            if route == "x-only":
                # A separate observation after rollback must have a different ID.
                self.fx.return_value["status"] = status(OTHER, str(int(ID)+1))
                self.free.side_effect = lambda n, *_: [source.identity(OTHER, self.fx.return_value["status"])] if n == OTHER else [
                    {**ITEM, "author": NAME, "id": self.setup["baseline"][NAME]["id"]}]

    def test_repin_round_trip(self):
        with journal.locked(self.root) as state:
            radar.repin(state, self.root, "x-only", "local-check")
            command = state.setup["command"]
            self.assertNotIn("local-check", command)
        token = self.candidate()
        rows = self.history(token)
        rows[0]["precheckResult"]["command"] = command
        with journal.locked(self.root) as state:
            radar.take(state, rows, "current", DEADLINE)
            radar.repin(state, self.root, "combined", command)
        with journal.locked(self.root) as state:
            self.assertEqual(state.setup["command"], "local-check")
            self.assertIn(token, state.taken)
            self.assertEqual(state.spent, 260)

    def test_readback_timeout_delays_decision_but_preserves_first_detection(self):
        self.fx.side_effect = TimeoutError()
        self.assertIsNone(self.candidate())
        self.now += 60
        self.fx.side_effect = None
        token = self.scan()
        seen = self.history(token)
        seen[0]["scheduledFor"] += 60000
        seen[0]["startedAt"] += 60000
        seen[0]["dispatchedAt"] += 60000
        seen[0]["precheckResult"]["startedAt"] += 60000
        seen[0]["precheckResult"]["completedAt"] += 60000
        with journal.locked(self.root) as state:
            result = radar.take(state, seen, "current", DEADLINE)
            self.assertEqual(result["wake_at"], self.now)
            self.assertEqual(result["items"][0]["detected_at"], NOW)

    def test_current_primary_match_at_take_holds_even_after_earlier_clean_scan(self):
        token = self.candidate()
        self.main.return_value = source.url_key("https://x.com/i/web/status/" + ORIGINAL)
        with journal.locked(self.root) as state, self.assertRaises(ValueError):
            radar.take(state, self.history(token), "current", DEADLINE)
        self.assertIsNone(self.scan())

    def test_provider_error_cannot_return_an_eligible_candidate(self):
        self.free.side_effect = lambda name, *_: [] if name == OTHER else [
            {**ITEM, "author": NAME, "id": self.setup["baseline"][NAME]["id"]}]
        self.poll.return_value = {"runId": "local-" + OTHER, "input": {"body": {
            "username": OTHER, "limit": 20, "timeout": 40}}, "provider": "crawl4ai", "endpoint": source.ENDPOINT,
            "createdAt": "2026-12-29T03:17:30Z", "providerResponse": {"httpStatus": 429},
            "status": "COMPLETED", "cost": {"value": source.Decimal("0.00013"), "currency": "USD"},
            "output": {"rows": [paid()]}}
        self.assertIsNone(self.scan())
        with journal.locked(self.root) as state:
            self.assertEqual(state.spent, 390)
            self.assertFalse(state.pending)
            self.assertEqual(state.latest[OTHER], "failed")

    def test_submission_spacing_counts_from_provider_return(self):
        with journal.locked(self.root) as state:
            state.append("reserve", name=OTHER, cost=130)
            self.now += 6
            state.append("submitted", name=OTHER, run="local-123456")
            state.append("result", name=OTHER, run="local-123456", cost=0, status="TIMED_OUT", items=[])
            self.assertFalse(state.allowed(OTHER, NOW + 185))
            self.assertTrue(state.allowed(OTHER, NOW + 186))

    def test_invalid_cost_stops_further_charges(self):
        self.poll.return_value = {"runId": "local-" + NAME, "input": {"body": {
            "username": NAME, "limit": 20, "timeout": 40}}, "provider": "crawl4ai", "endpoint": source.ENDPOINT,
            "createdAt": "2026-12-29T03:17:30Z",
            "status": "COMPLETED", "cost": {"value": "0.00013", "currency": "USD"}}
        self.assertIsNone(self.scan())
        with journal.locked(self.root) as state:
            self.assertTrue(state.paid_hold)
            self.assertEqual(state.reserved, 260)

    def test_journal_failure_after_accepted_run_aborts(self):
        self.poll.return_value = {"runId": "local-" + NAME, "input": {"body": {
            "username": NAME, "limit": 20, "timeout": 40}}, "provider": "crawl4ai", "endpoint": source.ENDPOINT,
            "createdAt": "2026-12-29T03:17:30Z",
            "status": "COMPLETED", "cost": {"value": source.Decimal("0.00013"), "currency": "USD"}}
        with journal.locked(self.root) as state:
            append = state.append

            def broken(kind, **values):
                if kind == "result":
                    raise OSError
                append(kind, **values)

            with patch.object(state, "append", side_effect=broken), self.assertRaises(OSError):
                radar.tick(state, DEADLINE)
        with journal.locked(self.root) as state:
            self.assertEqual(state.reserved, 260)
            self.assertFalse(state.wakes)

    def test_aliases_for_atom_releases_and_embedded_status(self):
        atom = "tag:github.com,2008:Repository/975734319/Test"
        feed = {"url": "https://github.com/sst/opencode/releases.atom"}
        keys = source.seen_keys(feed, atom)
        self.assertTrue(keys & source.url_key("https://github.com/anomalyco/opencode/releases/tag/Test"))
        self.assertFalse(keys & source.url_key("https://github.com/anomalyco/opencode/releases/tag/test"))
        self.assertTrue(source.url_key("https://x.com/i/web/status/" + ID)
                        & source.url_key("https://twitter.com/poteto/status/" + ID + "/photo/1"))

    def test_stale_free_feed_tries_paid_without_waking(self):
        self.now += journal.INTERVAL
        self.free.side_effect = lambda name, *_: [{**ITEM, "author": name, "created": NOW - 200}]
        self.assertIsNone(self.scan())
        self.assertEqual(self.submit.call_count, 2)

    def test_hold_on_malformed_quote(self):
        with patch.object(source, "command", return_value=b'{"provider": "crawl4ai"}'):
            self.price.return_value = radar.safely(REAL_PRICE, DEADLINE)
            self.assertIsNone(self.scan())
        self.submit.assert_not_called()
        with journal.locked(self.root) as state:
            self.assertTrue(state.paid_hold)


if __name__ == "__main__":
    unittest.main()
