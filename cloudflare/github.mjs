// Repository IDs are pinned to the existing Atom feeds. sst/opencode moved.
export const feeds = {
  "claude-code": { repo: "anthropics/claude-code", id: 937253475 },
  codex: { repo: "openai/codex", id: 965415649 },
  opencode: { repo: "anomalyco/opencode", id: 975734319 },
  ollama: { repo: "ollama/ollama", id: 658928958 },
  vllm: { repo: "vllm-project/vllm", id: 599547518 },
};

export const api = "https://api.github.com/repos/";
const agent = "ai-news-radar/1.0 (+https://github.com/im-khang/ai-news-radar)";
export const headers = {
  "User-Agent": agent, Accept: "application/vnd.github+json",
  "X-GitHub-Api-Version": "2026-03-10",
};

// Only for public metadata on a fixed GitHub REST destination. Never send a
// token to Atom, article links, or the target of a redirect.
export function publicHeaders(url, env) {
  const token = env?.GITHUB_PUBLIC_READ_TOKEN;
  if (!token || !/^https:\/\/api\.github\.com\/(?:repos\/[\w.-]+\/[\w.-]+(?:\/releases\/tags\/[^/]+)?|orgs\/anthropics\/repos\?.+)$/.test(url)) {
    return headers;
  }
  return { ...headers, Authorization: "Bearer " + token };
}

export async function deferAPI(storage, next) {
  if (!storage) return;
  await storage.transaction(async tx => {
    const previous = await tx.get("api-retry") ?? 0;
    if (next > previous) await tx.put("api-retry", next);
  });
}

// Never log the URL, body, or the credentials used for an API request.
export async function observeAPI(storage, r, metrics, env) {
  const number = key => {
    const v = r.headers.get(key);
    return /^\d{1,12}$/.test(v) ? Number(v) : null;
  };
  const remaining = number("x-ratelimit-remaining");
  const reset = number("x-ratelimit-reset");
  const retry = number("retry-after");
  const denied = [403, 429].includes(r.status);
  const reason = remaining === 0 ? "exhausted" : denied && retry !== null ? "retry-after" :
    r.status === 403 ? "forbidden-unspecified" : r.status === 429 ? "throttled" : "response";
  const info = { http: r.status, remaining, reset, retry, limit: number("x-ratelimit-limit"),
    reason, credential: !!env?.GITHUB_PUBLIC_READ_TOKEN };
  (metrics.rest ??= []).push(info);
  if (denied || remaining === 0 || retry) await deferAPI(storage, retryAt(r, Date.now(), 1));
  if (storage && remaining !== null && reset) {
    await storage.transaction(async tx => {
      const last = await tx.get("api-budget");
      if (!last || last.reset <= Date.now() / 1000 || remaining <= last.remaining)
        await tx.put("api-budget", { remaining, reset });
    });
  }
  return info;
}

// Releases run first. Hold lower priority lookups when known capacity is low.
export async function backoff(storage, now, reserve) {
  const hard = await storage?.get("api-retry");
  if (hard > now) return hard;
  const budget = await storage?.get("api-budget");
  return budget?.remaining <= reserve && budget.reset * 1000 > now ? budget.reset * 1000 : 0;
}

export function timestamp(value) {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(value)) return NaN;
  const time = Date.parse(value);
  const iso = value.includes(".") ? value : value.slice(0, -1) + ".000Z";
  return Number.isFinite(time) && new Date(time).toISOString() === iso ? time : NaN;
}

export function retryAt(response, now, failures) {
  const retry = response?.headers.get("retry-after");
  const reset = response?.headers.get("x-ratelimit-remaining") === "0" || response?.status === 429
    ? Number(response.headers.get("x-ratelimit-reset")) * 1000 : 0;
  const requested = retry && /^\d+$/.test(retry) ? now + Number(retry) * 1000 : Date.parse(retry);
  return Math.max(now + 60000 * 2 ** Math.min(6, failures - 1), requested || 0, reset || 0);
}

export async function request(url, options = {}, format = "json") {
  const response = await fetch(url, {
    headers, ...options, redirect: "manual", signal: AbortSignal.timeout(5000),
  });
  if (response.status === 200 && format !== "status") {
    const data = format === "json" ? await response.json() : await response.text();
    return { response, data };
  }
  await response.body?.cancel();
  return { response };
}

// Only inspect the GitHub Atom ID shape. Never fetch an entry URL or
// carry free text from Atom into an outbound request.
export function atomTags(feed, xml) {
  if (!xml.trimEnd().endsWith("</feed>")) throw new Error("Incomplete feed");
  const ids = [...xml.matchAll(/<id>tag:github\.com,2008:Repository\/(\d+)\/([^<]+)<\/id>/g)];
  if (!ids.length || ids.length !== xml.split("<entry>").length - 1 ||
      ids.some(m => m[1] !== String(feed.id))) throw new Error("Unexpected feed");
  const tags = ids.map(m => m[2]).filter(t => /^[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}$/.test(t));
  if (!tags.length) throw new Error("Unexpected tags");
  return [...new Set(tags)];
}

export async function readFeed(feed, etag) {
  const h = { "User-Agent": agent, Accept: "application/atom+xml" };
  if (etag) h["If-None-Match"] = etag;
  const { response, data } = await request("https://github.com/" + feed.repo + "/releases.atom", { headers: h }, "text");
  if (response.status === 304 && etag) return { response, tags: [] };
  if (response.status !== 200) return { response };
  return { response, tags: atomTags(feed, data) };
}

function emptyPrerelease(release) {
  const { tag_name: tag, name, body } = release;
  if (!release.prerelease && !/\d+\.\d+(?:\.\d+)?[-._]?(alpha|beta|rc|pre|preview|nightly|canary|dev|next|snapshot|experimental)/i.test(tag + " " + name)) return false;
  const normalize = text => (text ?? "").replace(/<[^>]+>/g, " ").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const note = normalize(body).replace(/^release /, "");
  return ["", "release", "no release notes", "no release notes provided", "no notes", "none", "na", "n a",
    "tbd", "placeholder", "automated release", "empty", "todo", normalize(name), normalize(tag),
    normalize(tag.replace(/^(?:rust-|cli-rs-|proto-|process-daemon-)?v?/i, ""))].includes(note);
}

export function verifiedRelease(feed, tag, data, detected, baseline, now) {
  const published = timestamp(data.published_at);
  const seen = timestamp(detected);
  if (!Number.isSafeInteger(data.id) || data.id <= 0 || data.draft !== false ||
      data.tag_name !== tag || !Number.isFinite(published) || !(published <= seen && seen <= now) ||
      data.html_url !== "https://github.com/" + feed.repo + "/releases/tag/" + tag ||
      data.url !== api + feed.repo + "/releases/" + data.id) throw new Error("Unverified release");
  const event = {
    kind: "radar_release_observation_v1", event_id: "github:" + feed.id + ":" + data.id,
    repo: feed.repo, release_id: data.id, tag, published_at: data.published_at, detected_at: detected,
  };
  const eligible = published >= baseline && now - published <= 86400000 && !emptyPrerelease(data);
  return { event, eligible };
}
