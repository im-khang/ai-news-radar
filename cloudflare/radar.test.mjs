import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { api, feeds, atomTags, verifiedRelease } from "./github.mjs";
import { runTick } from "./radar.mjs";
import { record, sendPending } from "./receipt.mjs";

// The transport is intercepted before each scenario. No test has a live sink.
const { repo, id } = feeds.opencode;
const tag = "v2.7.0";
const published_at = "2026-12-29T08:51:22Z";
const published = Date.parse(published_at);
const clock = published + 10000;
const iso = ms => new Date(ms).toISOString();
const release = {
  id: 502104740, tag_name: tag, draft: false, prerelease: false, published_at,
  html_url: "https://github.com/" + repo + "/releases/tag/" + tag,
  url: api + repo + "/releases/502104740",
};
const event = verifiedRelease(feeds.opencode, tag, release, iso(clock), 0, clock).event;
const window = {
  RECEIPT_FROM_UTC: iso(published - 60000), RECEIPT_UNTIL_UTC: iso(clock + 600000),
  ORCA_RECEIPT_URL: "https://receipt.invalid/measurement",
};
const xml = (...tags) => "<feed>" + tags.map(t =>
  "<entry><id>tag:github.com,2008:Repository/" + id + "/" + t + "</id></entry>").join("") + "</feed>";

function scenarioStorage() {
  const data = new Map();
  let lock = Promise.resolve();
  const storage = {
    async get(key) {
      if (Array.isArray(key)) return new Map(key.filter(k => data.has(k)).map(k => [k, data.get(k)]));
      return structuredClone(data.get(key));
    },
    async put(k, v) { data.set(k, structuredClone(v)); },
    async sync() {},
    transaction(fn) { lock = lock.then(() => fn(storage)); return lock; },
  };
  return storage;
}

function scenario(t, handler) {
  const storage = scenarioStorage();
  const requests = [], logs = [];
  t.mock.timers.enable({ apis: ["Date"], now: clock });
  t.mock.method(console, "log", line => logs.push(line));
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push({ url, options });
    return handler(url, options, storage);
  });
  return {
    storage, requests, logs,
    tick(key, env = window, offset = 0) {
      t.mock.timers.setTime(clock + offset);
      return runTick(key, Date.now(), storage, env);
    },
  };
}

test("all five repositories match the unchanged broad registry and known Atom IDs", () => {
  const registry = JSON.parse(execFileSync("python3", ["-B", "-c",
    "import json, radar; print(json.dumps({s['key']:s['url'] for s in radar.SOURCES}))",
  ], { cwd: new URL("../", import.meta.url) }));
  assert.equal(Object.keys(registry).length, 75);
  const state = JSON.parse(readFileSync(new URL("../state/seen.json", import.meta.url)));
  assert.equal(Object.keys(feeds).length, 5);
  for (const [key, feed] of Object.entries(feeds)) {
    assert.equal(registry[key].replace("sst/opencode", "anomalyco/opencode"),
      "https://github.com/" + feed.repo + "/releases.atom");
    assert.ok(Object.keys(state.sources[key].seen).some(k => k.startsWith("tag:github.com,2008:Repository/" + feed.id + "/")));
  }
});

test("Atom IDs preserve case, reject wrong repositories and never follow supplied links", () => {
  assert.deepEqual(atomTags(feeds.opencode, xml("vA", "va", "va", "x/../../y")), ["vA", "va"]);
  assert.throws(() => atomTags(feeds.codex, xml(tag)));
  assert.throws(() => atomTags(feeds.opencode, xml(tag).slice(0, -1)));
  assert.throws(() => atomTags(feeds.opencode, "<feed></feed>"));
  const sample = readFileSync(new URL("../test_samples/codex_releases.atom", import.meta.url), "utf8");
  assert.equal(atomTags(feeds.codex, sample).length, 3);
});

test("REST identity, publication time, draft, freshness and placeholder guards", () => {
  const verify = (overrides, now = clock) => verifiedRelease(feeds.opencode, tag,
    { ...release, ...overrides }, iso(clock), 0, now);
  assert.equal(verify({}).eligible, true);
  assert.equal(verify({}, published + 86400001).eligible, false);
  assert.equal(verify({ prerelease: true, body: "Release v2.7.0" }).eligible, false);
  assert.equal(verify({ prerelease: true, body: "Fixed a crash in the parser" }).eligible, true);
  for (const change of [{ draft: true }, { published_at: "2026-02-31T00:00:00Z" },
    { published_at: null }, { published_at: iso(clock + 1) }, { id: 0 }, { tag_name: "V2.7.0" },
    { url: api + "other/repo/releases/502104740" }, { html_url: "https://example.invalid" }]) {
    assert.throws(() => verify(change));
  }
});

