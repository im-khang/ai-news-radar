import { clean, local, placeholder, registry, sources, stamp, video } from "./sources.mjs";
import { collect, resolveLinks } from "./collect.mjs";
import { releases } from "./radar.mjs";

const day = 86400000;
export const digest = async value => Array.from(new Uint8Array(await crypto.subtle.digest(
  "SHA-256", new TextEncoder().encode(value))), n => n.toString(16).padStart(2, "0")).join("");

export function fresh(s, item, now) {
  if (s.freshness === "none") return true;
  if (s.freshness === "date") return [local(now), local(now - day)].some(date => date.startsWith(item.published.slice(0, 10)));
  return Date.parse(item.published) >= now - day;
}

export function select(s, items, state, now, owner = { mode: "shadow", generation: 0 }) {
  const guarded = s.page_guard || s.first_seen;
  const count = items.length, today = local(now).slice(0, 10);
  if (guarded && state.previous >= 2 && count < Math.max(2, Math.floor(state.previous / 2)) && (state.drops ?? 0) < registry.drop) {
    state.drops = (state.drops ?? 0) + 1;
    state.etag = state.modified = null;
    return { selected: [], stats: { status: "held" } };
  }
  state.previous = count;
  state.drops = 0;
  const baseline = !state.baseline;
  state.baseline ||= now;
  state.seen ??= {};
  const unseen = items.filter(item => !Object.hasOwn(state.seen, item.id) && !Object.hasOwn(registry.seen[s.key], item.id));
  for (const item of unseen) {
    if (s.first_seen && !item.published) {
      item.published = stamp(now);
      item.first_seen = true;
    }
    Object.defineProperty(state.seen, item.id, { value: item.published, enumerable: true, configurable: true });
  }
  if (baseline) return { selected: [], stats: { status: "baseline", initialized: unseen.length } };
  const eligible = unseen.filter(item => item.webhook_exclude !== "baseline" && fresh(s, item, now));
  if (guarded) {
    const flood = count >= 3 && unseen.length >= 3 && unseen.length * 5 >= count * 4;
    const undated = eligible.filter(item => item.first_seen);
    for (const item of flood ? eligible : undated.length > registry.flood ? undated : []) item.webhook_exclude ||= "flood_guard";
  }
  let selected = eligible, held = [];
  if (s.daily_cap) {
    // The final main import, not an observation count, seeds a new writer.
    // Pre-activation discoveries remain visible to the handoff comparison.
    const active = owner.mode === "cloud" && now >= owner.from;
    const scope = (active ? "cloud:" : "shadow:") + owner.generation;
    const imported = registry.daily[s.key];
    const used = state.daily?.date === today && state.daily.scope === scope ? state.daily.count
      : imported?.date === today ? imported.count : 0;
    const current = eligible.filter(i => !active || (i.appeared ?? now) >= owner.from);
    selected = current.slice(0, Math.max(0, s.daily_cap - used));
    held = eligible.filter(i => !selected.includes(i)).map(i => ({ ...i,
      webhook_exclude: current.includes(i) ? "daily_cap" : "before_cutover" }));
    state.daily = { date: today, scope, count: used + selected.length };
  }
  return { selected, held, stats: { known: count - unseen.length, stale: unseen.length - eligible.length,
    capped: held.filter(i => i.webhook_exclude === "daily_cap").length, fresh: selected.length } };
}

export function signatures(item) {
  const u = new URL(item.url);
  const pairs = [...u.searchParams].filter(([k]) => !/^(utm_|fbclid$|gclid$|mc_cid$|mc_eid$)/i.test(k));
  pairs.sort(([a, b], [c, d]) => a < c ? -1 : a > c ? 1 : b < d ? -1 : b > d ? 1 : 0);
  const query = new URLSearchParams(pairs).toString().replaceAll("%7E", "~").replaceAll("*", "%2A");
  const path = u.pathname.replace(/\/+$/, "") || "/";
  const url = u.protocol + "//" + u.host.toLowerCase().replace(/^www\./, "") + path + (query ? "?" + query : "");
  const out = ["u:" + url];
  const title = clean(item.title).toLowerCase().replace(/[^\p{L}\p{N}_]+/gu, " ").trim();
  if ([...title].length >= 30 && title.split(" ").length >= 5) out.push("t:" + title);
  return out;
}

