import assert from "node:assert/strict";
import { test } from "node:test";
import { emptyStore, fixture, time } from "./attempt-fixture.mjs";
import { deliver, fence, reconcile, flush } from "./delivery.mjs";
import { prepareEvidence, restoreEntries } from "./evidence.mjs";
import { snapshot, preserve } from "./recovery.mjs";

async function setup(t, exclude) {
  t.mock.timers.enable({ apis: ["Date"], now: time - 10000 });
  const ctx = await fixture(exclude);
  t.after(() => ctx.close());
  t.mock.timers.setTime(time + 1000);
  return ctx;
}

test("v2 commits both stores before one POST, no vault permission or v1 fallback", async t => {
  const { db, env, storage, id } = await setup(t);
  let sends = 0;
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url, env.ORCA_PRODUCTION_URL);
    sends++;
    const wire = JSON.parse(opts.body);
    assert.deepEqual(Object.keys(wire), ["kind", "delivery_id", "hit"]);
    const [row] = db.prepare("SELECT record,status FROM radar_attempt_v2").all();
    assert.deepEqual(JSON.parse(row.record).envelope, wire);
    assert.equal(row.status, "unknown");
    assert.equal((await storage.get("event:" + id)).state, "unknown");
    assert.equal(wire.hit.event_id, id);
    return new Response(null, { status: 204 });
  });
  const run = () => deliver(storage, env, id);
  assert.deepEqual(await Promise.all([run(), run()]), ["accepted", "idle"]);
  assert.equal(sends, 1);
  assert.equal(db.prepare("SELECT status FROM radar_attempt_v2").get().status, "accepted");
  const backup = await snapshot(storage);
  const restored = await preserve(storage, backup);
  assert.ok(restored.entries.some(([k, v]) => k.startsWith("attempt:") && v.status === "accepted"));
  const fresh = emptyStore();
  t.after(() => fresh.db.close());
  await restoreEntries(fresh.storage, restored.entries);
  assert.equal((await snapshot(fresh.storage)).hash, backup.hash);
  await assert.rejects(restoreEntries(fresh.storage, restored.entries), /Nonempty/);
  db.exec("UPDATE radar_attempt_v2 SET status='unknown'");
  await assert.rejects(snapshot(storage), /mismatch/);
  for (const overrides of [{ RADAR_ARCHIVE_TOKEN: "isolated" }, { RADAR_PROOF_MODE: "" },
    { RADAR_PROOF_MODE: "github-v1" }, { ORCA_RECEIPT_URL: env.ORCA_PRODUCTION_URL }])
    await assert.rejects(fence(storage, { ...env, ...overrides }), /transition/);
});

test("existing SQL or an unprotected revision cannot become a proof store", async t => {
  const { env, storage, db } = await setup(t);
  await storage.delete("evidence-table");
  await assert.rejects(prepareEvidence(storage, { ...env, REVISION: { id: "other" } }), /Unprotected/);
  await assert.rejects(prepareEvidence(storage, env), /already exists/);
  assert.equal(await storage.get("evidence-table"), undefined);
  assert.equal(db.prepare("SELECT count(*) AS n FROM radar_attempt_v2").get().n, 0);
});

test("storage failure before POST rolls back the attempt, even if private sync is unavailable", async t => {
  const { env, db, storage, id } = await setup(t);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  db.exec("CREATE TRIGGER deny BEFORE INSERT ON radar_attempt_v2 BEGIN SELECT RAISE(ABORT,'write failed'); END");
  await assert.rejects(deliver(storage, env, id), /write failed/);
  assert.equal((await storage.list({ prefix:"attempt:" })).size, 0);
  assert.equal(calls, 0);
});

test("a missing post-commit readback never sends", async t => {
  const { env, storage, id } = await setup(t);
  const original = storage.sql.exec;
  t.mock.method(storage.sql, "exec", (sql, ...params) =>
    sql.startsWith("SELECT record") ? { toArray: () => [] } : original(sql, ...params));
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  await assert.rejects(deliver(storage, env, id), /readback/);
  assert.equal(calls, 0);
  assert.equal(await deliver(storage, env, id), "idle");
});

