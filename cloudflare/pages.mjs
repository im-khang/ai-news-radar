import { decodeHTML } from "entities";
import { ai, clean, local, parseTime } from "./sources.mjs";

function monthDay(value, now) {
  const date = clean(value);
  if (!/^[A-Z][a-z]{2}\.?\s+\d{1,2}$/.test(date)) return parseTime(date);
  const year = Number(local(now).slice(0, 4));
  const result = parseTime(date + " " + year);
  return result && result.slice(0, 10) > local(now + 86400000).slice(0, 10)
    ? parseTime(date + " " + (year - 1)) : result;
}

function changelog(text, add) {
  const result = [], counts = new Map();
  const months = [...text.matchAll(/<h3[^>]*ChangelogSectionTitle[^>]*>\s*[A-Za-z]+,\s*(\d{4})\s*<\/h3>/g)];
  const entries = /<div class="grid grid-cols-\[3rem_1fr\] items-start gap-x-4 gap-y-2">(.*?)(?=<div class="mt-5"><div class="grid grid-cols-\[3rem_1fr\]|<div class="mb-12">|<footer|<\/main>|$)/gs;
  for (const m of [...text.matchAll(entries)].reverse()) {
    const year = months.findLast(h => h.index < m.index)?.[1];
    const all = [...m[1].matchAll(/<div class="[^"]*_Badge_[^"]*"[^>]*>(.*?)<\/div>/gs)].map(b => clean(b[1])).filter(Boolean);
    const date = clean(m[1].match(/_Badge_[^>]*data-variant="outline"[^>]*>([^<]+)<\/div>/)?.[1]) ||
      all.find(v => /^[A-Z][a-z]{2} \d{1,2}$/.test(v));
    const published = date && year && parseTime(date + " " + year);
    if (!published) continue;
    const badges = all.filter(b => b !== date);
    const prefix = badges.join(" / ");
    const content = clean(m[1].match(/<div class="[^"]*_MarkdownContent_[^"]*"[^>]*>(.*)/s)?.[1]) || prefix;
    let title = prefix ? prefix + ": " + content : content;
    if ([...title].length > 180) title = [...title].slice(0, 177).join("").trimEnd() + "...";
    const key = JSON.stringify([published, badges]);
    const ordinal = counts.get(key) ?? 0;
    counts.set(key, ordinal + 1);
    const slug = badges.join("-").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
    const url = "https://developers.openai.com/api/docs/changelog#" + published.slice(0, 10) + (slug ? "-" + slug : "") + "-" + ordinal;
    result.push([url, title, published]);
  }
  for (const row of result.reverse()) add(...row);
}

export function primary(text, base) {
  const section = text.match(/<ul[^>]*class="[^"]*\brls-links\b[^"]*"[^>]*>(.*?)<\/ul>/is) ??
    text.match(/<section[^>]*class="[^"]*\brls-sources\b[^"]*"[^>]*>(.*?)<\/section>/is);
  for (const [, href] of (section?.[1] ?? "").matchAll(/<a\b[^>]*href="([^"]+)"/gis)) {
    if (href.trim().startsWith("#")) continue;
    const u = new URL(decodeHTML(href), base);
    if (["https:", "http:"].includes(u.protocol) && !u.hostname.endsWith("ai-tldr.dev") &&
        !u.username && !u.password) return u.href;
  }
  return base;
}

export function trendingRepos(text) {
  const repos = new Map();
  for (const [part] of text.matchAll(/<article\b.*?<\/article>/gis)) {
    const name = part.match(/<h2\b[^>]*>.*?<a\b[^>]*href="\/([\w.-]+\/[\w.-]+)"/is)?.[1];
    if (name && !repos.has(name) && !name.split("/").some(k => /^\.+$/.test(k))) {
      repos.set(name, clean(part.match(/<p\b[^>]*class="[^"]*col-9[^"]*"[^>]*>(.*?)<\/p>/is)?.[1]));
    }
  }
  return repos;
}

export function trendingMatch(info, desc) {
  const description = clean(info.description || desc);
  return ai.test([description, ...info.topics ?? []].join(" "));
}

