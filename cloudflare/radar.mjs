import { api, deferAPI, observeAPI, feeds, publicHeaders, readFeed, request, retryAt, timestamp, verifiedRelease } from "./github.mjs";
import { dispatch } from "./dispatch.mjs";
import { record, sendPending } from "./receipt.mjs";

export const releases = { ...feeds, "gemini-cli": { repo: "google-gemini/gemini-cli", id: 968197216 } };

function defer(item, response) {
  item.failures = (item.failures ?? 0) + 1;
  item.next = retryAt(response, Date.now(), item.failures);
}

async function poll(storage, feed, state, metrics) {
  if (state.next > Date.now()) return "feed-backoff";
  let result;
  try {
    metrics.requests++;
    result = await readFeed(feed, state.etag);
  } catch {
    defer(state);
    return "feed-error";
  }
  const { response, tags } = result;
  metrics.http = response.status;
  if (!tags) {
    defer(state, response);
    return "feed-http-" + response.status;
  }
  state.failures = 0;
  state.next = 0;
  if (response.status === 304) return "unchanged";
  state.count = tags.length;
  state.etag = response.headers.get("etag");
  const detected = new Date().toISOString();
  if (!state.baseline) {
    state.baseline = Date.now();
    state.initial = tags;
    return "baseline";
  }
  const fresh = tags.filter(tag => !state.initial.includes(tag) && !state.queue.some(item => item.tag === tag));
  if (!fresh.length) return "unchanged";
  const key = "tag:" + feed.repo + ":";
  const known = await storage.get(fresh.map(tag => key + tag));
  for (const tag of fresh) {
    if (!known.has(key + tag)) state.queue.push({ tag, detected });
  }
  return "checked";
}

async function verify(storage, env, feed, state, item, metrics, capture) {
  let response, verified;
  try {
    const url = api + feed.repo + "/releases/tags/" + encodeURIComponent(item.tag);
    metrics.requests++;
    const result = await request(url, { headers: publicHeaders(url, env) });
    response = result.response;
    await observeAPI(storage, response, metrics, env);
    if (response.ok) {
      verified = verifiedRelease(feed, item.tag, result.data, item.detected, state.baseline, Date.now());
      verified.data = result.data;
    }
  } catch {
    // Malformed or temporarily inconsistent upstream data is never forwarded.
  }
  if (!verified) {
    defer(item, response);
    if ([403, 429].includes(response?.status)) {
      await deferAPI(storage, item.next);
      return metrics.rest?.at(-1)?.reason === "forbidden-unspecified" ? "forbidden" : "rate-limited";
    }
    const problem = response?.ok ? "unverified" : "rest-error";
    console.log(JSON.stringify({
      repo: feed.repo, tag: item.tag, detected_at: item.detected,
      state: problem, http: response?.status, retry_at: new Date(item.next).toISOString(),
    }));
    return problem;
  }
  if (capture) await capture(verified);
  const status = await record(storage, env, verified.event, verified.eligible && Object.values(feeds).includes(feed));
  state.queue.splice(state.queue.indexOf(item), 1);
  return status;
}

export async function runTick(key, scheduled, storage, env, metrics = { requests: 0 }, capture) {
  if (!Number.isFinite(scheduled) || scheduled > Date.now() || Date.now() - scheduled >= 60000) return "late-tick";
  if (key === "dispatch" && env.DISPATCH_ENABLED !== "true") return "disabled";
  if (key === "receipt") return sendPending(storage, env);
  const name = "cursor:" + key;
  const state = await storage.get(name) ?? { queue: [] };
  if (scheduled <= state.last) return "replay";
  state.last = scheduled;
  await storage.put(name, state);
  if (key === "dispatch") return dispatch(storage, env);

  const feed = releases[key];
  const status = [await poll(storage, feed, state, metrics)];
  metrics.count = state.count ?? state.initial?.length ?? 0;
  const count = state.queue.length;
  state.queue = state.queue.filter(item => Date.now() - timestamp(item.detected) <= 86400000);
  if (count !== state.queue.length) status.push("expired-" + (count - state.queue.length));
  // Persist discoveries before checking REST. A 304 or feed outage must not
  // lose a candidate that is still waiting on verification.
  await storage.put(name, state);
  const ready = state.queue.filter(item => !(item.next > Date.now())).slice(0, 3);
  for (const item of ready) {
    if (await storage.get("api-retry") > Date.now()) {
      status.push("api-backoff");
      break;
    }
    status.push(await verify(storage, env, feed, state, item, metrics, capture));
    await storage.put(name, state);
  }
  metrics.unverified = state.queue.length;
  return status.join(",");
}