test("baseline is silent, a new release persists before send and never repeats", async t => {
  let feed = xml("v2.6.7");
  let claimed;
  const { tick, requests, logs, storage } = scenario(t, async (url, options, db) => {
    if (url.endsWith(".atom")) return new Response(feed);
    if (url.startsWith(api)) return Response.json(release);
    claimed = await db.get("receipt");
    return new Response(null, { status: 202 });
  });
  assert.equal(await tick("opencode", window, -60000), "baseline");
  assert.equal(requests.length, 1);
  feed = xml("v2.6.7", tag, tag);
  assert.equal(await tick("opencode"), "checked,sent");
  assert.equal(claimed.state, "unknown");
  assert.deepEqual(await storage.get(event.event_id), event);
  assert.equal(await storage.get("tag:" + repo + ":" + tag), event.event_id);
  assert.equal((await storage.get("receipt")).state, "sent");
  assert.equal(requests[2].url, api + repo + "/releases/tags/" + tag);
  assert.equal(requests[3].url, window.ORCA_RECEIPT_URL);
  assert.equal(requests[3].options.redirect, "manual");
  assert.deepEqual(JSON.parse(requests[3].options.body), { ...event, sent_at: iso(clock) });
  assert.equal(JSON.parse(logs[0]).persisted_at, iso(clock));
  assert.equal(await tick("opencode"), "replay");
  assert.equal(await tick("opencode", window, 60000), "checked");
  assert.equal(requests.filter(r => r.options.method === "POST").length, 1);
  assert.ok(!logs.join("").includes("receipt.invalid"));
});

test("a timeout on first feed fetch postpones the baseline without releasing history", async t => {
  let down = true;
  const { tick, requests } = scenario(t, () => {
    if (down) throw new DOMException("timeout", "TimeoutError");
    return new Response(xml(tag));
  });
  assert.equal(await tick("opencode"), "feed-error");
  down = false;
  assert.equal(await tick("opencode", window, 60000), "baseline");
  assert.equal(requests.length, 2);
});

test("rate-limited candidate survives 304 and feed outage, preserving detection time", async t => {
  let phase = 0;
  const { tick, requests, storage } = scenario(t, (url, init) => {
    if (url.endsWith(".atom")) {
      if (phase === 2) return new Response(null, { status: 304 });
      if (phase === 3) return new Response(null, { status: 503 });
      return new Response(phase === 0 ? xml("v2.6.7") : xml(tag), { headers: { etag: "abc" } });
    }
    if (url.startsWith(api)) return phase === 1
      ? new Response(null, { status: 429, headers: { "retry-after": "120" } }) : Response.json(release);
    return new Response();
  });
  await tick("opencode", window, -60000);
  phase++;
  assert.equal(await tick("opencode"), "checked,rate-limited");
  phase++;
  assert.equal(await tick("opencode", window, 60000), "unchanged");
  assert.equal(requests[3].options.headers["If-None-Match"], "abc");
  phase++;
  assert.equal(await tick("opencode", window, 120000), "feed-http-503,sent");
  assert.equal((await storage.get("receipt")).event.detected_at, iso(clock));
});

test("same release under another tag, duplicate ticks and competing feeds share one claim", async t => {
  const { storage, requests } = scenario(t, () => new Response());
  const other = { ...event, repo: feeds.vllm.repo, event_id: "github:599547518:497182840", release_id: 497182840 };
  const states = await Promise.all([record(storage, window, event, true),
    record(storage, window, { ...event, tag: "V2.7.0" }, true),
    record(storage, window, other, true), sendPending(storage, window)]);
  assert.ok(states.includes("duplicate"));
  assert.ok(states.includes("already-claimed"));
  assert.equal(requests.length, 1);
  assert.equal(await storage.get("tag:" + repo + ":V2.7.0"), event.event_id);
});