export function line(event) {
  const s = sources[event.source], i = event.item;
  return "- " + local(event.detected).slice(11, 16) + " +07 | " + s.name + " | " + clean(i.title) +
    " | " + i.url.replaceAll(" ", "%20") + " | published " + i.published + " | kind " + s.kind +
    (i.has_video ? " | has_video: true" : "");
}

export function classify(events, history, now) {
  const priority = e => sources[e.source].ai_tldr ? 2 : sources[e.source].story_dedupe ? 1 : 0;
  const seen = new Set();
  for (const records of [registry.stories, history]) {
    for (const [key, when] of Object.entries(records)) {
      if (Date.parse(when) >= now - registry.window * 60000) seen.add(key);
    }
  }
  const sorted = [...events].sort((a, b) => priority(a) - priority(b));
  for (const e of sorted) {
    const s = sources[e.source];
    e.exclude = e.item.webhook_exclude || (s.kind === "roundup" ? "roundup" : "");
    if (e.exclude) continue;
    const keys = signatures(e.item);
    if (priority(e) && keys.some(k => seen.has(k))) e.exclude = "duplicate";
    else keys.forEach(k => seen.add(k));
  }
  return events;
}

async function makeEvent(s, item, detected, event_id, generation) {
  const url = new URL(item.url);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      /[\r\n|]/.test(item.url) || item.url.length > 4096 || item.title.length > 4096) throw new Error("Invalid record");
  const id = event_id ?? "radar:" + await digest(JSON.stringify([s.key, item.id]));
  return { source: s.key, item, event_id: id, detected, generation };
}

// An item's seen marker and durable inbox entry commit in the same transaction.
// A page or adapter failure must never advance a validator past unseen data.
async function commit(storage, key, state, events) {
  if (!events.length) {
    if (key) await storage.put(key, state);
    return;
  }
  const accepted = await storage.transaction(async tx => {
    const ids = [];
    for (const e of events) {
      const name = "event:" + e.event_id;
      if (await tx.get(name)) continue;
      await tx.put(name, e);
      await tx.put("pending:" + e.event_id, true);
      ids.push(e.event_id);
    }
    if (key) await tx.put(key, state);
    return ids;
  });
  await storage.sync();
  const persisted_at = new Date().toISOString();
  for (const e of events) {
    if (!accepted.includes(e.event_id)) continue;
    await storage.transaction(async tx => {
      const name = "event:" + e.event_id;
      const current = await tx.get(name);
      if (current && !current.persisted_at) await tx.put(name, { ...current, persisted_at });
    });
    console.log(JSON.stringify({ source: e.source, event_id: e.event_id, source_at: e.item.published,
      detected_at: new Date(e.detected).toISOString(), persisted_at, generation: e.generation }));
  }
}

export async function scan(storage, key, scheduled, generation, env) {
  const s = sources[key], name = "feed:" + key;
  const state = await storage.get(name) ?? {};
  if (state.last >= scheduled) return { status: "replay" };
  const before = JSON.stringify(state);
  const { items, detected, metrics } = await collect(s, state, Date.now(), storage, env);
  let events = [];
  if (items) {
    const owner = { generation, mode: env?.AUTHORITY, from: Date.parse(env?.ACTIVATE_AT_UTC) };
    const { selected, held = [], stats } = select(s, items, state, detected, owner);
    Object.assign(metrics, stats);
    if (s.resolve_links) await resolveLinks(selected, metrics);
    events = await Promise.all([...selected, ...held].map(item => makeEvent(s, item, item.appeared ?? detected, null, generation)));
  }
  if (JSON.stringify(state) !== before || events.length) {
    state.last = scheduled;
    await commit(storage, name, state, events);
    metrics.writes = 1 + events.length * 3;
  }
  return metrics;
}

export async function captureRelease(storage, key, { event, data, eligible }, generation) {
  const id = "tag:github.com,2008:Repository/" + releases[key].id + "/" + event.tag;
  if (Object.hasOwn(registry.seen[key], id)) return;
  const title = clean(data.name || event.tag);
  const item = { id, url: data.html_url, title, published: event.published_at };
  if (video([title, item.url, data.body].join(" "))) item.has_video = true;
  if (!eligible || placeholder(title, item.url, data.body)) item.webhook_exclude = "ineligible_release";
  const e = await makeEvent(sources[key], item, Date.parse(event.detected_at), event.event_id, generation);
  await commit(storage, null, null, [e]);
}
