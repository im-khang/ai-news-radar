"""Cross-check the actual JS writer against the local read-only gate, entirely offline."""
import base64
from copy import deepcopy
import json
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
            "RADAR_AUTHOR_ID": "42", "RADAR_REVISION": "approved",
            "RADAR_FROM_UTC": "2026-12-29T11:00:00Z", "RADAR_UNTIL_UTC": "2026-12-29T12:00:00Z",
        }
        self.received = "2026-12-29T11:02:08.000Z"
        self.commits = [{"sha": "c" * 40, "author": {"id": 42}, "commit": {
            "verification": {"verified": True}, "committer": {"date": "2026-12-29T11:02:05Z"},
        }}]

    def api(self, path):
        if path.endswith("/example"):
            return {"private": True, "default_branch": "main", "full_name": "im-khang/example"}
        if "/commits?" in path:
            return self.commits
        self.assertTrue(path.endswith("?ref=" + "c" * 40))
        return self.files[path.split("/contents/")[1].split("?")[0]]

    def verify(self):
        return gate.verify(self.body, self.received, self.policy, self.api)

    def test_match_and_atomic_replay_guard(self):
        key = self.verify()
        self.assertEqual(key, gate.sha256(self.body["event_id"]))
        with tempfile.TemporaryDirectory(dir=ROOT / ".wrangler") as directory:
            gate.claim(directory, key)
            with self.assertRaises(FileExistsError):
                gate.claim(directory, self.verify())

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
            gate.verify(self.body, self.received, self.policy, lambda _: self.denied())

    def denied(self):
        raise PermissionError()


if __name__ == "__main__":
    unittest.main()
