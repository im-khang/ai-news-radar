"""Prepare a private build input from the same registry and published state as radar.py."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root))
import radar  # noqa: E402


def generate():
    keys = {source["key"] for source in radar.SOURCES}
    assert len(keys) == len(radar.SOURCES) == 75
    sha = os.getenv("RADAR_BASE", "")
    if sha:
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("Expected a pinned public state revision")
        raw = subprocess.check_output([
            "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
            f"repos/im-khang/ai-news-radar/contents/state/seen.json?ref={sha}",
        ], timeout=30)
    else:
        raw = (root / "state" / "seen.json").read_bytes()
    state = json.loads(raw)
    # Never include credentials, environment settings or the private archive.
    seen = {key: state["sources"][key]["seen"] for key in sorted(keys)}
    assert all(isinstance(entry, dict) and entry for entry in seen.values())
    return dict(sources=radar.SOURCES, keywords=radar.AI_KEYWORDS, seen=seen,
                daily=state["daily_counts"], stories=state["sent_stories"],
                sha=sha, digest=hashlib.sha256(raw).hexdigest(),
                window=radar.STORY_DEDUPE_WINDOW_MINUTES, cap=radar.AI_TLDR_RESOLVE_CAP,
                drop=radar.PAGE_COUNT_DROP_SKIP_LIMIT, flood=radar.FLOOD_GUARD_MAX_NEW)


if __name__ == "__main__":
    data = generate()
    out = root / "cloudflare" / ".wrangler" / "registry.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("Bundled", len(data["sources"]), "sources, state SHA256", data["digest"])
