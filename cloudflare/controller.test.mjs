import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { groups, collect, download, bounded } from "./collect.mjs";
import { releases } from "./radar.mjs";
import { feeds, publicHeaders } from "./github.mjs";
import { registry, sources, stamp } from "./sources.mjs";
import { fresh, classify, select, signatures, line, digest, scan, captureRelease } from "./ledger.mjs";
import { deliver, flush, fence, reconcile, archive, authorize } from "./delivery.mjs";
import { snapshot, preserve, prepare } from "./recovery.mjs";

function memory(init = {}) {
  const data = new Map(Object.entries(init));
  let chain = Promise.resolve();
  const store = {
    data,
    async list({ prefix = "", limit = Infinity } = {}) {
      return new Map(structuredClone([...data].filter(([key]) => key.startsWith(prefix)).sort().slice(0, limit)));
    },
    async put(key, val) { data.set(key, structuredClone(val)); },
    async get(key) {
      return Array.isArray(key) ? new Map(structuredClone(key.filter(k => data.has(k)).map(k => [k, data.get(k)]))) :
        structuredClone(data.get(key));
    },
    async delete(key) { data.delete(key); },
    async sync() {},
    async getCurrentBookmark() { return "point"; },
    transaction(fn) {
      const result = chain.then(() => fn(store));
      chain = result.catch(() => {});
      return result;
    },
  };
  return store;
}
const now = Date.parse("2026-12-29T18:00:00Z");
const shadow = { GENERATION: "0", AUTHORITY: "shadow", REVISION: { id: "v1" } };
function item(id) {
  return { id, title: "A new model update for developers", url: "https://example.org/" + id, published: stamp(now) };
}
function event(id, source = "openai") {
  return { event_id: id, source, item: item(id), generation: 1, detected: now + 2000, state: "ready", signatures: [] };
}

test("one minute releases and staggered cohorts fit bounded fanout and cover the exact registry", () => {
  const all = Object.keys(sources).sort();
  for (let i = 0; i < 36; i++) {
    const due = groups(i * 60000);
    assert.ok(due.length + Object.keys(releases).length + 4 < 50);
    assert.ok(due.every(batch => batch.length <= 4));
    const keys = [...Object.keys(releases), ...due.flat()];
    assert.equal(new Set(keys).size, keys.length);
    const coverage = new Set([...keys, ...groups((i + 1) * 60000).flat(), ...groups((i + 2) * 60000).flat()]);
    assert.deepEqual(all.filter(k => !coverage.has(k) && !["nobsai", "anthropics-repos"].includes(k)), []);
    for (const offset of [3, 4]) for (const key of groups((i + offset) * 60000).flat()) coverage.add(key);
    assert.deepEqual([...coverage].sort(), all);
  }
  const config = readFileSync(new URL("wrangler.toml", import.meta.url), "utf8");
  for (const flag of ['AUTHORITY = "shadow"', 'RECEIPT_FROM_UTC = ""', 'RECEIPT_UNTIL_UTC = ""',
    'DISPATCH_ENABLED = "false"', "workers_dev = false", "preview_urls = false"]) assert.ok(config.includes(flag));
});

test("preserves silent baseline, low-count guard, cap, stale and late items", () => {
  const s = sources["openai-dev-blog"], state = {};
  const first = Array.from({ length: 10 }, (_, i) => item("a" + i));
  assert.equal(select(s, first, state, now).stats.status, "baseline");
  for (let i = 0; i < 3; i++) assert.equal(select(s, [item("b")], state, now).stats.status, "held");
  assert.equal(select(s, [item("b")], state, now).selected.length, 1);
  const rest = first.map((_, i) => item("c" + i));
  assert.equal(select(s, rest, state, now).selected[0].webhook_exclude, "flood_guard");
  const late = { ...item("late"), published: stamp(now - 300000) };
  assert.equal(select(sources.hn, [late], state, now).selected[0].id, "late");
  const expired = { ...item("old"), published: stamp(now - 86400001) };
  assert.equal(select(sources.hn, [expired], state, now).stats.stale, 1);
  assert.equal(select(sources.hn, [expired], state, now).stats.known, 1);
  assert.ok(fresh(s, { published: "2026-12-29T00:00:00Z" }, now));
  assert.ok(!fresh(s, { published: "2026-12-28T23:59:59Z" }, now));
  const cap = { ...sources["github-trending"], daily_cap: 2 };
  assert.equal(select(cap, [item("d"), item("e"), item("f")], state, now).stats.capped, 1);
  assert.equal(select(cap, [item("g")], state, now).stats.capped, 1);
});

