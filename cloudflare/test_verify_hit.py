"""Cross-check the actual JS writer against the local read-only gate, entirely offline."""
import base64
from copy import deepcopy
import json
from datetime import timedelta
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import verify_hit as gate

ROOT = Path(__file__).resolve().parent
TEST_WRITER = r"""
import {authorize, bodyFor} from "./delivery.mjs";
import {digest} from "./ledger.mjs";
const env = {RADAR_VAULT_ID:"7", RADAR_AUTHOR_ID:"42", RADAR_SIGNER_COMMIT:"e".repeat(40),
  REVISION:{id:"approved"}, RADAR_VAULT_REPOSITORY:"im-khang/example", RADAR_ARCHIVE_TOKEN:"local-only"};
const e = {source:"openai", generation:3, item:{id:"item-1", title:"Unicode ví dụ", published:"2026-12-29T11:01:00Z",
  url:"https://example.invalid/item-1"}, detected:Date.parse("2026-12-29T11:02:03.123Z"), revision:"approved"};
e.event_id = "radar:" + await digest(JSON.stringify([e.source,e.item.id]));
const files = {}, messages = [];
globalThis.fetch = async (url, options) => {
  if (!url.startsWith("https://api.github.com/repos/im-khang/example")) throw new Error("unexpected target");
  const signed = sha => ({sha,author:{id:42},commit:{verification:{verified:true,reason:"valid"},
    committer:{date:"2026-12-29T11:02:05Z"}}});
  if (url.includes("/commits/")) return Response.json(signed(env.RADAR_SIGNER_COMMIT));
  if (url.includes("/commits?")) return Response.json(messages.length===2 ? [signed("c".repeat(40))] : []);
  if (!url.includes("/contents/")) return Response.json({id:7,private:true,default_branch:"main",full_name:env.RADAR_VAULT_REPOSITORY});
  const path = url.split("/contents/")[1].split("?")[0];
  if (!options.body) return files[path] ? Response.json(files[path]) : new Response(null,{status:404});
  const data=JSON.parse(options.body);
  if (data.sha || files[path]) throw new Error("unexpected overwrite");
  files[path]={type:"file",encoding:"base64",content:data.content,path,sha:"a".repeat(40)};
  messages.push(data.message);
  return Response.json({content:files[path],commit:{sha:"c".repeat(40)}});
};
Date.now = () => e.detected + 3000;
await authorize(env,e);
await authorize(env,e);
if (messages.length!==2) throw new Error("non-idempotent archive");
console.log(JSON.stringify({body:bodyFor(e),files}));
"""


class VerifyHitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", TEST_WRITER], cwd=ROOT,
        ))

    def setUp(self):
        self.files = deepcopy(self.sample["files"])
        self.body = deepcopy(self.sample["body"])
        self.policy = {
            "RADAR_GENERATION": "3", "RADAR_VAULT_REPOSITORY": "im-khang/example",
            "RADAR_VAULT_ID": "7", "RADAR_CLAIM_STORE": "local-test",
            "RADAR_AUTHOR_ID": "42", "RADAR_REVISION": "approved",
            "RADAR_FROM_UTC": "2026-12-29T11:00:00Z", "RADAR_UNTIL_UTC": "2026-12-29T12:00:00Z",
        }
        self.received = "2026-12-29T11:02:08.000Z"
        self.now = gate.utc("2026-12-29T11:02:09Z")
        self.event = {}
        self.commits = [{"sha": "c" * 40, "author": {"id": 42}, "commit": {
            "verification": {"verified": True, "reason": "valid"}, "committer": {"date": "2026-12-29T11:02:05Z"},
        }}]

    def api(self, path):
        if path.endswith("/example"):
            return {"id": 7, "private": True, "default_branch": "main", "full_name": "im-khang/example"}
        if "/commits?" in path:
            return self.commits
        self.assertTrue(path.endswith("?ref=" + "c" * 40))
        return self.files[path.split("/contents/")[1].split("?")[0]]

    def verify(self):
        return gate.verify(self.body, self.received, self.policy, self.api, now=self.now, evidence=self.event)

    def test_match_and_atomic_replay_guard(self):
        key = self.verify()
        self.assertEqual(key, gate.sha256(self.body["event_id"]))
        with tempfile.TemporaryDirectory(dir=ROOT / ".wrangler") as directory:
            self.initialize(directory)
            gate.claim(directory, self.event, self.policy, now=self.now)
            with self.assertRaises(FileExistsError):
                gate.claim(directory, self.event, self.policy, now=self.now)

    def initialize(self, directory):
        path = Path(directory, "claims.jsonl")
        with path.open("x") as f:
            os.chmod(path, 0o600)
            print(json.dumps({"kind":"radar_claims_v1", "store":"local-test"}), file=f)
            print(json.dumps({"kind":"authority", "mode":"cloud", "revision":"approved", "generation":3}), file=f)
        return path

    def test_body_and_path_tampering(self):
        for change in (dict(kind="radar_release_observation_v1"), dict(source="meta-news"),
                       dict(lines=["rewritten"]), dict(radar_file="../../private"), dict(generation=4),
                       dict(lines=[]), dict(extra=True), dict(detected_at="2026-12-29T11:02:03.456Z")):
            with self.subTest(keys=list(change)):
                self.body = {**self.sample["body"], **change}
                with self.assertRaises(ValueError):
                    self.verify()

    def test_rejects_revision_mismatch_and_unauthorized_history(self):
        self.policy["RADAR_REVISION"] = "retired"
        with self.assertRaises(ValueError):
            self.verify()
        self.policy["RADAR_REVISION"] = "approved"
        self.commits[0]["author"]["id"] = 1
        with self.assertRaises(ValueError):
            self.verify()
        self.commits[0]["author"]["id"] = 42
        self.commits[0]["commit"]["verification"]["verified"] = False
        with self.assertRaises(ValueError):
            self.verify()
        self.commits[0]["commit"]["verification"]["verified"] = True
        self.commits *= 2
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_future_authorization_and_wrong_daily_blob(self):
        self.received = "2026-12-29T11:02:04Z"
        with self.assertRaises(ValueError):
            self.verify()
        self.received = "2026-12-29T11:02:08Z"
        self.files[self.body["radar_file"]]["content"] = base64.b64encode(b"other").decode()
        with self.assertRaises(ValueError):
            self.verify()

    def test_ambiguous_or_missing_evidence_never_validates(self):
        with self.assertRaises(ValueError):
            json.loads('{"source":"a","source":"b"}', object_pairs_hook=gate.distinct)
        with self.assertRaises(PermissionError):
            gate.verify(self.body, self.received, self.policy, lambda _: self.denied(), now=self.now)

    def envelope(self, update=None):
        ms = int(gate.utc(self.received).timestamp() * 1000)
        self.policy.update(RADAR_CALL_ID="call_123", RADAR_RECEIVED_MS=str(ms))
        inner = {"receivedAt": ms, "body": {"kind": "json", "value": self.body}}
        inner.update(update or {})
        return {"result": {"callId": "call_123", "text": "<<<\n" + json.dumps(inner) + "\n>>>"}}

    def test_orca_wrapper_and_legacy_read_only(self):
        envelope = self.envelope()
        body, received = gate.normalize(json.dumps(envelope).encode(), self.policy, True)
        self.assertEqual(gate.verify(body, received, self.policy, self.api, self.now), self.verify())
        legacy = json.dumps({"body": self.body, "receivedAt": self.received}).encode()
        self.assertEqual(gate.normalize(legacy, self.policy), (body, received))
        with self.assertRaises(ValueError):
            gate.normalize(legacy, self.policy, True)

    def test_rejects_wrapper_ambiguity_and_untrusted_ids_or_times(self):
        for invalid in ({"receivedAt": True}, {"receivedAt": 123}, {"callId": "forged"},
                        {"body":{"value":self.body, "kind":"text"}},
                        {"body":{"value":self.body, "kind":"json", "raw":"x"}}):
            with self.assertRaises(ValueError):
                gate.normalize(json.dumps(self.envelope(invalid)).encode(), self.policy)
        for text in ["<<<\n{}\n>>>\n<<<\n{}\n>>>", "<<< {} >>>", ">>>", '<<<\n{"k":1,"k":2}\n>>>']:
            e = self.envelope()
            e["result"]["text"] = text
            with self.assertRaises(ValueError):
                gate.normalize(json.dumps(e).encode(), self.policy)
        e = self.envelope()
        self.policy["RADAR_CALL_ID"] = "wrong"
        with self.assertRaises(ValueError):
            gate.normalize(json.dumps(e).encode(), self.policy)

    def test_processing_deadline_freshness_and_generation(self):
        for when in ("2026-12-29T11:02:07Z", "2026-12-29T12:00:00Z"):
            with self.assertRaises(ValueError):
                gate.verify(self.body, self.received, self.policy, self.api, gate.utc(when))
        self.policy["RADAR_UNTIL_UTC"] = "2027-01-01T00:00:00Z"
        with self.assertRaises(ValueError):
            gate.verify(self.body, self.received, self.policy, self.api, self.now + timedelta(days=1))
        self.policy["RADAR_VAULT_ID"] = "8"
        with self.assertRaises(ValueError):
            self.verify()

    def test_real_release_contract_requires_correct_repo_id_case_tag_and_publication(self):
        repo = "openai/codex"
        tag = "v1-Beta"
        key = "github:965415649:123"
        record = dict(source_id="tag:github.com,2008:Repository/965415649/" + tag, published="2026-12-29T11:01:00Z")
        url = "https://github.com/openai/codex/releases/tag/" + tag
        origin = {"repos/" + repo: {"full_name": repo, "id": 965415649, "private": False}}
        path = "repos/openai/codex/releases/123"
        release = dict(id=123, tag_name=tag, draft=False, html_url=url,
                       url="https://api.github.com/" + path, published_at=record["published"])
        origin[path] = release
        gate.verify_release(origin.__getitem__, "codex", key, record, url)
        for wrong in [dict(id=124), dict(tag_name=tag.lower()), dict(draft=True), dict(html_url=url.lower()),
                      dict(url="https://example.invalid/"), dict(published_at="2026-12-29T11:01:01Z")]:
            origin[path] = {**release, **wrong}
            with self.assertRaises(ValueError):
                gate.verify_release(origin.__getitem__, "codex", key, record, url)
        with self.assertRaises(ValueError):
            gate.verify_release(origin.__getitem__, "ollama", key, record, url)

    def test_shared_lock_survives_interruption_and_legacy_rollback(self):
        self.verify()
        with tempfile.TemporaryDirectory(dir=ROOT / ".wrangler") as directory:
            with self.assertRaises(FileNotFoundError):
                gate.claim(directory, self.event, self.policy, now=self.now)
            journal = self.initialize(directory)
            gate.claim(directory, self.event, self.policy, now=self.now)
            # No downstream result. The first claim remains a hold after rollback.
            legacy = dict(self.policy, RADAR_GENERATION="4", RADAR_REVISION="approved-main")
            with journal.open("a") as f:
                print(json.dumps(dict(kind="authority", mode="legacy", generation=4, revision="approved-main")), file=f)
            same_url = dict(self.event, source_id="other", event_id=None, url=self.event["url"] + "?utm_id=ad")
            with self.assertRaises(FileExistsError):
                gate.claim(directory, same_url, legacy, mode="legacy", now=self.now)
            distinct = dict(same_url, url="https://example.invalid/new")
            with self.assertRaises(ValueError):
                gate.claim(directory, distinct, self.policy, now=self.now)
            gate.claim(directory, distinct, legacy, mode="legacy", now=self.now)
            with journal.open("a") as f:
                f.write('{"kind":"claimed"')
            with self.assertRaises(ValueError):
                gate.claim(directory, dict(distinct, source_id="x", url="https://example.invalid/3"),
                           legacy, mode="legacy", now=self.now)

    def denied(self):
        raise PermissionError()


if __name__ == "__main__":
    unittest.main()
