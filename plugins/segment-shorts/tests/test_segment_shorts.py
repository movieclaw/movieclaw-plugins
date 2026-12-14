"""Tests for the segment-shorts theme plugin manifest, CSS scope, ESM boundary, and API logic."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = PLUGIN_DIR.parents[1]
ALLOWED_EXTERNALS = {
    "react",
    "react-dom",
    "react/jsx-runtime",
    "next",
    "next/link",
    "next/navigation",
    "@movieclaw/theme-sdk",
}


class SegmentShortsPluginTest(unittest.TestCase):
    def test_manifest_and_store_metadata(self) -> None:
        manifest = tomllib.loads((PLUGIN_DIR / "movieclaw-plugin.toml").read_text("utf-8"))
        plugin = manifest["plugin"]
        theme = manifest["theme"]
        self.assertEqual(plugin["id"], "segment-shorts")
        self.assertEqual(plugin["version"], "0.2.3")
        self.assertEqual(manifest["requires"]["ui.theme"], "^1.3")
        self.assertEqual(theme["layout"], "panel")
        self.assertTrue(theme["glass"])

        store = json.loads((PLUGIN_DIR / "store.json").read_text("utf-8"))
        self.assertLessEqual(len(store["summary"]), 60)
        self.assertTrue((PLUGIN_DIR / store["icon"]).is_file())

    def test_theme_js_syntax_and_import_boundary(self) -> None:
        bundle = PLUGIN_DIR / "theme" / "index.js"
        self.assertTrue(bundle.is_file(), "theme/index.js must be built and checked in")

        check = subprocess.run(
            ["node", "--check", str(bundle)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(check.returncode, 0, msg=check.stderr)

        source = bundle.read_text("utf-8")
        imports = set(re.findall(r"""from\s*["']([^"']+)["']""", source))
        self.assertTrue(imports, "theme/index.js should import host externals")
        self.assertTrue(
            imports.issubset(ALLOWED_EXTERNALS),
            f"Disallowed imports in theme/index.js: {sorted(imports - ALLOWED_EXTERNALS)}",
        )
        self.assertIn("libraryHero", source)
        self.assertIn("/api/v1/reels", source)
        self.assertIn("/api/v1/reels/clips/policy", source)
        self.assertIn("/api/v1/playback/marks", source)
        self.assertIn("ss-detail-cta", source)
        self.assertIn("ss-control-pill", source)
        self.assertIn("ss-controls--mobile-fs", source)
        self.assertIn("ss-refresh-clips", source)
        self.assertIn("/api/v1/reels/preview/", source)
        self.assertIn("/api/v1/libraries/kinds/", source)
        self.assertIn("/item/", source)
        self.assertIn("/new", source)
        self.assertNotIn("/play/", source)
        self.assertNotIn("播放正片", source)

    def test_theme_css_scope_and_visual_tokens(self) -> None:
        css_path = PLUGIN_DIR / "theme" / "theme.css"
        self.assertTrue(css_path.is_file())
        css = css_path.read_text("utf-8")
        src_css = (PLUGIN_DIR / "src" / "theme.css").read_text("utf-8")
        self.assertEqual(css, src_css, "theme/theme.css must stay in sync with src/theme.css")

        # Preview colors in manifest must match --bg / --accent in root theme scope.
        manifest = tomllib.loads((PLUGIN_DIR / "movieclaw-plugin.toml").read_text("utf-8"))
        preview = manifest["theme"]["preview"]
        self.assertIn(f"--bg: {preview['bg']};", css)
        self.assertIn(f"--accent: {preview['accent']};", css)

        # Every non-at-rule selector must be scoped under html[data-theme="segment-shorts"].
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
        stripped = re.sub(r"@[^{]+\{", "{", stripped)
        for header in re.findall(r"([^{};]+)\{", stripped):
            selectors = [s.strip() for s in header.split(",") if s.strip()]
            for selector in selectors:
                self.assertTrue(
                    selector.startswith('html[data-theme="segment-shorts"]'),
                    f"Unscoped CSS selector found: {selector}",
                )

        # Visual baseline invariants (full-site Apple TV overlay + hero pure opacity idle fade).
        self.assertIn("cubic-bezier(0.32, 0.72, 0, 1)", css)
        self.assertIn("opacity 600ms var(--ss-ease)", css)
        self.assertIn("opacity 280ms var(--ss-ease)", css)
        self.assertIn("blur(30px) saturate(180%)", css)
        self.assertIn("translateY(-3px)", css)
        self.assertIn("scale(0.97)", css)
        self.assertIn("brightness(0.78)", css)
        self.assertIn("brightness(1)", css)
        self.assertIn("letter-spacing: -0.02em;", css)
        self.assertIn("outline: 2px solid rgba(255, 255, 255, 0.55);", css)
        # Full-site host public part & 0.2.1 Apple TV coverage assertions.
        for host_part in (
            ".panel--sidebar",
            ".panel--sidebar > .glass-panel__canvas",
            ".btn-accent",
            ".btn-glass",
            ".menu-surface",
            ".modal-panel",
            ".css-glass",
            ".search-palette-panel",
            ".player-root",
            "[contenteditable]:focus-visible",
            "--page-inset: 2.5rem;",
            "--text-title: 22px;",
            "--text-title-lg: 28px;",
            ".ss-control-pill",
            "height: 38px;",
            "gap: 2px;",
            "margin-bottom: 40px;",
            "padding-bottom: 40px;",
        ):
            self.assertIn(host_part, css)
        # Ensure zero neon purple glow or hard white border remains.
        self.assertNotIn("139, 92, 246", css)
        self.assertNotIn("167, 139, 250", css)
        self.assertNotIn("0 0 0 1.5px var(--ss-accent)", css)

    def test_api_policy_404_fallback_and_clip_filter_in_node(self) -> None:
        script = r"""