test("disabled, expired, stale and unsafe destinations cannot be armed by replay", async t => {
  const { storage, requests } = scenario(t);
  assert.equal(await record(storage, {}, event, true), "observed");
  assert.equal(await record(storage, window, event, true), "duplicate");
  for (const change of [{ RECEIPT_FROM_UTC: iso(clock) }, { RECEIPT_UNTIL_UTC: iso(clock) },
    { ORCA_RECEIPT_URL: "http://receipt.invalid" }, { ORCA_RECEIPT_URL: "" }]) {
    const other = scenarioStorage();
    assert.equal(await record(other, { ...window, ...change }, event, true), "observed");
  }
  assert.equal(requests.length, 0);
});

for (const [code, status] of [[408, "unknown"], [502, "unknown"], [302, "unknown"], [0, "unknown"], [401, "error"]]) {
  test("no blind resend after " + (code || "timeout"), async t => {
    const { requests, storage, logs, tick } = scenario(t, () => {
      if (!code) throw new DOMException(window.ORCA_RECEIPT_URL, "TimeoutError");
      return new Response(null, { status: code });
    });
    assert.equal(await record(storage, window, event, true), status);
    assert.equal(await tick("receipt", window, 120000), "idle");
    assert.equal((await storage.get("receipt")).state, status);
    assert.equal(requests.length, 1);
    assert.ok(!logs.join("").includes("receipt.invalid"));
  });
}

test("explicit refusal honors Retry-After, retries with one ID and stops on 2xx", async t => {
  const { requests, storage, tick } = scenario(t, () => requests.length === 1
    ? new Response(null, { status: 429, headers: { "retry-after": "120" } }) : new Response());
  assert.equal(await record(storage, window, event, true), "pending");
  assert.equal(await tick("receipt", window, 60000), "idle");
  assert.equal(await tick("receipt", window, 120000), "sent");
  assert.equal(await tick("receipt", window, 180000), "idle");
  assert.deepEqual(requests.map(r => r.options.headers["Idempotency-Key"]), [event.event_id, event.event_id]);
});

const enabled = { DISPATCH_ENABLED: "true", GITHUB_ACTIONS_TOKEN: "local-fixture" };
const workflow = api + "im-khang/ai-news-radar/actions/workflows/radar.yml";
function list(url, elapsed = 90000, busy) {
  const status = new URL(url).searchParams.get("status");
  const runs = status ? (status === busy ? [{ status }] : [])
    : [{ id: 52489313553, head_branch: "main", status: "completed", run_started_at: iso(Date.now() - elapsed) }];
  return Response.json({ workflow_runs: runs, total_count: runs.length });
}

test("dispatch requires explicit opt-in, a credential, reliable evidence and a recent tick", async t => {
  const { tick, storage, requests } = scenario(t);
  assert.equal(await tick("dispatch", {}), "disabled");
  assert.equal(await tick("dispatch", { ...enabled, DISPATCH_ENABLED: "1" }), "disabled");
  assert.equal(await tick("dispatch", { DISPATCH_ENABLED: "true" }), "unconfigured");
  assert.equal(await runTick("dispatch", Date.now() - 60000, storage, enabled), "late-tick");
  assert.equal(requests.length, 0);
});

test("only dispatches main at the boundary, holds during listing lag and rejects replay", async t => {
  const { tick, requests } = scenario(t, (url, opts) =>
    opts.method === "POST" ? new Response(null, { status: 204 }) : list(url));
  assert.equal(await tick("dispatch", enabled), "dispatched");
  assert.equal(await tick("dispatch", enabled), "replay");
  assert.equal(await tick("dispatch", enabled, 60000), "cooldown");
  const posts = requests.filter(r => r.options.method === "POST");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, workflow + "/dispatches");
  assert.deepEqual(JSON.parse(posts[0].options.body), { ref: "main" });
  assert.ok(requests.every(r => r.url.startsWith(workflow + "/") && r.options.redirect === "manual"));
});

test("an incomplete run anywhere in the workflow or a recent start blocks dispatch", async t => {
  const blocked = ["waiting", "queued", "pending", "requested", "in_progress", null];
  let current;
  const { tick, requests } = scenario(t, url => list(url, 89999, current));
  for (const [i, status] of blocked.entries()) {
    current = status;
    assert.equal(await tick("dispatch", enabled, i * 60000), status ? "active" : "recent");
  }
  assert.ok(!requests.some(r => r.options.method === "POST"));
});

