import { SaxesParser } from "saxes";
import { decodeHTML } from "entities";
import registry from "./.wrangler/registry.json" with { type: "json" };
import { pages } from "./pages.mjs";

export { registry };
export const sources = Object.fromEntries(registry.sources.map(s => [s.key, s]));
export const ai = new RegExp("(?<![a-z0-9])(?:" + registry.keywords.map(k =>
  k.replace(/[.*+?^$()|[\]\\]/g, "\\$&")).join("|") + ")(?![a-z0-9])", "i");
export const clean = str => decodeHTML((str ?? "").replace(/<[^>]+>/g, " ")).replace(/\s+/g, " ").trim().replaceAll("|", "/");
export const local = ms => new Date(ms + 7 * 3600000).toISOString();
export const stamp = ms => new Date(ms).toISOString().slice(0, 19) + "Z";

export function parseTime(raw) {
  const text = (raw ?? "").trim().replace(/\s+/g, " ");
  if (!/\d{4}/.test(text)) return null;
  const iso = /^\d{4}-\d\d-\d\d/.test(text);
  const time = Date.parse(iso ? (/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(text) ? text + "Z" : text)
    : /(?:[+-]\d\d:?\d\d|[A-Z]{2,5})$/i.test(text) ? text : text + " UTC");
  if (!Number.isFinite(time)) return null;
  const day = /^(\d{4}-\d\d-\d\d)/.exec(text)?.[1];
  if (day && (!Number.isFinite(Date.parse(day)) || stamp(Date.parse(day)).slice(0, 10) !== day)) return null;
  return stamp(time);
}