import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";

const apiUrl = pathToFileURL(path.resolve(process.argv[1], "src/api.ts")).href;
const mod = await import(apiUrl);

// 1. 404 on /api/v1/reels/clips/policy must gracefully degrade to single-level mode.
globalThis.fetch = async (url) => {
  if (String(url).includes("/reels/clips/policy")) {
    return new Response("Not Found", { status: 404 });
  }
  return new Response(JSON.stringify({
    success: true,
    data: {
      seed: 42,
      next_offset: 2,
      has_more: true,
      clips: { ready: 89, total: 9250, state: "paused" },
      items: [
        {
          id: "a",
          title: { media_item_id: 1, library_id: 2, kind: "movie", name: "已切片段" },
          segment: { file_id: 10, start_ms: 1000, end_ms: 46000 },
          play: { mode: "clip", clip_url: "/api/v1/reels/clips/10/1000.mp4?token=ok" },
        },
        {
          id: "b",
          title: { media_item_id: 2, library_id: 2, kind: "movie", name: "未切条目" },
          segment: { file_id: 11, start_ms: 0, end_ms: 30000 },
          play: { mode: "seek", clip_url: null },
        },
      ],
    },
  }), { status: 200, headers: { "Content-Type": "application/json" } });
};

const degraded = await mod.fetchClipPolicy();
assert.deepEqual(degraded, { supported: false, allowed: true, preferred: true, effective: true });

const feed = await mod.fetchReelClips({ limit: 10 });
assert.equal(feed.items.length, 1);
assert.equal(feed.items[0].id, "a");
assert.equal(feed.clips.ready, 89);

// 2. Two-level policy active host response.
globalThis.fetch = async () => new Response(JSON.stringify({
  success: true,
  data: { allowed: true, preferred: false, effective: false },
}), { status: 200, headers: { "Content-Type": "application/json" } });

const twoLevel = await mod.fetchClipPolicy();
assert.deepEqual(twoLevel, { supported: true, allowed: true, preferred: false, effective: false });