test("cross-source priority, normalized query, exclusions and seven day history", () => {
  const cases = [event("tl", "ai-tldr"), event("hn", "hn"), event("first"), event("newsletter", "smol")];
  classify(cases, {}, now);
  assert.deepEqual(cases.map(e => e.exclude), ["duplicate", "duplicate", "", "roundup"]);
  const i = { url: "https://www.Example.org/path/?z=4&fbclid=x&utm_source=x&a=a%20b#p" };
  assert.equal(signatures(i)[0], "u:https://example.org/path?a=a+b&z=4");
  const story = event("story", "hn"), key = signatures(story.item)[1];
  assert.equal(classify([story], { [key]: stamp(now - 7 * 86400000) }, now)[0].exclude, "duplicate");
  assert.equal(classify([story], { [key]: stamp(now - 7 * 86400000 - 1000) }, now)[0].exclude, "");
});

test("rejects unrelated redirects, oversize bodies, timeouts and respects 429", async t => {
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => {
    calls++;
    if (calls === 1) return Response.redirect("https://example.org/untrusted/");
    if (calls === 2) throw new DOMException("aborted", "TimeoutError");
    return new Response("", { status: 429, headers: { "Retry-After": "400" } });
  });
  await assert.rejects(download(sources.openai.url, {}, { requests: 0, redirects: 0 }), /redirect/);
  await assert.rejects(bounded(new Response("large"), 3), /oversize/);
  assert.equal((await collect(sources.openai, {}, Date.now())).metrics.status, "timeout");
  const state = {}, start = Date.now();
  await collect(sources.openai, state, start);
  assert.ok(state.next >= start + 400000);
  assert.equal((await collect(sources.openai, state, start + 100000)).metrics.status, "backoff");
  assert.equal(calls, 3);
});

test("follow the official news migration only for the original source and verified path", async t => {
  let destination = "https://spacexsi.com/news";
  t.mock.method(globalThis, "fetch", async url => url === destination
    ? new Response("page") : Response.redirect(destination, 308));
  const metrics = { requests: 0, redirects: 0 };
  assert.equal((await download(sources.xai.url, {}, metrics)).text, "page");
  assert.equal(metrics.requests, 2);
  await assert.rejects(download(sources.openai.url, {}, metrics), /redirect/);
  destination += "/unrelated";
  await assert.rejects(download(sources.xai.url, {}, metrics), /redirect/);
});

test("trending holds HTML-only candidates and reserves REST headroom for releases", async t => {
  const html = ["a", "b"].map(name => "<article><h2><a href=\"/org/" + name +
    "\"></a></h2><p class=\"col-9\">AI model</p></article>").join("");
  let lookups = 0;
  t.mock.method(globalThis, "fetch", async url => {
    if (url === sources["github-trending"].url) return lookups ? new Response(null, { status: 304 }) : new Response(html, { headers: { etag: "tag" } });
    lookups++;
    return Response.json({ full_name: lookups === 1 ? "org/a" : "org/b", description: "AI model", topics: [], created_at: stamp(now) },
      { headers: { "x-ratelimit-remaining": "30" } });
  });
  const state = {};
  const { items, metrics } = await collect(sources["github-trending"], state, now);
  assert.equal(items.length, 1);
  assert.deepEqual(Object.keys(state.pendingMeta), ["org/b"]);
  assert.equal(metrics.unverified, 1);
  assert.equal(lookups, 1);
  assert.equal(state.etag, "tag");
  assert.equal(state.ranking.length, 2);
  const next = await collect(sources["github-trending"], state, now + 180000);
  assert.equal(next.metrics.http, 304);
  assert.equal(next.metrics.unverified, 0);
  assert.equal(next.items.length, 2);
});

test("shadow never claims a production event even when secrets and a receipt exist", async t => {
  const { storage, env } = await armed(t);
  const off = { ...env, ...drain, ORCA_RECEIPT_URL: "https://example.invalid/measure" };
  const owner = await fence(storage, off);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => { calls++; });
  assert.deepEqual(await flush(storage, off, owner), { held: 1 });
  assert.equal((await storage.get("event:q")).state, "held");
  assert.equal(calls, 0);
});

