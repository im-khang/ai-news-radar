import { api, backoff, observeAPI, timestamp, deferAPI, publicHeaders, retryAt, headers } from "./github.mjs";
import { sources, parseSource, registry } from "./sources.mjs";
import { primary, trendingMatch, trendingRepos } from "./pages.mjs";
import { releases } from "./radar.mjs";

const ordinary = Object.keys(sources).filter(k => !releases[k]);
// Keep the other GitHub REST consumers on separate ticks. Reserve most of
// the unauthenticated budget for changes on the release feeds.
export function groups(scheduled) {
  const minute = Math.floor(scheduled / 60000);
  const due = ordinary.filter((key, index) => {
    if (key === "github-trending") return minute % 3 === 0;
    // Alternate four and five minutes without sharing a Trending REST tick.
    if (key === "anthropics-repos") return minute % 9 === 1 || minute % 9 === 5;
    if (key === "nobsai") return minute % 4 === 2;
    return minute % 2 === index % 2;
  });
  const batches = [];
  for (let i = 0; i < due.length; i += 4) batches.push(due.slice(i, i + 4));
  return batches;
}

export async function bounded(response, limit) {
  if (Number(response.headers.get("content-length")) > limit) {
    await response.body?.cancel();
    throw new Error("oversize");
  }
  if (!response.body) return "";
  const reader = response.body.getReader(), decoder = new TextDecoder();
  const parts = [];
  let size = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if ((size += value.byteLength) > limit) {
      await reader.cancel();
      throw new Error("oversize");
    }
    parts.push(decoder.decode(value, { stream: true }));
  }
  return parts.join("") + decoder.decode();
}

function allowed(origin, u) {
  const host = origin.hostname.replace(/^www\./, "");
  return u.protocol === "https:" && !u.username && !u.password && !u.port &&
    (u.hostname.replace(/^www\./, "") === host ||
      (host === "x.ai" && u.hostname === "spacexsi.com" && u.pathname === "/news") ||
      (host === "github.blog" && u.hostname === "blog.github.com") ||
      (host === "kimi.ai" && ["www.kimi.com", "kimi.com"].includes(u.hostname)));
}

export async function download(url, state, metrics, limit = 12 * 1024 * 1024, env) {
  const origin = new URL(url);
  let current = origin;
  const signal = AbortSignal.timeout(8000);
  const h = { "User-Agent": headers["User-Agent"], Accept: "application/atom+xml, application/rss+xml, application/xml, text/xml, application/json, text/html;q=0.9, */*;q=0.8" };
  if (state.etag) h["If-None-Match"] = state.etag;
  if (state.modified) h["If-Modified-Since"] = state.modified;
  for (let hop = 0; hop <= 2; hop++) {
    if (!allowed(origin, current)) throw new Error("redirect");
    metrics.requests++;
    const auth = hop === 0 && origin.hostname === "api.github.com" ? publicHeaders(current.href, env) : {};
    const r = await fetch(current.href, { headers: { ...h, ...auth }, signal, redirect: "manual" });
    if (r.status === 200) return { r, text: await bounded(r, limit) };
    await r.body?.cancel();
    if (![301, 302, 303, 307, 308].includes(r.status) || !r.headers.has("location")) return { r };
    metrics.redirects++;
    current = new URL(r.headers.get("location"), current);
  }
  throw new Error("redirect");
}