// 3. Favorite toggle posts to /api/v1/playback/marks.
let captured = null;
globalThis.fetch = async (url, init) => {
  captured = { url: String(url), method: init.method, body: JSON.parse(init.body) };
  return new Response(JSON.stringify({ success: true, data: { is_favorite: true, played: false } }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
};
const fav = await mod.setFavoriteMark(123, true);
assert.equal(fav.is_favorite, true);
assert.equal(captured.url, "/api/v1/playback/marks");
assert.equal(captured.method, "POST");
assert.equal(captured.body.media_item_id, 123);
assert.equal(captured.body.favorite, true);
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(PLUGIN_DIR)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

    def test_freshness_ranking_and_rate_limited_recut_in_node(self) -> None:
        script = r"""
import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";

const apiUrl = pathToFileURL(path.resolve(process.argv[1], "src/api.ts")).href;
const mod = await import(apiUrl);

const makeClip = (id, year, rating, name) => ({
  id: `rl_${id}_1000`,
  title: {
    media_item_id: id,
    library_id: 2,
    kind: "movie",
    name,
    year,
    rating,
  },
  segment: { file_id: id * 10, start_ms: 1000, end_ms: 46000 },
  play: { mode: "clip", clip_url: `/api/v1/reels/clips/${id * 10}/1000.mp4?token=ok` },
});

const now = new Date("2026-12-14T12:00:00Z");

// 1. Freshness ranking: recent release + recently added MUST beat old high-rated & old-series recent episode.
const items = [
  makeClip(15749, 2015, 8.7, "请回答1988"),
  makeClip(94695, 2024, 8.1, "乱马½"),
  makeClip(14604, 2026, 8.0, "奥德赛"),
  makeClip(94690, 2026, 7.2, "荒野丛林"),
  makeClip(95222, 2026, 7.8, "黑球"),
];
const recent = [
  { media_item_id: 95222, kind: "movie", library_id: 2, title: "黑球", year: 2026, added_at: "2026-12-13T00:00:00Z" },
  { media_item_id: 94690, kind: "movie", library_id: 2, title: "荒野丛林", year: 2026, added_at: "2026-12-10T00:00:00Z" },
  { media_item_id: 94695, kind: "tv", library_id: 3, title: "乱马½", year: 2024, added_at: "2026-12-14T01:00:00Z" },
];

const ranked = mod.rankFreshClips(items, recent, { now });
assert.deepEqual(
  ranked.map((it) => it.title.media_item_id),
  [95222, 94690, 14604, 94695, 15749],
  "Expected Tier 0 (recent release + added) -> Tier 1 (recent release) -> Tier 2 (recent added old) -> Tier 3 (pure old)",
);

// 2. Shuffling on '换一批' rotates within fresh tiers but NEVER promotes pure old titles to index 0.
for (const seed of [1, 7, 42, 999, 20261214]) {
  const shuffled = mod.rankFreshClips(items, recent, { now, shuffleWithinFresh: true, shuffleSeed: seed });
  assert.ok(
    [95222, 94690, 14604].includes(shuffled[0].title.media_item_id),
    `Pure old title leaked to hero slot #0 for seed=${seed}: ${shuffled[0].title.name}`,
  );
  assert.equal(shuffled[shuffled.length - 1].title.media_item_id, 15749);
}

// 3. Fallback: if pool ONLY contains old titles, still returns all of them without blanking.
const onlyOld = mod.rankFreshClips([makeClip(1, 1998, 8.9, "老片A"), makeClip(2, 2010, 7.5, "老片B")], [], { now });
assert.deepEqual(onlyOld.map((it) => it.title.media_item_id), [2, 1]);

// 4. Candidate selection enforces hard ceiling (RECUT_MAX_BATCH=20) even if caller asks for 9252,
//    prioritizes missing recent + stale updated, and respects 30-min per-item cooldown.
const manyRecent = Array.from({ length: 45 }, (_, i) => ({
  media_item_id: 1000 + i,
  kind: "movie",
  library_id: 2,
  title: `新片${i}`,
  year: 2026,
  added_at: new Date(now.getTime() - i * 3600_000).toISOString(),
  file_count: 1,
}));
const readySubset = [
  makeClip(1000, 2026, 7.5, "新片0"), // already ready, seen earlier than added_at -> stale_updated
  makeClip(1001, 2026, 7.5, "新片1"), // already ready, seen AFTER added_at -> fresh, skip
];
const sel = mod.selectRecutCandidates({
  recentItems: manyRecent,
  readyItems: readySubset,
  seenClipAt: {
    1000: now.getTime() - 48 * 3600_000, // older than added_at -> stale
    1001: now.getTime(), // newer than added_at -> fresh
  },
  lastAttemptAt: {
    1002: now.getTime() - 5 * 60_000, // within 30 min cooldown -> skipped
  },
  maxBatch: 9252,
  nowMs: now.getTime(),
});
assert.equal(sel.candidates.length, mod.RECUT_MAX_BATCH, "Must never exceed RECUT_MAX_BATCH (20)");
assert.equal(sel.skippedCooldown, 1);
assert.ok(!sel.candidates.some((c) => c.mediaItemId === 1001), "Already-fresh clip should not be queued");
assert.ok(!sel.candidates.some((c) => c.mediaItemId === 1002), "Cooldown item should be skipped");
assert.equal(sel.candidates[0].reason, "missing_recent");

// Verify stale_updated is picked when missing items don't fill the cap.
const selSmall = mod.selectRecutCandidates({
  recentItems: manyRecent.slice(0, 4),
  readyItems: readySubset,
  seenClipAt: {
    1000: now.getTime() - 48 * 3600_000,
    1001: now.getTime(),
  },
  lastAttemptAt: { 1002: now.getTime() - 5 * 60_000 },
  maxBatch: 12,
  nowMs: now.getTime(),
});
assert.deepEqual(
  selSmall.candidates.map((c) => [c.mediaItemId, c.reason]),
  [
    [1003, "missing_recent"],
    [1000, "stale_updated"],
  ],
);

// 5. Batched refresh enforces concurrency <= 2, hard cap, and separates ready/queued/failed.
let inFlight = 0;
let peakInFlight = 0;
const oversized = Array.from({ length: 30 }, (_, i) => ({
  mediaItemId: 2000 + i,
  reason: "missing_recent",
  addedAtMs: now.getTime(),
  year: 2026,
}));
const batchRes = await mod.runBatchedClipRefresh({
  candidates: oversized,
  maxBatch: 999,
  concurrency: 10, // must be clamped to RECUT_CONCURRENCY (2)
  pacingMs: 5,
  probe: async (id) => {
    inFlight += 1;
    peakInFlight = Math.max(peakInFlight, inFlight);
    await new Promise((r) => setTimeout(r, 8));
    inFlight -= 1;
    if (id === 2000) return makeClip(id, 2026, 8.0, "刚切好");
    if (id === 2001) throw new Error("network blip");
    return null;
  },
});
assert.equal(batchRes.capped, true);
assert.equal(batchRes.checked, mod.RECUT_MAX_BATCH);
assert.ok(peakInFlight <= mod.RECUT_CONCURRENCY, `Peak concurrency ${peakInFlight} exceeded ${mod.RECUT_CONCURRENCY}`);
assert.equal(batchRes.readyItems.length, 1);
assert.equal(batchRes.failedIds.length, 1);
assert.equal(batchRes.queuedIds.length, mod.RECUT_MAX_BATCH - 2);

// 6. Multi-page clip window deduplicates and stops when has_more is false.
let calls = 0;
globalThis.fetch = async (url) => {
  calls += 1;
  const page = new URL(String(url), "http://localhost").searchParams.get("offset") || "0";
  if (page === "0") {
    return new Response(JSON.stringify({
      success: true,
      data: {
        seed: 777,
        next_offset: 20,
        has_more: true,
        clips: { ready: 2, total: 100, state: "done" },
        items: [makeClip(10, 2026, 7.5, "A")],
      },
    }), { status: 200 });
  }
  return new Response(JSON.stringify({
    success: true,
    data: {
      seed: 777,
      next_offset: 40,
      has_more: false,
      clips: { ready: 2, total: 100, state: "done" },
      items: [makeClip(10, 2026, 7.5, "A"), makeClip(11, 2026, 8.2, "B")],
    },
  }), { status: 200 });
};
const win = await mod.fetchReelClipsWindow({ limit: 20, maxPages: 3 });
assert.equal(calls, 2);
assert.equal(win.seed, 777);
assert.deepEqual(win.items.map((it) => it.title.media_item_id), [10, 11]);
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(PLUGIN_DIR)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

    def test_pack_script_produces_valid_theme_archive(self) -> None:
        pack_script = REPO_DIR / "scripts" / "pack.py"
        if not pack_script.is_file():
            self.skipTest("scripts/pack.py not present")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "segment-shorts-0.2.0.mcplugin"
            res = subprocess.run(
                [sys.executable, str(pack_script), str(PLUGIN_DIR), "--output", str(out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with zipfile.ZipFile(out) as zf:
                names = set(zf.namelist())
                self.assertIn("movieclaw-plugin.toml", names)
                self.assertIn("theme/theme.css", names)
                self.assertIn("theme/index.js", names)


if __name__ == "__main__":
    unittest.main()