test("shared REST cooldown suppresses enrichment and a read credential never follows a redirect", async t => {
  const env = { GITHUB_PUBLIC_READ_TOKEN: "isolated-test" };
  const s = sources["anthropics-repos"];
  const target = "https://api.github.com/repos/openai/codex/releases/tags/v1";
  assert.ok(publicHeaders(target, env).Authorization);
  assert.ok(!publicHeaders("https://github.com/openai/codex/releases.atom", env).Authorization);
  assert.ok(!publicHeaders("https://api.github.com.example.org/repos/openai/codex", env).Authorization);
  const storage = memory(), calls = [];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    calls.push(Boolean(opts.headers.Authorization));
    if (calls.length === 1) return Response.redirect("https://api.github.com/other");
    if (url === sources["github-trending"].url) {
      return new Response('<article><h2><a href="/org/repo"></a></h2><p class="col-9">AI model</p></article>');
    }
    return new Response("", { status: 403, headers: { "x-ratelimit-remaining": "0",
      "x-ratelimit-reset": String(Math.floor(Date.now() / 1000) + 1800) } });
  });
  const denied = await collect(s, {}, Date.now(), storage, env);
  assert.equal(denied.metrics.http, 403);
  assert.ok(await storage.get("api-retry") > Date.now() + 1700000);
  assert.equal((await collect(s, {}, Date.now(), storage, env)).metrics.status, "api-backoff");
  const trend = await collect(sources["github-trending"], {}, Date.now(), storage, env);
  assert.equal(trend.metrics.unverified, 1);
  assert.deepEqual(calls, [true, false, false]);
});

test("a cold restart retains unresolved metadata and resumes after the recorded reset", async t => {
  const storage = memory({ "api-retry": now + 300000 });
  const state = {};
  const keys = Array.from({ length: 6 }, (_, i) => "org/model-" + i);
  t.mock.method(globalThis, "fetch", async url => {
    if (url === sources["github-trending"].url) {
      return new Response(keys.map(k => '<article><h2><a href="/' + k +
        '"></a></h2><p class="col-9">AI repository</p></article>').join(""));
    }
    return Response.json({ full_name: url.split("/repos/")[1], topics: ["AI"], created_at: stamp(now) },
      { headers: { "x-ratelimit-remaining": "45" } });
  });
  const s = sources["github-trending"];
  const first = await collect(s, state, now, storage);
  assert.equal(first.metrics.unverified, 6);
  assert.equal(first.metrics.requests, 1);
  const restored = structuredClone(state);
  assert.deepEqual(Object.keys(restored.pendingMeta), keys);
  for (const [i, remaining] of [4, 2, 0].entries()) {
    const later = await collect(s, restored, now + 301000 + i * 180000, storage);
    assert.equal(later.metrics.unverified, remaining);
    assert.equal(later.metrics.requests, 3);
    assert.ok(later.items.every(item => item.appeared === now));
  }
  assert.deepEqual(Object.keys(restored.metadata), keys);
  assert.equal((await collect(s, restored, now + 900000, storage)).metrics.requests, 1);
});

test("restores from independent sealed copy, refuses overwrite and repeated scheduled delivery", async () => {
  const legacy = memory(Object.fromEntries(Object.keys(feeds).map(k => ["cursor:" + k, { baseline: now, queue: [] }])));
  const separate = memory(), storage = memory();
  const env = { ...shadow, RADAR: { getByName: name => name === "release-observer"
    ? { snapshot: () => snapshot(legacy) } : { preserve: data => preserve(separate, data) } } };
  const at = Date.now();
  const before = await snapshot(legacy);
  assert.ok(await prepare({ storage }, env, at));
  assert.equal(await prepare({ storage }, env, at), false);
  assert.equal((await snapshot(legacy)).hash, before.hash);
  assert.equal((await separate.get("copy")).hash, before.hash);
  assert.deepEqual(await storage.get("cursor:codex"), await legacy.get("cursor:codex"));
  await assert.rejects(preserve(separate, await snapshot(storage)), /sealed/);
  await assert.rejects(preserve(separate, { ...before, data: "bad" }), /Bad recovery/);
});