test("independent release observation finishes while the Actions check is queued or unavailable", async t => {
  let unblock;
  const waiting = new Promise(resolve => { unblock = resolve; });
  let up = true;
  const { storage, requests } = scenario(t, async url => {
    if (url.startsWith(workflow)) {
      await waiting;
      if (!up) throw new Error("Actions unavailable");
      return list(url, 844000, "queued");
    }
    if (url.endsWith(".atom")) return new Response(xml(tag));
    if (url.startsWith(api)) return Response.json(release);
    return new Response();
  });
  await storage.put("cursor:opencode", { baseline: published - 60000, initial: [], queue: [] });
  const queued = runTick("dispatch", clock, storage, enabled);
  assert.equal(await runTick("opencode", clock, storage, { ...enabled, ...window }), "checked,sent");
  unblock();
  assert.equal(await queued, "active");
  up = false;
  t.mock.timers.setTime(clock + 60000);
  assert.equal(await runTick("dispatch", Date.now(), storage, enabled), "github-error");
  assert.ok(requests.filter(r => !r.url.startsWith(workflow)).every(r => !r.options.headers.Authorization));
  assert.ok(!requests.some(r => r.url.endsWith("/dispatches")));
});

test("a lost dispatch response reserves the interval before retrying eligibility", async t => {
  const { tick, requests } = scenario(t, (url, options) => {
    if (options.method === "POST") throw new DOMException("timeout", "TimeoutError");
    return list(url);
  });
  assert.equal(await tick("dispatch", enabled), "dispatch-unknown");
  assert.equal(await tick("dispatch", enabled, 60000), "cooldown");
  assert.equal(await tick("dispatch", enabled, 120000), "awaiting-run");
  assert.equal(requests.filter(r => r.url.endsWith("/dispatches")).length, 1);
});

test("malformed, missing and rate-limited workflow evidence fails closed", async t => {
  let failure = 0;
  const { tick, requests } = scenario(t, () => {
    if (!failure++) return Response.json({ workflow_runs: [] });
    return new Response(null, { status: 403, headers: {
      "x-ratelimit-remaining": "0", "x-ratelimit-reset": String((clock + 3600000) / 1000),
    } });
  });
  assert.equal(await tick("dispatch", enabled), "github-error");
  assert.equal(await tick("dispatch", enabled, 60000), "github-error");
  assert.equal(await tick("dispatch", enabled, 180000), "cooldown");
  assert.equal(requests.length, 2);
});

test("closing a window during retry backoff expires the claim permanently", async t => {
  const { requests, storage, tick } = scenario(t, () =>
    new Response(null, { status: 429, headers: { "retry-after": "120" } }));
  assert.equal(await record(storage, window, event, true), "pending");
  assert.equal(await tick("receipt", {}, 60000), "idle");
  assert.equal((await storage.get("receipt")).state, "expired");
  assert.equal(await tick("receipt", window, 120000), "idle");
  assert.equal(requests.length, 1);
});

test("late Atom entry is checked even after a newer release and no placeholder is sent", async t => {
  const feed = feeds.codex;
  const newest = "rust-v0.181.0-alpha.34";
  const older = "rust-v0.181.0-alpha.33";
  const releases = new Map([
    [newest, [501235896, "2026-12-28T17:39:14Z"]],
    [older, [500468291, "2026-12-28T06:53:21Z"]],
  ]);
  let tags = [newest];
  const { requests, storage } = scenario(t, url => {
    if (url.endsWith(".atom")) return new Response(xml(...tags).replaceAll(String(id), String(feed.id)));
    const name = url.split("/").pop();
    const [releaseId, published] = releases.get(name);
    return Response.json({
      id: releaseId, published_at: published, tag_name: name, draft: false, prerelease: true,
      body: "Release " + name.slice(6), name: name.slice(6),
      html_url: "https://github.com/" + feed.repo + "/releases/tag/" + name,
      url: api + feed.repo + "/releases/" + releaseId,
    });
  });
  const baseline = Date.parse("2026-12-28T06:00:00Z");
  const start = Date.parse("2026-12-28T17:40:00Z");
  await storage.put("cursor:codex", { baseline, initial: [], queue: [] });
  const env = { ...window, RECEIPT_FROM_UTC: iso(baseline), RECEIPT_UNTIL_UTC: iso(start + 3600000) };
  for (const time of [start, start + 60000]) {
    t.mock.timers.setTime(time);
    assert.equal(await runTick("codex", time, storage, env), "checked,excluded");
    tags = [newest, older];
  }
  assert.equal((await storage.get("github:965415649:500468291")).detected_at, iso(start + 60000));
  assert.ok(!requests.some(r => r.options.method === "POST"));
});
