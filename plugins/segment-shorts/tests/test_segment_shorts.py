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
        self.assertEqual(plugin["version"], "0.2.2")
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