test("a changed feed is durably recorded, restart and shadow cannot send", async t => {
  const storage = memory();
  const owner = await fence(storage, shadow);
  t.mock.timers.enable({ apis: ["Date"], now });
  let calls = 0;
  t.mock.method(globalThis, "fetch", async url => {
    assert.equal(url, sources.hn.url);
    const slug = calls++ ? "new" : "first";
    return new Response("<feed><entry><title>Update</title><link href='https://example.org/" + slug +
      "'/><published>" + stamp(now) + "</published></entry></feed>");
  });
  assert.equal((await scan(storage, "hn", now, 0)).status, "baseline");
  assert.equal((await scan(storage, "hn", now + 60000, 0)).fresh, 1);
  assert.equal((await scan(storage, "hn", now + 60000, 0)).status, "replay");
  assert.deepEqual(await flush(storage, shadow, owner), { observed: 1 });
  assert.deepEqual(await flush(storage, shadow, owner), {});
  assert.equal(calls, 2);
  const verified = { event: { event_id: "github:1:2", tag: "vFuture", published_at: stamp(now), detected_at: stamp(now) },
    data: { html_url: "https://github.com/openai/codex/releases/tag/vFuture", name: "Title" }, eligible: true };
  await captureRelease(storage, "codex", verified, 0);
  await captureRelease(storage, "codex", verified, 0);
  assert.equal((await storage.list({ prefix: "pending:" })).size, 1);
});

async function armed(t) {
  t.mock.timers.enable({ apis: ["Date"], now });
  const prior = registry.sha;
  registry.sha = "1".repeat(40);
  t.after(() => { registry.sha = prior; });
  const storage = memory({ "event:q": event("q"), "pending:q": true });
  const env = { ...shadow, GENERATION: "1", REVISION: { id: "v2" }, AUTHORITY: "cloud", DISPATCH_ENABLED: "false",
    RECEIPT_FROM_UTC: "", RECEIPT_UNTIL_UTC: "", HANDOFF_SHA: registry.sha, ACTIVATE_AT_UTC: stamp(now + 1000),
    RADAR_PROOF_MODE: "github-v1", RADAR_ARCHIVE_TOKEN: "test", ORCA_PRODUCTION_KEY: "test", ORCA_PRODUCTION_URL: "https://sink.invalid/only",
    RADAR_VAULT_REPOSITORY: "im-khang/example", RADAR_VAULT_ID: "7", RADAR_AUTHOR_ID: "42",
    RADAR_SIGNER_COMMIT: "e".repeat(40), RADAR: { getByName: () => ({ isStopped: async () => false }) } };
  await fence(storage, shadow);
  await fence(storage, env);
  t.mock.timers.setTime(now + 3000);
  return { storage, env };
}
const drain = { ...shadow, GENERATION: "2", REVISION: { id: "v3" } };
test("switch while archive is in flight fences old delivery and rollback", async t => {
  const { storage, env } = await armed(t);
  let sent = 0;
  t.mock.method(globalThis, "fetch", async () => { sent++; });
  const result = await deliver(storage, env, "q", async () => {
    await fence(storage, drain);
    return "blob";
  });
  assert.equal(result, "held");
  assert.equal(sent, 0);
  await assert.rejects(fence(storage, env), /Retired/);
  assert.equal(await deliver(storage, env, "q"), "idle");
});

test("lost response is quarantined until explicit absence correlated by ID and attempt", async t => {
  const { storage, env } = await armed(t);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    calls++;
    assert.equal(url, env.ORCA_PRODUCTION_URL);
    assert.equal(opts.headers["Idempotency-Key"], "q");
    assert.equal((await storage.get("event:q")).state, "unknown");
    if (calls === 1) throw new Error("ambiguous");
    return new Response(null, { status: 204 });
  });
  const run = () => deliver(storage, env, "q", async () => "blob");
  assert.deepEqual(await Promise.all([run(), run()]), ["unknown", "idle"]);
  assert.equal(await run(), "idle");
  const attempt = await storage.get("event:q");
  const ack = { ...env, RECONCILE_ID: "q", RECONCILE_RESULT: "absent" };
  await reconcile(storage, { ...ack, RECONCILE_SENT_AT: "wrong" });
  assert.equal(await run(), "idle");
  await reconcile(storage, { ...ack, RECONCILE_SENT_AT: attempt.sent_at });
  assert.equal(await run(), "accepted");
  assert.equal(calls, 2);
  assert.equal((await storage.get("event:q")).proof, attempt.proof);
});