export function video(value) {
  return /<video\b|\bog:video\b|\btwitter:player\b/i.test(value) ||
    /(?<![a-z0-9])https?:\/\/[^\s"'<>|?#]+\.(mp4|webm|mov|m4v)(?=[?#\s"'<>|)\],;]|$)/i.test(value) ||
    /(?<![a-z0-9])(?:https?:)?\/\/(?:www\.|m\.)?(?:youtube\.com\/(?:watch\?(?:[^\s"'<>]*?&)?(?:amp;)?v=|shorts\/|embed\/|live\/)|youtu\.be\/|youtube-nocookie\.com\/embed\/)[a-z0-9_-]{11}(?![a-z0-9_-])/i.test(value) ||
    /(?<![a-z0-9])(?:https?:)?\/\/(?:(?:www\.)?vimeo\.com\/(?:video\/)?|player\.vimeo\.com\/video\/)\d{5,12}(?!\d)/i.test(value);
}

export function placeholder(title, url, notes) {
  const version = /(?<![a-z0-9])v?\d+\.\d+(?:\.\d+)?(?:[-._]?(alpha|beta|rc|pre|preview|nightly|canary|dev|next|snapshot|experimental)\d*(?:[-._][a-z0-9]+)*)?/gi;
  const tag = decodeURIComponent(url.split("/releases/tag/")[1] ?? "");
  const norm = t => t.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const choices = new Set(["", "release", "no release notes", "no release notes provided", "no notes", "none",
    "na", "n a", "tbd", "placeholder", "automated release", "empty", "todo"]);
  let prerelease = false;
  for (const text of [title, tag, tag.replace(/^(rust-|cli-rs-|proto-|process-daemon-)/i, "")]) {
    choices.add(norm(text));
    for (const match of text.matchAll(version)) {
      if (match[1]) prerelease = true;
      choices.add(norm(match[0]));
      choices.add(norm(match[0].replace(/^v/i, "")));
    }
  }
  const note = norm(clean(notes));
  return prerelease && (choices.has(note) || choices.has(note.replace(/^release /, "")));
}

function entry(s, fields, hasVideo) {
  const field = name => fields.find(f => f.name === name)?.value.trim() ?? "";
  if (s.parser === "sitemap") {
    const url = field("loc");
    const published = parseTime(field("lastmod"));
    if (!url || !published || (s.include?.length && !s.include.some(k => url.includes(k))) ||
        s.exclude?.some(k => url.includes(k))) return;
    const path = new URL(url).pathname.replace(/\/+$/, "");
    const slug = decodeURIComponent(path.split("/").pop() || url)
      .replace(/^\d{4}-\d\d-\d\d-/, "").replace(/[-_]+/g, " ").trim();
    return { id: url, title: slug ? slug[0].toUpperCase() + slug.slice(1) : url, url, published };
  }
  const title = clean(field("title"));
  let link;
  for (const f of fields) {
    if (f.name !== "link") continue;
    link = f.attrs.href && (f.attrs.rel || "alternate").toLowerCase() === "alternate"
      ? f.attrs.href.trim() : f.value.trim();
    if (link) break;
  }
  link ||= [field("guid"), field("id")].find(v => v.startsWith("http"));
  if (!link || !title) return;
  const url = new URL(link, s.url).href;
  const id = clean((fields.some(f => f.name === "guid") ? field("guid") : field("id")) || url);
  const order = s.prefer_updated ? ["updated", "published", "pubdate", "date"] : ["pubdate", "published", "updated", "date"];
  const published = parseTime(order.map(field).find(Boolean)) ?? stamp(0);
  const raw = ["description", "summary", "encoded", "content"].map(field).find(v => clean(v)) ?? "";
  const item = { id, title, url, published };
  if (s.ai_filter && !ai.test(title + " " + clean(raw))) item.filtered = true;
  if (hasVideo || video(title + " " + url + " " + raw)) item.has_video = true;
  if ((s.release_feed || s.url.endsWith("/releases.atom")) && placeholder(title, url, clean(raw))) {
    item.webhook_exclude = "empty_prerelease";
  }
  return item;
}

function parseXML(s, xml) {
  const items = [], seen = new Set();
  const parser = new SaxesParser();
  const names = s.parser === "sitemap" ? ["url"] : ["entry", "item"];
  let fields, level = 0, hasVideo;
  const localName = key => key.split(":").pop().toLowerCase();
  parser.on("doctype", value => { if (value.includes("[")) throw new Error("Unsupported DTD"); });
  parser.on("opentag", node => {
    const name = localName(node.name);
    if (!fields && names.includes(name)) {
      fields = [];
      hasVideo = false;
    }
    if (!fields) return;
    const attrs = Object.fromEntries(Object.entries(node.attributes).map(([k, v]) => [localName(k), v]));
    const medium = attrs.medium?.trim().toLowerCase(), type = attrs.type?.trim().toLowerCase();
    hasVideo ||= name === "video" || medium === "video" || type?.startsWith("video/") ||
      (medium !== "audio" && !type?.startsWith("audio/") && (video(attrs.url) || video(attrs.href)));
    if (++level === 2) fields.push({ name, attrs, value: "" });
  });
  const add = value => { if (level >= 2) fields.at(-1).value += value; };
  parser.on("text", add);
  parser.on("cdata", add);
  parser.on("closetag", () => {
    if (!fields || --level) return;
    const item = entry(s, fields, hasVideo);
    fields = undefined;
    if (!item?.id || seen.has(item.id)) return;
    seen.add(item.id);
    if (!item.filtered) items.push(item);
  });
  parser.write(xml).close();
  if (!s.newest_n) return items;
  return items.sort((a, b) => b.published.localeCompare(a.published)).slice(0, s.newest_n);
}

export function parseSource(s, text, now = Date.now(), metadata = {}) {
  if (["sitemap", "feed"].includes(s.parser)) return parseXML(s, text);
  const items = [], seen = new Set();
  const add = (url, title, published, clip) => {
    if (!url || !title || !published || seen.has(url)) return;
    const item = { id: url, title, published, url };
    if (clip && video(clip)) item.has_video = true;
    items.push(item);
    seen.add(url);
  };
  if (s.parser.startsWith("hf_") || s.parser === "github_org_repos") {
    const data = JSON.parse(text);
    if (!Array.isArray(data)) throw new Error("Expected records");
    if (s.parser === "hf_papers") {
      for (const row of data) {
        const p = row.paper ?? {};
        if (p.id) add("https://huggingface.co/papers/" + p.id.trim(), clean(row.title || p.title), parseTime(p.publishedAt || row.publishedAt));
      }
    } else if (s.parser === "github_org_repos") {
      for (const row of data) {
        if (!row?.html_url) continue;
        const desc = clean(row.description);
        add(row.html_url.trim(), clean((row.full_name || row.name || row.html_url) + (desc ? ": " + desc : "")), parseTime(row.created_at));
      }
    } else {
      const base = "https://huggingface.co/" + (s.parser === "hf_spaces" ? "spaces/" : "");
      const ranked = data.filter(r => r.id).sort((a, b) => (b.trendingScore || 0) - (a.trendingScore || 0));
      for (const row of ranked.slice(0, s.top_n ?? 10)) add(base + row.id.trim(), clean(row.id), parseTime(row.createdAt));
    }
  } else pages(s, text, now, metadata, add);
  return items;
}