async function enrich(text, state, metrics, now, storage, env) {
  const page = text === undefined ? new Map(state.ranking) : trendingRepos(text);
  if (!page.size) throw new Error("empty");
  state.ranking = [...page];
  const metadata = state.metadata ??= {};
  const pending = state.pendingMeta ??= {};
  const appearances = state.appearances ??= {};
  const attempts = state.lookups = (state.lookups ?? []).filter(t => now - t < 3600000);
  // Earlier versions stored only the first discovery time in pendingMeta.
  // Retain the original time and description even if the row disappears.
  for (const name of page.keys()) if (!metadata[name]) pending[name] ??= now;
  for (const [name, first] of Object.entries(pending)) {
    appearances[name] ??= { first, original: page.get(name) ?? "", baseline: !state.baseline || first <= state.baseline };
  }
  const due = Object.keys(pending).filter(k => !(appearances[k].next > now));
  const refresh = [...page.keys()].filter(k => metadata[k] && now - metadata[k].at > 86400000);
  const recovered = new Set();
  // At most 12 metadata requests per rolling hour. Retry unresolved rows
  // ahead of revalidation. Do not count anonymous 304s as free.
  for (const name of [...due, ...refresh].slice(0, 2)) {
    const next = Math.max(state.apiRetry ?? 0, await backoff(storage, now, 20));
    if (next > now || attempts.length >= 12) {
      metrics.resume = Math.max(next, attempts.length >= 12 ? attempts[0] + 3600000 : 0);
      break;
    }
    const prior = metadata[name], appearance = appearances[name];
    attempts.push(now);
    try {
      const { r, text: json } = await download(api + name, prior ?? {}, metrics, 512000, env);
      const { remaining } = await observeAPI(storage, r, metrics, env);
      if (r.status === 304 && prior?.etag) {
        prior.at = now;
      } else if (r.status === 404 || r.status === 410) {
        const entry = appearances[name] ??= { first: prior?.first ?? now, original: page.get(name) ?? "" };
        entry.next = now + 86400000;
        entry.status = r.status;
        pending[name] = entry.first;
        delete metadata[name];
      } else if (r.status === 200) {
        const { full_name, description, topics, created_at } = JSON.parse(json);
        if (full_name?.toLowerCase() !== name.toLowerCase() || !Array.isArray(topics) ||
            !(timestamp(created_at) <= now) || (description != null && typeof description !== "string"))
          throw new Error("metadata");
        metadata[name] = { description, topics, created_at, at: now, etag: r.headers.get("etag"),
          first: appearance?.first ?? prior?.first ?? now, original: appearance?.original ?? page.get(name) };
        if (appearance && Object.hasOwn(pending, name)) {
          const id = "https://github.com/" + name;
          const match = trendingMatch(metadata[name], appearance.original);
          const seen = Object.hasOwn(state.seen ?? {}, id);
          if (seen) state.seen[id] = created_at;
          appearances[name] = { first: appearance.first, baseline: appearance.baseline,
            status: match ? seen ? "corrected" : "matched" : "filtered", created_at, checked: now };
          recovered.add(name);
          delete pending[name];
        }
      } else {
        state.apiRetry = retryAt(r, Date.now(), 2);
        if ([403, 429].includes(r.status)) await deferAPI(storage, state.apiRetry);
        break;
      }
      if (remaining === null || remaining <= 30) break;
    } catch {
      metrics.metadataError = true;
      // A malformed row cannot indefinitely block others.
      if (appearance) appearance.next = now + 600000;
      break;
    }
  }
  metrics.unverified = Object.keys(pending).length;
  metrics.trending = Object.entries(appearances).filter(([, a]) => !a.checked || now - a.checked < 3600000)
    .slice(0, 25).map(([name, a]) => ({ name, first: a.first, status: a.status ?? "pending",
      checked: a.checked, created: a.created_at, ranked: page.has(name) }));
  // Old, resolved cache entries may expire without losing the audit record.
  const current = {};
  for (const [name, entry] of Object.entries(metadata)) {
    if (page.has(name) || recovered.has(name)) current[name] = { ...entry, recovered: recovered.has(name) };
    else if (now - entry.at > 86400000) delete metadata[name];
  }
  return current;
}

export async function resolveLinks(items, metrics) {
  const pending = items.slice(0, registry.cap);
  for (let i = 0; i < pending.length; i += 3) {
    await Promise.all(pending.slice(i, i + 3).map(async item => {
      try {
        if (new URL(item.url).origin !== new URL(sources["ai-tldr"].url).origin) throw new Error();
        const { text } = await download(item.url, {}, metrics, 1048576);
        const url = primary(text ?? "", item.url);
        if (item.url === url) throw new Error();
        item.url = url;
      } catch { metrics.unverified++; }
    }));
  }
}

export async function collect(s, state, now, storage, env) {
  const metrics = { requests: 0, redirects: 0, unverified: 0, count: state.count ?? 0 };
  const org = s.parser === "github_org_repos";
  if (org) {
    const next = await backoff(storage, now, 8);
    if (next > now) return { metrics: { ...metrics, status: "api-backoff", next } };
  }
  if (state.next > now) return { metrics: { ...metrics, status: "backoff", next: state.next } };
  let response;
  try {
    const trend = s.parser === "github_trending";
    const validators = trend && !state.ranking ? {} : state;
    const { r, text } = await download(s.url, validators, metrics, undefined, org ? env : undefined);
    response = r;
    metrics.http = r.status;
    if (org) await observeAPI(storage, r, metrics, env);
    if (r.status === 304 && s.parser !== "github_trending" && state.count && (state.etag || state.modified)) {
      state.next = state.failures = 0;
      return { metrics: { ...metrics, status: "unchanged" } };
    }
    if (r.status !== 200 && !(trend && r.status === 304 && state.ranking && (state.etag || state.modified))) throw new Error("http");
    const detected = Date.now();
    const metadata = s.parser === "github_trending" ? await enrich(text, state, metrics, now, storage, env) : {};
    const items = parseSource(s, trend ? new Map(state.ranking) : text, detected, metadata);
    if (s.parser === "github_trending") {
      for (const item of items) {
        const a = state.appearances[item.id.slice("https://github.com/".length)];
        if (a) {
          item.appeared = a.first;
          if (a.baseline) item.webhook_exclude = "baseline";
        }
      }
    } else if (!items.length) throw new Error("empty");
    state.next = state.failures = 0;
    if (r.status === 200) {
      state.etag = r.headers.get("etag");
      state.modified = r.headers.get("last-modified");
    }
    state.count = metrics.count = items.length;
    return { items, detected, metrics: { ...metrics, status: "ok" } };
  } catch (error) {
    state.failures = (state.failures ?? 0) + 1;
    state.next = retryAt(response, Date.now(), state.failures);
    if (org && [403, 429].includes(response?.status)) await deferAPI(storage, state.next);
    const status = ["oversize", "redirect", "empty", "http"].includes(error.message) ? error.message
      : error.name === "TimeoutError" ? "timeout" : response ? "parse" : "network";
    return { metrics: { ...metrics, status, next: state.next } };
  }
}