test("archive failure cannot post, 429 waits and retries with the same ID", async t => {
  const { storage, env } = await armed(t);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: ++calls === 1 ? 429 : 204 }));
  assert.equal(await deliver(storage, env, "q", async () => { throw new Error(); }), "archive-error");
  assert.equal(calls, 0);
  const send = () => deliver(storage, env, "q", async () => "blob");
  t.mock.timers.setTime(now + 65000);
  assert.equal(await send(), "retry");
  assert.equal(await send(), "idle");
  t.mock.timers.setTime(now + 130000);
  assert.equal(await send(), "accepted");
  assert.equal(calls, 2);
});

test("archive is private, CAS-protected and holds identical lines after a lost write response", async t => {
  const { env } = await armed(t);
  const e = event("q");
  const old = "a".repeat(40), hash = "b".repeat(40);
  let data = btoa("original\n"), puts = 0, privateRepo = false;
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(opts.redirect, "manual");
    if (url.includes("/commits/")) return Response.json(signer(env.RADAR_SIGNER_COMMIT));
    if (!url.includes("/contents/")) return Response.json({ id: 7, private: privateRepo, full_name: env.RADAR_VAULT_REPOSITORY, default_branch: "main" });
    assert.ok(url.includes("00-inbox/bots/daily/2026-12-30-radar.md"));
    if (opts.method === "PUT") {
      puts++;
      const body = JSON.parse(opts.body);
      assert.equal(body.sha, old);
      data = body.content;
      throw new Error("response lost");
    }
    return Response.json({ type: "file", path: url.split("/contents/")[1].split("?")[0], encoding: "base64", content: data, sha: puts ? hash : old });
  });
  await assert.rejects(archive(env, e), /Wrong archive/);
  privateRepo = true;
  await assert.rejects(archive(env, e), /response lost/);
  assert.equal(await archive(env, e), "duplicate");
  assert.equal(puts, 1);
  assert.equal(atob(data), "original\n" + line(e) + "\n");
  assert.equal((await digest(data)).length, 64);
});

test("five legacy candidates survive rotation, correct seen dates and retain topic-only matches", async t => {
  t.mock.timers.enable({ apis: ["Date"], now });
  const names = ["org/topic", "org/seen", "org/other", "org/missing", "org/renamed"];
  const state = { baseline: now - 600000, pendingMeta: Object.fromEntries(names.map(n => [n, now - 120000])),
    seen: { "https://github.com/org/seen": stamp(now - 120000) } };
  const s = sources["github-trending"], storage = memory();
  let calls = 0;
  t.mock.method(globalThis, "fetch", async url => {
    if (url === s.url) return new Response('<article><h2><a href="/org/new"></a></h2></article>');
    const name = url.slice(url.indexOf("/repos/") + 7);
    calls++;
    if (name === names[3]) return new Response(null, { status: 404 });
    return Response.json({ full_name: name === names[4] ? "org/wrong" : name, topics: name === names[2] ? [] : ["AI"],
      description: "compiler", created_at: stamp(now - 900000) }, { headers: { "x-ratelimit-remaining": "51" } });
  });
  const first = await collect(s, state, now, storage);
  assert.equal(first.items.length, 2);
  assert.equal(first.items[0].appeared, now - 120000);
  assert.equal(first.items[0].published, stamp(now - 900000));
  assert.equal(state.seen["https://github.com/org/seen"], stamp(now - 900000));
  assert.equal(state.appearances[names[1]].status, "corrected");
  const saved = structuredClone(state);
  await collect(s, saved, now + 180000, storage);
  assert.equal(saved.appearances[names[2]].status, "filtered");
  assert.equal(saved.appearances[names[3]].status, 404);
  await collect(s, saved, now + 360000, storage);
  assert.equal(calls, 5);
  assert.deepEqual(Object.keys(saved.pendingMeta), names.slice(3).concat(["org/new"]));
  assert.equal(saved.pendingMeta[names[4]], now - 120000);
});