test("429 and lost response retain two distinct attempts, one event and no blind replay", async t => {
  const { db, storage, env, id } = await setup(t);
  const calls = [];
  t.mock.method(globalThis, "fetch", async (_, options) => {
    calls.push(JSON.parse(options.body));
    if (calls.length === 1) return new Response(null, { status: 429 });
    throw new Error("lost");
  });
  assert.equal(await deliver(storage, env, id), "retry");
  t.mock.timers.setTime(time + 70000);
  assert.equal(await deliver(storage, env, id), "unknown");
  assert.equal(await deliver(storage, env, id), "idle");
  assert.equal(calls.length, 2);
  assert.notEqual(calls[0].delivery_id, calls[1].delivery_id);
  assert.deepEqual(calls[0].hit, calls[1].hit);
  const states = () => db.prepare("SELECT status FROM radar_attempt_v2 ORDER BY rowid").all().map(r => r.status);
  assert.deepEqual(states(), ["retry", "unknown"]);
  await reconcile(storage, { ...env, RECONCILE_ID:id, RECONCILE_RESULT:"received",
    RECONCILE_SENT_AT:(await storage.get("event:" + id)).sent_at });
  assert.deepEqual(states(), ["retry", "confirmed"]);
});

test("old creation entering a ranking has durable archive evidence without sending", async t => {
  const { db, storage, env, id } = await setup(t);
  const event = await storage.get("event:" + id);
  event.item.published = "2026-12-01T00:00:00Z";
  await storage.put("event:" + id, { ...event, source: "hf-models", state: undefined });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  await flush(storage, env, await storage.get("authority"));
  const row = db.prepare("SELECT status, record FROM radar_attempt_v2").get();
  assert.equal(row.status, "archive-only");
  assert.equal(JSON.parse(row.record).published, event.item.published);
  assert.equal(calls, 0);
});

test("excluded observations are inspectable without a wakeup", async t => {
  const { db, env, storage, id } = await setup(t, "duplicate");
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  assert.equal(await deliver(storage, env, id), "archive-only");
  assert.equal(calls, 0);
  const row = db.prepare("SELECT record,status FROM radar_attempt_v2").get();
  assert.equal(row.status, "archive-only");
  assert.equal(JSON.parse(row.record).sent_at, null);
});

test("opt-in shadow samples just one durable observation and cannot send", async t => {
  const { db, env, storage, id } = await setup(t);
  const shadow = { ...env, AUTHORITY: "shadow", GENERATION: "4", REVISION: { id: "inspect" } };
  delete shadow.ORCA_PRODUCTION_URL;
  delete shadow.ORCA_PRODUCTION_KEY;
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  const owner = await fence(storage, shadow);
  await storage.put("controller", { revision:"inspect", last: time });
  await prepareEvidence(storage, shadow);
  const event = await storage.get("event:" + id);
  for (const key of [id, "second"]) {
    await storage.put("event:" + key, { ...event, event_id:key, state:undefined, generation:4 });
    await storage.put("pending:" + key, true);
  }
  await flush(storage, shadow, owner);
  const attempts = db.prepare("SELECT status,record FROM radar_attempt_v2").all();
  assert.equal(attempts.length, 1);
  assert.equal(attempts[0].status, "shadow");
  assert.equal(JSON.parse(attempts[0].record).sent_at, null);
  assert.equal(calls, 0);
});

