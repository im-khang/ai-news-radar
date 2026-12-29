import { api, deferAPI, publicHeaders, retryAt, headers } from "./github.mjs";
import { sources, parseSource, registry } from "./sources.mjs";
import { primary, trendingRepos } from "./pages.mjs";
import { releases } from "./radar.mjs";

const ordinary = Object.keys(sources).filter(k => !releases[k]);
// Keep the other GitHub REST consumers on separate ticks. Reserve most of
// the unauthenticated budget for changes on the release feeds.
export function groups(scheduled) {
  const minute = Math.floor(scheduled / 60000);
  const due = ordinary.filter((key, index) => {
    if (key === "github-trending") return minute % 3 === 0;
    if (key === "anthropics-repos") return minute % 3 === 1;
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
  const metadata = state.metadata ?? {};
  const names = [...trendingRepos(text).keys()];
  // Keep unresolved lookups even if a repository leaves the next ranking.
  // Do not manufacture a new ranking appearance when the API recovers.
  const pending = { ...state.pendingMeta };
  for (const name of names) if (!metadata[name]) pending[name] ??= now;
  const wanted = [...new Set([...Object.keys(pending), ...names])];
  const next = {};
  for (const name of wanted) if (metadata[name]) next[name] = metadata[name];
  // Persist successful descriptions and creation times. Never exhaust the
  // anonymous API allowance trying to fill missing metadata in one poll.
  for (const name of wanted.filter(k => !next[k] || now - next[k].at > 86400000).slice(0, 8)) {
    if (state.apiRetry > now || await storage?.get("api-retry") > now) break;
    try {
      const { r, text: json } = await download(api + name, {}, metrics, 512000, env);
      if (r.status === 404 || r.status === 410) {
        // A deleted or newly private repository must not starve the queue.
        delete pending[name];
        metrics.unavailable = (metrics.unavailable ?? 0) + 1;
        continue;
      }
      if (r.status !== 200) {
        state.apiRetry = retryAt(r, now, 2);
        if ([403, 429].includes(r.status)) await deferAPI(storage, state.apiRetry);
        break;
      }
      const { full_name, description, topics, created_at } = JSON.parse(json);
      if (full_name?.toLowerCase() === name.toLowerCase()) next[name] = { description, topics, created_at, at: now };
      // Leave room for the organization lookup and urgent release checks.
      // Without explicit remaining capacity, defer further enrichment.
      if (Number(r.headers.get("x-ratelimit-remaining")) <= 30) break;
    } catch { break; }
  }
  state.metadata = next;
  for (const name of Object.keys(next)) delete pending[name];
  state.pendingMeta = pending;
  metrics.unverified = Object.keys(pending).length + (metrics.unavailable ?? 0);
  return next;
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
    const next = await storage?.get("api-retry");
    if (next > now) return { metrics: { ...metrics, status: "api-backoff", next } };
  }
  if (state.next > now) return { metrics: { ...metrics, status: "backoff", next: state.next } };
  let response;
  try {
    const { r, text } = await download(s.url, state, metrics, undefined, org ? env : undefined);
    response = r;
    metrics.http = r.status;
    if (r.status === 304 && state.count && (state.etag || state.modified)) {
      state.next = state.failures = 0;
      return { metrics: { ...metrics, status: "unchanged" } };
    }
    if (r.status !== 200) throw new Error("http");
    const detected = Date.now();
    const metadata = s.parser === "github_trending" ? await enrich(text, state, metrics, now, storage, env) : {};
    const items = parseSource(s, text, detected, metadata);
    if (!items.length) throw new Error("empty");
    state.next = state.failures = 0;
    state.etag = metrics.unverified ? null : r.headers.get("etag");
    state.modified = metrics.unverified ? null : r.headers.get("last-modified");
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