test("metadata revalidates with ETag, reports sanitized quota and honors capacity reserve", async t => {
  const state = { metadata: { "org/cache": { created_at: stamp(now - 1), description:"AI",
    at: now - 86400001, etag:"cached" } } };
  const s = sources["github-trending"], storage = memory();
  t.mock.timers.enable({ apis: ["Date"], now });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === s.url) return new Response('<article><h2><a href="/org/cache"></a></h2></article>');
    assert.equal(options.headers["If-None-Match"], "cached");
    return new Response(null, { status: 304, headers: { "x-ratelimit-remaining": "6", "x-ratelimit-limit": "60",
      "x-ratelimit-reset": String(now / 1000 + 800), "X-Test": "not-for-logs" } });
  });
  const r = await collect(s, state, now, storage);
  assert.equal(r.items.length, 1);
  assert.equal(r.metrics.rest[0].remaining, 6);
  assert.ok(!JSON.stringify(r.metrics).includes("not-for-logs"));
  assert.equal((await collect(sources["anthropics-repos"], {}, now, storage)).metrics.status, "api-backoff");
  assert.equal(await storage.get("api-retry"), undefined);
});

function signer(sha) {
  return { sha, author: { id: 42 }, commit: { verification: { verified: true, reason: "valid" },
    committer: { date: stamp(now + 2000) } } };
}

test("recovery and rollback can close an unknown as absent without a retry or a false receipt", async t => {
  const { storage, env } = await armed(t);
  t.mock.method(globalThis, "fetch", async () => { throw new Error("lost"); });
  assert.equal(await deliver(storage, env, "q", async () => "blob"), "unknown");
  const attempt = await storage.get("event:q");
  await fence(storage, drain);
  await reconcile(storage, { ...drain, RECONCILE_ID: "q", RECONCILE_SENT_AT: attempt.sent_at, RECONCILE_RESULT: "absent" });
  assert.equal((await storage.get("event:q")).state, "absent");
  assert.equal(await storage.get("unknown:q"), undefined);
  assert.equal(await storage.get("pending:q"), undefined);
});

test("stop survives an oversized snapshot, blocks a preexisting reservation and never modifies the original", async t => {
  const { storage, env } = await armed(t);
  let stopped = false;
  const marker = { stop: async () => { stopped = true; }, isStopped: async () => stopped };
  env.RADAR = { getByName: name => { assert.equal(name, "stopped:1"); return marker; } };
  await storage.put("controller", { revision: "v2", last: now });
  await storage.put("large", "x".repeat(6 * 1024 * 1024));
  await assert.rejects(prepare({ storage }, { ...drain, RADAR: env.RADAR }, now + 3000), /partition/);
  assert.ok(stopped);
  assert.equal((await storage.get("authority")).generation, 1);
  assert.equal(await deliver(storage, env, "q", async () => assert.fail()), "held");
});

test("final refusal cannot retry or be recorded as accepted", async t => {
  const { storage, env } = await armed(t);
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 401 }));
  assert.equal(await deliver(storage, env, "q", async () => "blob"), "error");
  assert.equal(await deliver(storage, env, "q", async () => "blob"), "idle");
  assert.equal((await storage.get("event:q")).http, 401);
});

test("authorization verifies signer and daily contents at one immutable main commit before any POST", async t => {
  const { storage, env } = await armed(t);
  const files = {}, changes = [], commit = "b".repeat(40);
  let wrong = "preflight", writes = 0, sends = 0;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "POST") { sends++; return new Response(null, { status: 204 }); }
    if (url.includes("/commits/")) return Response.json(signer(wrong === "preflight" ? commit : env.RADAR_SIGNER_COMMIT));
    if (url.includes("/commits?")) {
      const history = structuredClone(changes);
      if (wrong === "author") history[0].author.id++;
      if (wrong === "unsigned") history[0].commit.verification.verified = false;
      if (wrong === "duplicate") history.push(history[0]);
      return Response.json(history);
    }
    if (!url.includes("/contents/")) return Response.json({ id: wrong === "repository" ? 9 : 7,
      private:true, full_name:env.RADAR_VAULT_REPOSITORY, default_branch:"main" });
    const path = url.split("/contents/")[1].split("?")[0];
    if (options.method === "PUT") {
      writes++;
      files[path] = { type:"file", path, encoding:"base64", content:JSON.parse(options.body).content, sha:"c".repeat(40) };
      if (path.endsWith(".json")) changes.push(signer(commit));
      return Response.json({ content:files[path], commit:{ sha:commit } });
    }
    if (url.endsWith("?ref=main")) return new Response(null, { status:404 });
    assert.ok(url.endsWith("?ref=" + commit));
    const file = structuredClone(files[path]);
    if (wrong === "blob" && path.endsWith(".md")) file.sha = "d".repeat(40);
    if (wrong === "line" && path.endsWith(".md")) file.content = btoa("different");
    if (wrong === "proof" && path.endsWith(".json")) file.content = btoa("{}");
    return Response.json(file);
  });
  const e = { ...event("q"), revision:"v2" };
  await assert.rejects(authorize(env, e));
  wrong = "repository";
  await assert.rejects(authorize(env, e));
  assert.equal(writes, 0);
  wrong = "blob";
  assert.equal(await deliver(storage, env, "q"), "archive-error");
  assert.equal(sends, 0);
  for (wrong of ["line", "proof", "unsigned", "author", "duplicate"]) await assert.rejects(authorize(env, e));
  wrong = "";
  assert.equal(await authorize(env, e), "c".repeat(40));
  assert.equal(writes, 2);
  assert.equal(e.authorized_commit, commit);
  assert.equal(sends, 0);
});

