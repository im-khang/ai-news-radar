import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { parseSource, sources, registry, placeholder, video, parseTime } from "./sources.mjs";
import { primary } from "./pages.mjs";

const root = new URL("../", import.meta.url);
const read = file => readFileSync(new URL("test_samples/" + file, root), "utf8");
const samples = {
  "aa-articles": "aa_articles.html", "ai-tldr": "ai_tldr_feed.xml", "anthropic-research": "anthropic_sitemap.xml",
  "anthropics-repos": "anthropics_repos.json", "claude-changelog": "claude_changelog_rss.xml",
  codex: "codex_releases.atom", "openai-dev-blog": "devopenai_blog.html", "openai-dev-changelog": "devopenai_changelog.html",
  "kimi-blog": "kimi_blog.html", metr: "metr_sitemap.xml", "openai-alignment": "openai_alignment.html",
};

test("every registered source and recorded sample agrees with radar.py", () => {
  const expected = JSON.parse(execFileSync("python3", ["-B", "-c", [
    "import json, radar, sys, pathlib",
    "from datetime import datetime",
    "samples=json.load(sys.stdin)",
    "def parse(s):",
    "    data=pathlib.Path('test_samples', samples[s['key']]).read_bytes()",
    "    if s['parser']=='devopenai_blog': return radar.parse_devopenai_blog(data,datetime(2026,12,29,tzinfo=radar.TZ))",
    "    return radar.parse_source(s,data)",
    "print(json.dumps([radar.SOURCES,{s['key']:parse(s) for s in radar.SOURCES if s['key'] in samples}]))",
  ].join("\n")], { cwd: root, input: JSON.stringify(samples) }));
  assert.equal(Object.keys(sources).length, 75);
  assert.deepEqual(registry.sources, expected[0]);
  for (const [key, name] of Object.entries(samples)) {
    assert.deepEqual(parseSource(sources[key], read(name), Date.parse("2026-12-29T10:00:00Z")), expected[1][key], key);
  }
});

test("preserves video, AI boundaries, original dates, release notes and external link rules", () => {
  assert.equal(parseTime("2026-12-29T11:00:13+07:00"), "2026-12-29T04:00:13Z");
  assert.equal(parseTime("2026-02-30"), null);
  assert.ok(video("https://youtu.be/abcdefghijk"));
  assert.ok(!video("https://youtu.be/abcdefghijkl"));
  assert.ok(placeholder("v1.0.0-rc2", "https://github.com/a/b/releases/tag/v1.0.0-rc2", "Release 1.0.0-rc2"));
  assert.ok(!placeholder("v1.0.0-rc2", "", "Actual notes"));
  const xml = "<feed><item><title>Mail</title><link>https://example.org/</link></item></feed>";
  assert.equal(parseSource(sources["github-blog"], xml).length, 0);
  assert.equal(parseSource(sources["github-blog"], xml.replace("Mail", "AI model")).length, 1);
  assert.throws(() => parseSource(sources.hn, xml.slice(0, -1)));
  const base = "https://ai-tldr.dev/releases/example/";
  assert.ok(!primary(read("ai_tldr_page.html"), base).includes("ai-tldr.dev"));
});