test("secret URL requires explicit v2 opt-in and sends no authorization header", async t => {
  const { env, storage, id } = await setup(t);
  await assert.rejects(fence(storage, { ...env, ORCA_TRANSPORT: "secret-url" }), /transition/);
  delete env.ORCA_PRODUCTION_KEY;
  await assert.rejects(fence(storage, env), /transition/);
  env.ORCA_TRANSPORT = "secret-url";
  await assert.rejects(fence(storage, { ...env, RADAR_PROOF_MODE: "github-v1" }), /transition/);
  await fence(storage, env);
  let count = 0;
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    count++;
    assert.equal(url, env.ORCA_PRODUCTION_URL);
    assert.equal(opts.redirect, "manual");
    assert.equal(new Headers(opts.headers).has("authorization"), false);
    assert.equal(JSON.parse(opts.body).kind, "radar_cloud_hit_v2");
    return new Response(null, { status: 204 });
  });
  assert.equal(await deliver(storage, env, id), "accepted");
  assert.equal(await deliver(storage, env, id), "idle");
  assert.equal(count, 1);
});

test("retired unknown becomes absent only after reconciliation and survives a revision change", async t => {
  const { storage, env, id } = await setup(t);
  t.mock.method(globalThis, "fetch", async () => { throw new Error("lost"); });
  assert.equal(await deliver(storage, env, id), "unknown");
  const e = await storage.get("event:" + id);
  const shadow = { ...env, AUTHORITY: "shadow", GENERATION: "4", REVISION: { id: "retired" },
    RECONCILE_ID: id, RECONCILE_SENT_AT: e.sent_at, RECONCILE_RESULT: "absent" };
  await fence(storage, shadow);
  await storage.put("controller", { revision: "retired", last: time });
  await reconcile(storage, shadow);
  const sealed = emptyStore();
  t.after(() => sealed.db.close());
  const backup = await snapshot(storage);
  await preserve(sealed.storage, backup);
  await storage.put("controller", { revision: "next", last: time + 60000 });
  const saved = await sealed.storage.get("copy");
  assert.deepEqual(saved, backup);
  const old = new Map(JSON.parse(saved.data));
  assert.equal(old.get("attempt:" + e.delivery_id).status, "absent");
  assert.equal(old.get("controller").revision, "retired");
  assert.equal(old.has("unknown:" + id), false);
});

test("isolated shadow diagnostic pins hook and reservation even on a lost response", async t => {
  const { diagnostic } = await import("./receipt.mjs");
  const { storage, env, id } = await setup(t);
  const shadow = { ...env, AUTHORITY: "shadow", GENERATION: "0", REVISION: { id: "observe" },
    DIAGNOSTIC_HOOK_ID: "wh_abcdefghijklmnop", DIAGNOSTIC_REVISION: "prior",
    DIAGNOSTIC_UNTIL_UTC: new Date(time + 60000).toISOString() };
  delete shadow.ORCA_PRODUCTION_URL;
  delete shadow.ORCA_PRODUCTION_KEY;
  const owner = { mode: "shadow", generation: 0, revision: "observe" };
  await storage.put("authority", owner);
  const event = await storage.get("event:" + id);
  await storage.put("event:" + id, { ...event, generation: 0, state: undefined });
  await flush(storage, { ...shadow, REVISION: { id: "prior" } }, { ...owner, revision: "prior" });
  shadow.DIAGNOSTIC_ID = await storage.get("sample:prior");
  let count = 0;
  t.mock.method(globalThis, "fetch", async (_, opts) => {
    count++;
    assert.equal((await storage.get("diagnostic:v2")).state, "unknown");
    assert.equal(JSON.parse(opts.body).delivery_id, shadow.DIAGNOSTIC_ID);
    throw new Error("lost");
  });
  shadow.ORCA_RECEIPT_URL = "https://sink.invalid/wh_other";
  assert.equal(await diagnostic(storage, shadow, owner), "unverified-target");
  shadow.ORCA_RECEIPT_URL = "https://sink.invalid/wh_abcdefghijklmnop/test";
  await diagnostic(storage, { ...shadow, ORCA_PRODUCTION_URL: "https://production.invalid" }, owner);
  assert.equal(count, 0);
  await Promise.all([diagnostic(storage, shadow, owner), diagnostic(storage, shadow, owner)]);
  await diagnostic(storage, shadow, owner);
  assert.equal(count, 1);
  assert.equal((await storage.get("attempt:" + shadow.DIAGNOSTIC_ID)).status, "shadow");
});