test("the final imported allowance and the gap are separate from shadow counters", () => {
  const source = { ...sources["github-trending"], daily_cap: 1 };
  const state = { baseline: now - 10000 };
  assert.equal(select(source, [item("old")], state, now).selected.length, 1);
  assert.equal(select(source, [item("gap")], state, now).held[0].id, "gap");
  const owner = { mode:"cloud", generation:1, from:now + 1000 };
  const result = select(source, [{ ...item("later"), appeared: now }, item("first")], state, now + 2000, owner);
  assert.deepEqual(result.selected.map(i => i.id), ["first"]);
  assert.equal(result.held[0].webhook_exclude, "before_cutover");
  assert.equal(select(source, [item("other")], state, now + 2000, owner).held[0].webhook_exclude, "daily_cap");
});

test("retired proof revisions cannot be reopened by reconciliation or trigger fresh sends", async t => {
  const { storage, env } = await armed(t);
  const changed = { ...env, REVISION: { id: "other" }, RECONCILE_ID: "q" };
  await assert.rejects(fence(storage, changed), /Invalid transition/);
  assert.equal(await deliver(storage, changed, "q", async () => assert.fail()), "idle");
  assert.equal((await storage.get("event:q")).state, "held");
});

test("source pressure stays bounded in every rolling hour without overlapping trending", () => {
  for (let start = 0; start < 36; start++) {
    const ticks = Array.from({ length: 60 }, (_, i) => groups((start + i) * 60000).flat());
    assert.equal(ticks.filter(t => t.includes("nobsai")).length, 15);
    assert.ok(ticks.filter(t => t.includes("anthropics-repos")).length <= 14);
    assert.ok(!ticks.some(t => t.includes("anthropics-repos") && t.includes("github-trending")));
  }
});

test("No BS AI honors HTTP date and revalidates the same feed after cooldown", async t => {
  const state = { etag: "original", count: 1 };
  const until = Math.ceil(Date.now() / 1000) * 1000 + 900000;
  let calls = 0;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, "https://www.nobsai.news/feed");
    assert.equal(options.headers["If-None-Match"], "original");
    return ++calls === 1 ? new Response(null, { status: 429, headers: {
      "Retry-After": new Date(until).toUTCString() } }) : new Response(null, { status: 304 });
  });
  const read = at => collect(sources.nobsai, state, at);
  assert.equal((await read(Date.now())).metrics.http, 429);
  assert.equal((await read(until - 1)).metrics.status, "backoff");
  const result = await read(until);
  assert.equal(result.metrics.status, "unchanged");
  assert.equal(result.items, undefined);
  assert.equal(calls, 2);
});

test("REST denial defers all consumers through the later explicit reset", async t => {
  const storage = memory(), reset = Math.ceil(Date.now() / 1000) + 900;
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 429,
    headers: { "Retry-After": "90", "x-ratelimit-reset": String(reset) } }));
  await collect(sources["anthropics-repos"], {}, Date.now(), storage);
  assert.ok(await storage.get("api-retry") >= reset * 1000);
});

test("cooldown recovery retains publication time and excludes stale and repeated IDs", () => {
  for (const key of ["anthropics-repos", "nobsai"]) {
    const state = { baseline: now - 86400000 };
    const published = stamp(now - 240000);
    const rows = [{ ...item("latest"), published }, { ...item("older"), published: stamp(now - 90000000) }];
    const read = () => select(sources[key], rows, state, now, { mode: "cloud", generation: 1, from: now - 3600000 });
    assert.deepEqual(read().selected.map(i => [i.id, i.published]), [["latest", published]]);
    assert.deepEqual(read().selected, []);
  }
});
