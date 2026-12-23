#!/usr/bin/env python3
"""Unit checks for merging radar state (no network)."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge_state  # noqa: E402


def canonical(state):
    return json.dumps(state, indent=2, sort_keys=True) + "\n"


class MergeStateTest(unittest.TestCase):
    def setUp(self):
        self.remote = {
            "version": 1,
            "last_webhook_at": "2026-12-21T00:39:30Z",
            "sources": {
                "hn": {
                    "seen": {
                        "https://news.ycombinator.com/item?id=1": "2026-12-20T01:00:00Z",
                        "https://news.ycombinator.com/item?id=2": "2026-12-20T02:00:00Z",
                    }
                },
                "simon": {
                    "seen": {
                        "https://simonwillison.net/2026/Dec/20/a/": "2026-12-20T03:00:00Z",
                    }
                },
            },
            "daily_counts": {
                "github-trending": {"date": "2026-12-20", "count": 5},
            },
        }

    def test_disjoint_seen_ids_and_sources_are_unioned(self):
        local = {
            "version": 1,
            "last_webhook_at": "2026-12-20T23:00:00Z",
            "sources": {
                "hn": {"seen": {"https://news.ycombinator.com/item?id=3": "2026-12-20T04:00:00Z"}},
                "openai": {"seen": {"https://openai.com/news/x": "2026-12-20T05:00:00Z"}},
            },
            "daily_counts": {"simon": {"date": "2026-12-20", "count": 2}},
        }
        merged = merge_state.merge_states(local, self.remote)
        self.assertEqual(
            merged["sources"],
            {
                "hn": {"seen": {
                    "https://news.ycombinator.com/item?id=1": "2026-12-20T01:00:00Z",
                    "https://news.ycombinator.com/item?id=2": "2026-12-20T02:00:00Z",
                    "https://news.ycombinator.com/item?id=3": "2026-12-20T04:00:00Z",
                }},
                "simon": {"seen": {"https://simonwillison.net/2026/Dec/20/a/": "2026-12-20T03:00:00Z"}},
                "openai": {"seen": {"https://openai.com/news/x": "2026-12-20T05:00:00Z"}},
            },
        )
        self.assertEqual(
            merged["daily_counts"],
            {
                "github-trending": {"date": "2026-12-20", "count": 5},
                "simon": {"date": "2026-12-20", "count": 2},
            },
        )

    def test_overlapping_seen_ids_keep_remote_entry_and_never_drop_ids(self):
        local = copy.deepcopy(self.remote)
        local["sources"]["hn"]["seen"]["https://news.ycombinator.com/item?id=1"] = "2020-01-01T00:00:00Z"
        local["sources"]["hn"]["seen"]["https://news.ycombinator.com/item?id=9"] = "2026-12-20T09:00:00Z"
        merged = merge_state.merge_states(local, self.remote)
        self.assertEqual(
            merged["sources"]["hn"]["seen"],
            {
                "https://news.ycombinator.com/item?id=1": "2026-12-20T01:00:00Z",
                "https://news.ycombinator.com/item?id=2": "2026-12-20T02:00:00Z",
                "https://news.ycombinator.com/item?id=9": "2026-12-20T09:00:00Z",
            },
        )

    def test_source_non_seen_fields_are_preserved(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["sources"]["simon"]["cursor"] = "local-cursor"
        local["sources"]["simon"]["meta"] = {"local_flag": True, "shared": "local"}
        local["sources"]["hn"]["local_extra"] = "keep-me"
        remote["sources"]["simon"]["cursor"] = "remote-cursor"
        remote["sources"]["simon"]["meta"] = {"remote_flag": 1, "shared": "remote"}
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(
            merged["sources"]["simon"],
            {
                "seen": {"https://simonwillison.net/2026/Dec/20/a/": "2026-12-20T03:00:00Z"},
                "cursor": "remote-cursor",
                "meta": {"local_flag": True, "remote_flag": 1, "shared": "remote"},
            },
        )
        self.assertEqual(merged["sources"]["hn"]["local_extra"], "keep-me")

    def test_daily_counts_keep_larger_count_for_same_date(self):
        local = {
            "version": 1,
            "sources": {},
            "daily_counts": {
                "github-trending": {"date": "2026-12-20", "count": 7},
                "producthunt": {"date": "2026-12-20", "count": 2},
            },
        }
        remote = {
            "version": 1,
            "sources": {},
            "daily_counts": {
                "github-trending": {"date": "2026-12-20", "count": 5},
                "github-trending-new": {"date": "2026-12-20", "count": 3},
                "producthunt": {"date": "2026-12-20", "count": 4},
            },
        }
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(
            merged["daily_counts"],
            {
                "github-trending": {"date": "2026-12-20", "count": 7},
                "github-trending-new": {"date": "2026-12-20", "count": 3},
                "producthunt": {"date": "2026-12-20", "count": 4},
            },
        )

    def test_daily_counts_newer_date_wins_so_stale_day_cannot_roll_back(self):
        local = {
            "version": 1,
            "sources": {},
            "daily_counts": {
                "github-trending": {"date": "2026-12-19", "count": 9},
                "simon": {"date": "2026-12-21", "count": 2},
            },
        }
        remote = {
            "version": 1,
            "sources": {},
            "daily_counts": {
                "github-trending": {"date": "2026-12-20", "count": 3},
                "simon": {"date": "2026-12-20", "count": 8},
            },
        }
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(
            merged["daily_counts"],
            {
                "github-trending": {"date": "2026-12-20", "count": 3},
                "simon": {"date": "2026-12-21", "count": 2},
            },
        )

    def test_last_webhook_at_keeps_latest_valid_timestamp(self):
        older = "2026-12-21T00:12:00Z"
        newer = "2026-12-21T00:39:30Z"

        local = copy.deepcopy(self.remote)
        local["last_webhook_at"] = older
        self.assertEqual(merge_state.merge_states(local, self.remote)["last_webhook_at"], newer)

        local["last_webhook_at"] = "2026-12-21T01:05:00Z"
        self.assertEqual(merge_state.merge_states(local, self.remote)["last_webhook_at"], "2026-12-21T01:05:00Z")

        local.pop("last_webhook_at")
        self.assertEqual(merge_state.merge_states(local, self.remote)["last_webhook_at"], newer)

        remote_without_stamp = copy.deepcopy(self.remote)
        remote_without_stamp.pop("last_webhook_at")
        local["last_webhook_at"] = older
        self.assertEqual(merge_state.merge_states(local, remote_without_stamp)["last_webhook_at"], older)

        remote_bad = copy.deepcopy(self.remote)
        remote_bad["last_webhook_at"] = "not-a-timestamp"
        self.assertEqual(merge_state.merge_states(local, remote_bad)["last_webhook_at"], older)

        remote_bad["last_webhook_at"] = "2026-13-40T99:99:99Z"
        self.assertEqual(merge_state.merge_states(local, remote_bad)["last_webhook_at"], older)

        local_bad = copy.deepcopy(self.remote)
        local_bad["last_webhook_at"] = "2026-12-21 00:00:00"
        self.assertEqual(merge_state.merge_states(local_bad, self.remote)["last_webhook_at"], newer)

    def test_last_webhook_at_invalid_or_missing_on_both_sides(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["last_webhook_at"] = "bad-local"
        remote["last_webhook_at"] = "bad-remote"
        self.assertEqual(merge_state.merge_states(local, remote)["last_webhook_at"], "bad-remote")

        remote.pop("last_webhook_at")
        self.assertNotIn("last_webhook_at", merge_state.merge_states(local, remote))

        local.pop("last_webhook_at")
        self.assertNotIn("last_webhook_at", merge_state.merge_states(local, remote))

    def test_version_and_unknown_top_level_fields_are_preserved(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["version"] = 3
        remote["version"] = 2
        self.assertEqual(merge_state.merge_states(local, remote)["version"], 3)
        local["version"] = 1
        self.assertEqual(merge_state.merge_states(local, remote)["version"], 2)

        local["feature_flags"] = {"beta": True, "shared": "local"}
        local["local_only"] = ["a"]
        remote["feature_flags"] = {"shared": "remote", "other": 1}
        remote["remote_only"] = {"x": 1}
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(merged["feature_flags"], {"beta": True, "other": 1, "shared": "remote"})
        self.assertEqual(merged["local_only"], ["a"])
        self.assertEqual(merged["remote_only"], {"x": 1})

    def test_sent_stories_unknown_state_key_is_unioned_with_remote_winning_conflicts(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["sent_stories"] = {
            "u:https://local.example/a": "2026-12-20T01:00:00Z",
            "t:shared headline": "2026-12-20T00:00:00Z",
        }
        remote["sent_stories"] = {
            "u:https://remote.example/b": "2026-12-20T02:00:00Z",
            "t:shared headline": "2026-12-20T03:00:00Z",
        }
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(
            merged["sent_stories"],
            {
                "u:https://local.example/a": "2026-12-20T01:00:00Z",
                "u:https://remote.example/b": "2026-12-20T02:00:00Z",
                "t:shared headline": "2026-12-20T03:00:00Z",
            },
        )

    def test_baseline_seen_and_item_count_source_fields_survive_merge(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["sources"]["anthropic-research"] = {
            "seen": {"https://www.anthropic.com/research/a": "2026-12-22T00:00:00Z"},
            "baseline_seen": {"https://www.anthropic.com/research/a": "2026-12-22T00:00:00Z"},
            "item_count": 100,
        }
        remote["sources"]["anthropic-research"] = {
            "seen": {
                "https://www.anthropic.com/research/a": "2026-12-22T00:00:00Z",
                "https://www.anthropic.com/research/b": "2026-12-23T00:00:00Z",
            },
            "baseline_seen": {"https://www.anthropic.com/research/a": "2026-12-22T00:00:00Z"},
            "item_count": 101,
        }
        merged = merge_state.merge_states(local, remote)
        entry = merged["sources"]["anthropic-research"]
        self.assertEqual(set(entry["seen"]), {
            "https://www.anthropic.com/research/a",
            "https://www.anthropic.com/research/b",
        })
        self.assertEqual(entry["baseline_seen"], {"https://www.anthropic.com/research/a": "2026-12-22T00:00:00Z"})
        self.assertEqual(entry["item_count"], 101)

    def test_low_count_runs_survives_merge_and_remote_wins_conflicts(self):
        local = copy.deepcopy(self.remote)
        remote = copy.deepcopy(self.remote)
        local["sources"]["aa-articles"] = {
            "seen": {"https://artificialanalysis.ai/articles/a": "2026-12-22T00:00:00Z"},
            "item_count": 10,
            "low_count_runs": 2,
        }
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(merged["sources"]["aa-articles"]["item_count"], 10)
        self.assertEqual(merged["sources"]["aa-articles"]["low_count_runs"], 2)
        remote["sources"]["aa-articles"] = {
            "seen": {"https://artificialanalysis.ai/articles/a": "2026-12-22T00:00:00Z"},
            "item_count": 10,
            "low_count_runs": 3,
        }
        merged = merge_state.merge_states(local, remote)
        self.assertEqual(merged["sources"]["aa-articles"]["low_count_runs"], 3)

    def test_self_merge_is_byte_identical_canonical_output(self):
        remote_bytes = canonical(self.remote).encode("utf-8")
        merged = merge_state.merge_states(self.remote, self.remote)
        self.assertEqual(merge_state.canonical_json(merged).encode("utf-8"), remote_bytes)

    def test_stale_heartbeat_only_merge_matches_remote_exactly(self):
        local = copy.deepcopy(self.remote)
        local["last_webhook_at"] = "2026-12-20T23:45:00Z"
        # A delayed run checked out before the remote gained a seen item and a newer heartbeat.
        del local["sources"]["hn"]["seen"]["https://news.ycombinator.com/item?id=2"]
        self.assertEqual(
            merge_state.canonical_json(merge_state.merge_states(local, self.remote)),
            canonical(self.remote),
        )
        # Same stale base but with genuinely new local seen data keeps the newer remote heartbeat.
        local["sources"]["hn"]["seen"]["https://news.ycombinator.com/item?id=3"] = "2026-12-20T04:00:00Z"
        merged = merge_state.merge_states(local, self.remote)
        self.assertEqual(merged["last_webhook_at"], self.remote["last_webhook_at"])
        self.assertEqual(
            set(merged["sources"]["hn"]["seen"]),
            {
                "https://news.ycombinator.com/item?id=1",
                "https://news.ycombinator.com/item?id=2",
                "https://news.ycombinator.com/item?id=3",
            },
        )

    def test_merge_is_idempotent(self):
        local = copy.deepcopy(self.remote)
        local["last_webhook_at"] = "2026-12-20T23:45:00Z"
        local["sources"]["hn"]["seen"]["https://news.ycombinator.com/item?id=3"] = "2026-12-20T04:00:00Z"
        once = merge_state.merge_states(local, self.remote)
        twice = merge_state.merge_states(once, self.remote)
        self.assertEqual(merge_state.canonical_json(twice), merge_state.canonical_json(once))


class MergeStateCliTest(unittest.TestCase):
    def setUp(self):
        self.script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "merge_state.py")

    def test_cli_writes_canonical_output_and_supports_in_place_remote(self):
        local = {
            "version": 1,
            "last_webhook_at": "2026-12-21T00:12:00Z",
            "sources": {"hn": {"seen": {"local-id": "2026-12-20T04:00:00Z"}}},
            "daily_counts": {"github-trending": {"date": "2026-12-20", "count": 7}},
        }
        remote = {
            "version": 1,
            "last_webhook_at": "2026-12-21T00:39:30Z",
            "sources": {"hn": {"seen": {"remote-id": "2026-12-20T01:00:00Z"}}},
            "daily_counts": {"github-trending": {"date": "2026-12-20", "count": 5}},
        }
        expected = merge_state.merge_states(local, remote)
        with tempfile.TemporaryDirectory() as temp_dir:
            local_path = os.path.join(temp_dir, "local.json")
            remote_path = os.path.join(temp_dir, "remote.json")
            output_path = os.path.join(temp_dir, "merged.json")
            with open(local_path, "w", encoding="utf-8") as handle:
                json.dump(local, handle)
            with open(remote_path, "w", encoding="utf-8") as handle:
                handle.write(canonical(remote))
            result = subprocess.run(
                [sys.executable, self.script, local_path, remote_path, output_path],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(output_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), canonical(expected))

            result = subprocess.run(
                [sys.executable, self.script, local_path, output_path, output_path],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(output_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), canonical(expected))

    def test_cli_rejects_non_object_state_without_writing_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            local_path = os.path.join(temp_dir, "local.json")
            remote_path = os.path.join(temp_dir, "remote.json")
            output_path = os.path.join(temp_dir, "merged.json")
            with open(local_path, "w", encoding="utf-8") as handle:
                handle.write("[1, 2]")
            with open(remote_path, "w", encoding="utf-8") as handle:
                handle.write("{}")
            result = subprocess.run(
                [sys.executable, self.script, local_path, remote_path, output_path],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("JSON object", result.stderr)
            self.assertFalse(os.path.exists(output_path))
            self.assertFalse(os.path.exists(output_path + ".tmp"))

    def test_cli_usage_error(self):
        result = subprocess.run([sys.executable, self.script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