export function pages(s, text, now, metadata, add) {
  if (s.parser === "devopenai_changelog") return changelog(text, add);
  if (s.parser === "github_trending") {
    // Only classify a confirmed repository. Include delayed metadata even
    // when the corresponding row is no longer on the page.
    const candidates = text instanceof Map ? text : trendingRepos(text);
    for (const [name, info] of Object.entries(metadata)) {
      if (info.recovered && !candidates.has(name)) candidates.set(name, info.original);
    }
    for (const [name, desc] of candidates) {
      const info = metadata[name];
      if (!info || !trendingMatch(info, desc)) continue;
      const description = clean(info.description || desc);
      add("https://github.com/" + name, clean(name + (description ? ": " + description : "")),
        parseTime(info.created_at));
    }
  } else if (s.parser === "anthropic") {
    for (const [part] of text.matchAll(/<article\b.*?<\/article>/gis)) {
      const title = clean(part.match(/<h([23])\b[^>]*>(.*?)<\/h\1>/is)?.[2]);
      const date = clean(part.match(/<time\b[^>]*>(.*?)<\/time>/is)?.[1]);
      for (const [, href, inner] of part.matchAll(/<a\b[^>]*href="([^"]+)"[^>]*>(.*?)<\/a>/gis)) {
        if (/^(#|\/search)/.test(href) || !clean(inner).toLowerCase().includes(title.toLowerCase())) continue;
        add(new URL(href, s.url).href, title, parseTime(date), part);
        break;
      }
    }
  } else if (s.parser === "xai") {
    for (const [part] of text.matchAll(/<article\b.*?<\/article>|<li\b.*?<\/li>/gis)) {
      const href = part.match(/href="(\/news\/[^"#?]+)"/i)?.[1];
      if (href) add(new URL(href, s.url).href, clean(part.match(/<h2\b[^>]*>(.*?)<\/h2>/is)?.[1]),
        parseTime(part.match(/<time\b[^>]*dateTime="([^"]+)"/i)?.[1]), part);
    }
  } else if (s.parser === "openai_alignment") {
    for (const [, part] of text.matchAll(/<li\b[^>]*>(.*?)<\/li>/gis)) {
      const href = part.match(/<a\b[^>]*href="([^"]+)"/)?.[1];
      if (!href) continue;
      const u = new URL(decodeHTML(href), "https://openai.com");
      const path = u.pathname.replace(/\/+$/, "");
      if (!/^\/safety-alignment\/(?:misalignment-reports\/)?[^/]+$/.test(path) || path === "/safety-alignment/misalignment-reports") continue;
      add(u.href, clean(part.match(/<span[^>]*text-h5[^>]*>\s*<span>(.*?)<\/span>/s)?.[1]),
        parseTime(part.match(/<time[^>]*dateTime="([^"]+)"/i)?.[1]));
    }
  } else if (s.parser === "aa_articles") {
    for (const [, href, inner] of text.matchAll(/<a\b[^>]*href="(\/articles\/[^"#?]+)"[^>]*>(.*?)<\/a>/gis)) {
      add(new URL(decodeHTML(href), s.url).href, clean(inner.match(/<h3[^>]*>(.*?)<\/h3>/s)?.[1]),
        parseTime(clean(inner.match(/text-muted-foreground[^>]*>(.*?)<\/p>/s)?.[1])));
    }
  } else if (s.parser === "kimi_blog") {
    for (const [, href, title, date] of text.matchAll(/<a href="(\/blog\/[^"#?]+)" aria-label="[^"]*"[^>]*>\s*<\/a>.*?<h2 class="card-title[^"]*">(.*?)<\/h2>\s*<p class="card-date[^"]*">(.*?)<\/p>/gs)) {
      add(new URL(href, s.url).href, clean(title), parseTime(clean(date)));
    }
  } else if (s.parser === "devopenai_blog") {
    for (const [, attrs, inner] of text.matchAll(/<a\b([^>]*)>(.*?)<\/a>/gis)) {
      const href = attrs.match(/href="(\/blog\/[^"]+)"/)?.[1];
      if (!attrs.includes("resource-item") || !href || href.includes("/blog/topic/")) continue;
      add(new URL(href, s.url).href, clean(inner.match(/line-clamp-2[^>]*>(.*?)<\/div>/s)?.[1]),
        monthDay(inner.match(/text-secondary[^>]*>\s*([^<]+?)\s*<\/div>/s)?.[1], now));
    }
  } else throw new Error("Unknown adapter");
}
