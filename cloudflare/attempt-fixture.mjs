// Standalone, in-memory test harness for the JS sender → Python reader boundary.
import { DatabaseSync } from "node:sqlite";
import { digest } from "./ledger.mjs";
import { fence, deliver, flush, reconcile } from "./delivery.mjs";
import { prepareEvidence } from "./evidence.mjs";
import { releases } from "./radar.mjs";
import { registry, sources } from "./sources.mjs";

export const time = Date.parse("2026-12-29T11:02:03.123Z");

export function emptyStore() {
  const db = new DatabaseSync(":memory:");
  const data = new Map();
  let chain = Promise.resolve();
  const storage = {
    sql: { exec(statement, ...args) {
      const rows = db.prepare(statement).all(...args);
      return { toArray: () => rows };
    } },
    get: async key => structuredClone(Array.isArray(key) ? new Map(key.filter(k => data.has(k))
      .map(k => [k, data.get(k)])) : data.get(key)),
    put: async (key, value) => data.set(key, structuredClone(value)),
    delete: async key => data.delete(key),
    list: async ({ prefix = "" }) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
    sync: async () => {},
    getCurrentBookmark: async () => "test-only",
    transaction(fn) {
      const result = chain.then(async () => {
        const before = structuredClone(data);
        db.exec("BEGIN");
        try {
          const value = await fn(storage);
          db.exec("COMMIT");
          return value;
        } catch (error) {
          db.exec("ROLLBACK");
          data.clear();
          before.forEach((v, k) => data.set(k, v));
          throw error;
        }
      });
      chain = result.catch(() => {});
      return result;
    },
  };
  return { storage, db };
}

export async function fixture(exclude = "") {
  const { storage, db } = emptyStore();
  const old = registry.sha;
  registry.sha = "d".repeat(40);
  const env = { AUTHORITY: "cloud", RADAR_PROOF_MODE: "durable-v2", GENERATION: "3",
    DISPATCH_ENABLED: "false", RECEIPT_FROM_UTC: "", RECEIPT_UNTIL_UTC: "",
    ORCA_PRODUCTION_URL: "https://sink.invalid/closed", ORCA_PRODUCTION_KEY: "isolated-test",
    REVISION: { id: "approved" }, HANDOFF_SHA: registry.sha, ACTIVATE_AT_UTC: new Date(time - 5000).toISOString(),
    RADAR: { getByName: () => ({ isStopped: async () => false }) } };
  await storage.put("controller", { revision: env.REVISION.id, last: time });
  await fence(storage, env);
  await prepareEvidence(storage, env);
  const id = "radar:" + await digest(JSON.stringify(["openai", "isolated-1"]));
  await storage.put("event:" + id, {
    source: "openai", event_id: id, detected: time, generation: 3, state: "ready", signatures: [], exclude,
    persisted_at: new Date(time + 100).toISOString(), item: { id: "isolated-1", title: "Unicode ví dụ",
      published: "2026-12-29T11:01:00Z", url: "https://example.invalid/isolated-1" },
  });
  await storage.put("pending:" + id, true);
  return { db, storage, env, id, close() { registry.sha = old; db.close(); } };
}

export async function example(exclude) {
  const { mock } = await import("node:test");
  mock.timers.enable({ apis: ["Date"], now: time - 10000 });
  const ctx = await fixture(exclude === "lost" ? "" : exclude);
  try {
    mock.timers.setTime(time + 1000);
    let sent;
    mock.method(globalThis, "fetch", async (url, options) => {
      if (url !== ctx.env.ORCA_PRODUCTION_URL || sent) throw new Error("Unexpected call");
      sent = JSON.parse(options.body);
      if (exclude === "lost") throw new Error("lost reply");
      return new Response(null, { status: 204 });
    });
    mock.method(console, "log", () => {});
    let state;
    if (exclude === "shadow") {
      const env = { ...ctx.env, AUTHORITY: "shadow", GENERATION: "4", REVISION: { id: "inspect" } };
      delete env.ORCA_PRODUCTION_URL;
      delete env.ORCA_PRODUCTION_KEY;
      const owner = await fence(ctx.storage, env);
      await ctx.storage.put("controller", { revision: "inspect", last: time });
      await prepareEvidence(ctx.storage, env);
      const key = "event:" + ctx.id;
      await ctx.storage.put(key, { ...await ctx.storage.get(key), state: undefined, generation: 4, exclude: "" });
      state = await flush(ctx.storage, env, owner);
    } else state = await deliver(ctx.storage, ctx.env, ctx.id);
    let sealed;
    if (exclude === "lost") {
      const { snapshot, preserve, retire } = await import("./recovery.mjs");
      const env = { ...ctx.env, AUTHORITY: "shadow", GENERATION: "4", REVISION: { id: "paused" } };
      let stopped = false;
      env.RADAR = { getByName: () => ({ stop: async () => { stopped = true; }, isStopped: async () => stopped }) };
      await retire(ctx.storage, env);
      if (!stopped || state !== "unknown") throw new Error("Unstopped writer");
      const first = new Map(JSON.parse((await snapshot(ctx.storage)).data));
      if (first.get("authority").mode !== "cloud" || !first.has("unknown:" + ctx.id)) throw new Error("Bad first seal");
      await fence(ctx.storage, env);
      await ctx.storage.put("controller", { revision: "paused", last: time + 4000 });
      await reconcile(ctx.storage, { ...env, RECONCILE_ID: ctx.id, RECONCILE_RESULT: "received",
        RECONCILE_SENT_AT: first.get("event:" + ctx.id).sent_at });
      for (const key of Object.keys(sources))
        await ctx.storage.put((releases[key] ? "cursor:" : "feed:") + key, { baseline: 1 });
      const copy = emptyStore();
      try {
        await preserve(copy.storage, await snapshot(ctx.storage));
        sealed = await copy.storage.get("copy");
      } finally { copy.db.close(); }
    }
    const [row] = ctx.db.prepare("SELECT delivery_id, record, status FROM radar_attempt_v2").all();
    return { sent, state, sealed, record: JSON.parse(row.record), status: row.status,
      event: await ctx.storage.get("event:" + ctx.id) };
  } finally {
    mock.restoreAll();
    mock.timers.reset();
    ctx.close();
  }
}
