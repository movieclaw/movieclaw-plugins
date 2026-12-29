"""本地已下载剧集扫描（GET /download/local）、持久化索引与前端匹配逻辑测试。"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hongguo_web import build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager, find_node_binary
from hongguo_web.media_meta import read_tvshow_nfo_info
from tests.test_media_meta import FAKE_JPEG_BYTES, FakeFiles, FakeHealth, FakeStore

ROOT = Path(__file__).resolve().parent.parent


def _seed_nas_like_library(root: Path) -> None:
    """构造贴近 NAS 3737 真实结构的已下载目录（含 TMDB 覆写 NFO、多季、部分集、空目录、平铺旧目录）。"""
    # 1) 完整单季（含 hongguo uniqueid）
    s1 = root / "万妖图录传 (2026)"
    (s1 / "Season 01").mkdir(parents=True)
    (s1 / "tvshow.nfo").write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<tvshow>
  <title>万妖图录传</title>
  <originaltitle>万妖图录传第一季</originaltitle>
  <showtitle>万妖图录传</showtitle>
  <year>2026</year>
  <tmdbid>325960</tmdbid>
  <uniqueid type="tmdb" default="true">325960</uniqueid>
  <uniqueid type="hongguo">7621200213801176126</uniqueid>
</tvshow>
""",
        encoding="utf-8",
    )
    for ep in range(1, 82):
        (s1 / "Season 01" / f"万妖图录传 - S01E{ep:02d}.mp4").write_bytes(b"mp4")

    # 2) 部分下载（28 / 97 集）
    s2 = root / "师尊明明无敌为何怂如蝼蚁 (2026)"
    (s2 / "Season 01").mkdir(parents=True)
    (s2 / "tvshow.nfo").write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<tvshow>
  <title>师尊明明无敌为何怂如蝼蚁</title>
  <year>2026</year>
  <uniqueid type="hongguo">7661620637298871321</uniqueid>
</tvshow>
""",
        encoding="utf-8",
    )
    for ep in range(1, 29):
        (s2 / "Season 01" / f"师尊明明无敌为何怂如蝼蚁 - S01E{ep:02d}.mp4").write_bytes(b"mp4")

    # 3) 多季 + TMDB 覆写 tvshow.nfo（已无 hongguo uniqueid，且目录空格 vs NFO 全角冒号）
    s3 = root / "废土黑作坊 从造一级弹开始 (2026)"
    for season_num, count in ((1, 179), (2, 171), (3, 119), (4, 124)):
        sd = s3 / f"Season {season_num:02d}"
        sd.mkdir(parents=True)
        for ep in range(1, count + 1):
            (sd / f"废土黑作坊 从造一级弹开始 - S{season_num:02d}E{ep:02d}.mp4").write_bytes(b"mp4")
    (s3 / "tvshow.nfo").write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<tvshow>
  <title>废土黑作坊：从造一级弹开始</title>
  <originaltitle>废土黑作坊：从造一级弹开始</originaltitle>
  <year>2026</year>
  <tmdbid>346915</tmdbid>
  <uniqueid type="tmdb" default="true">346915</uniqueid>
</tvshow>
""",
        encoding="utf-8",
    )

    # 4) 多季（S04 缺 1 集：135 / 136）
    s4 = root / "糯糯下山，师兄们都慌了 (2026)"
    for season_num, count in ((1, 63), (2, 93), (3, 152), (4, 135), (5, 142)):
        sd = s4 / f"Season {season_num:02d}"
        sd.mkdir(parents=True)
        for ep in range(1, count + 1):
            (sd / f"糯糯下山，师兄们都慌了 - S{season_num:02d}E{ep:02d}.mp4").write_bytes(b"mp4")
    (s4 / "tvshow.nfo").write_text(
        """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<tvshow>
  <title>糯糯下山，师兄们都慌了</title>
  <uniqueid type="hongguo" default="true">7677801492920667198</uniqueid>
</tvshow>
""",
        encoding="utf-8",
    )

    # 5) 易混淆长剧名（不应误匹配短剧名「魔神人生」）
    s5 = root / "魔神人生 弃子问天 (2026)"
    (s5 / "Season 01").mkdir(parents=True)
    (s5 / "Season 01" / "魔神人生 弃子问天 - S01E01.mp4").write_bytes(b"mp4")
    (s5 / "tvshow.nfo").write_text(
        "<tvshow><title>魔神人生：弃子问天</title><tmdbid>339287</tmdbid></tvshow>",
        encoding="utf-8",
    )

    # 6) 旧版未合并分季目录（剧名第一季 + 剧名第二季）
    s6a = root / "美食发家记第一季 (2025)" / "Season 01"
    s6a.mkdir(parents=True)
    (s6a / "美食发家记 - S01E01.mp4").write_bytes(b"mp4")
    s6b = root / "美食发家记第二季 (2026)" / "Season 01"
    s6b.mkdir(parents=True)
    (s6b / "美食发家记 - S01E01.mp4").write_bytes(b"mp4")
    (s6b / "美食发家记 - S01E02.mp4").write_bytes(b"mp4")

    # 7) 关闭元数据模式下的平铺下载目录
    s7 = root / "平铺旧剧"
    s7.mkdir(parents=True)
    (s7 / "第1集.mp4").write_bytes(b"mp4")
    (s7 / "第2集.mp4").write_bytes(b"mp4")

    # 8) 空目录与隐藏回收站目录（绝不能被计入已下载）
    (root / ".movieclaw-trash").mkdir(parents=True)
    (root / "空剧目录 (2026)" / "Season 01").mkdir(parents=True)
    (root / "空剧目录 (2026)" / "tvshow.nfo").write_text(
        "<tvshow><title>空剧目录</title><uniqueid type='hongguo'>99999</uniqueid></tvshow>",
        encoding="utf-8",
    )


def test_read_tvshow_nfo_info_extracts_all_fields() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<tvshow>
  <title>万妖图录传</title>
  <originaltitle>万妖图录传第一季</originaltitle>
  <showtitle>万妖图录传</showtitle>
  <year>2026</year>
  <tmdbid>325960</tmdbid>
  <uniqueid type="tmdb" default="true">325960</uniqueid>
  <uniqueid type="hongguo">7621200213801176126</uniqueid>
</tvshow>"""
    info = read_tvshow_nfo_info(xml)
    assert info["titles"] == ["万妖图录传", "万妖图录传第一季"]
    assert info["hongguo_ids"] == ["7621200213801176126"]
    assert info["tmdb_id"] == 325960
    assert info["year"] == 2026

    broken = read_tvshow_nfo_info("<broken")
    assert broken == {"titles": [], "hongguo_ids": [], "tmdb_id": None, "year": None}


@pytest.mark.asyncio
async def test_scan_local_downloads_isolated_and_route(tmp_path: Path) -> None:
    files = FakeFiles(tmp_path / "plugin-private")
    manju = tmp_path / "media-manju"
    _seed_nas_like_library(manju)

    engine = EngineManager(
        Settings(download_dir=str(manju), generate_media_metadata=True),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.local_dl"),
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-runtime"
    engine.download_dir = engine.work_dir / "downloads"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine.work_dir.mkdir(parents=True, exist_ok=True)

    app = FastAPI()
    member, _ = build_routers(engine, engine.settings)
    app.include_router(member)
    client = TestClient(app)

    resp = client.get("/download/local")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["root"] == str(manju)
    assert data["total_shows"] == 7  # 排除 .movieclaw-trash 与无 mp4 的空剧目录

    by_title = {row["show_title"]: row for row in data["shows"]}
    assert "空剧目录" not in by_title
    assert by_title["万妖图录传"]["seasons"] == {"1": 81}
    assert by_title["师尊明明无敌为何怂如蝼蚁"]["seasons"] == {"1": 28}
    assert by_title["废土黑作坊：从造一级弹开始"]["seasons"] == {"1": 179, "2": 171, "3": 119, "4": 124}
    assert "废土黑作坊从造一级弹开始" in by_title["废土黑作坊：从造一级弹开始"]["norm_titles"]
    assert by_title["糯糯下山，师兄们都慌了"]["seasons"] == {"1": 63, "2": 93, "3": 152, "4": 135, "5": 142}
    assert by_title["美食发家记"]["seasons"] == {"1": 1, "2": 2}
    assert by_title["平铺旧剧"]["seasons"] == {"1": 2}

    # series_map 精确命中含 hongguo uniqueid 的剧，且空目录的 99999 不应入表
    assert "99999" not in data["series_map"]
    assert data["series_map"]["7621200213801176126"]["episodes"] == 81
    assert data["series_map"]["7661620637298871321"]["episodes"] == 28
    assert data["series_map"]["7677801492920667198"]["episodes"] == 63

    # 磁盘文件被删除后，?refresh=1 立即反映真实磁盘状态
    for f in (manju / "平铺旧剧").glob("*.mp4"):
        f.unlink()
    refreshed = client.get("/download/local?refresh=1").json()
    assert refreshed["total_shows"] == 6
    assert all(row["show_title"] != "平铺旧剧" for row in refreshed["shows"])


@pytest.mark.asyncio
async def test_persisted_series_index_survives_restart_and_verifies_disk(tmp_path: Path) -> None:
    """下载完成后持久化 series_id -> (show_dir, season)；插件重启后仍可精确识别，删盘后不误报。"""
    store = FakeStore()
    files = FakeFiles(tmp_path / "plugin-private")
    out_dir = tmp_path / "media-manju"
    out_dir.mkdir(parents=True)

    engine = EngineManager(
        Settings(download_dir=str(out_dir), generate_media_metadata=True),
        store=store,
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.persist"),
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-1"
    engine.download_dir = engine.work_dir / "downloads"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine.work_dir.mkdir(parents=True, exist_ok=True)
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)

    raw_s2 = engine.raw_download_dir / "异名续篇"
    raw_s2.mkdir(parents=True)
    (raw_s2 / "第1集.mp4").write_bytes(b"ep1-video")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/episodes":
            return httpx.Response(
                200,
                json={
                    "meta": {
                        "series_id": "sid_alias_s2",
                        "title": "传奇剧名第二季",
                        "cover": "https://img.example/c.jpg",
                        "create_time": 1774425600,
                    },
                    "episodes": [{"index": 1, "vid": "v1"}],
                },
            )
        if request.url.path == "/img":
            return httpx.Response(200, content=FAKE_JPEG_BYTES)
        return httpx.Response(404)

    class _Alive:
        returncode = None
        pid = 1234

    engine._proc = _Alive()  # type: ignore[assignment]
    engine.port = 19999
    engine.api_key = "k"
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    await engine.resolve_output_download_dir()
    meta = await engine.prepare_download_metadata("sid_alias_s2")
    engine.register_download_task("t_alias", meta)
    await engine.sync_download_task(
        {
            "ok": True,
            "task": {
                "id": "t_alias",
                "series_id": "sid_alias_s2",
                "title": "传奇剧名第二季",
                "dir": str(raw_s2),
                "status": "done",
            },
        }
    )
    await engine._client.aclose()

    # 模拟插件进程重启（全新 EngineManager，共享同一 store 与磁盘目录）
    engine2 = EngineManager(
        Settings(download_dir=str(out_dir), generate_media_metadata=True),
        store=store,
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.persist2"),
    )
    engine2.workspace_mode = "isolated"
    engine2.work_dir = tmp_path / "iso-2"
    engine2.work_dir.mkdir(parents=True, exist_ok=True)

    # 即使 tvshow.nfo 被 TMDB 覆写（不再含 hongguo uniqueid），重启后仍能靠持久化索引认出 sid_alias_s2
    (out_dir / "传奇剧名 (2026)" / "tvshow.nfo").write_text(
        "<tvshow><title>传奇剧名</title><tmdbid>12345</tmdbid></tvshow>",
        encoding="utf-8",
    )
    scanned = await engine2.scan_local_downloads(refresh=True)
    assert scanned["series_map"]["sid_alias_s2"]["season"] == 2
    assert scanned["series_map"]["sid_alias_s2"]["episodes"] == 1

    # 删除磁盘视频文件后，不应残留误报
    for f in (out_dir / "传奇剧名 (2026)" / "Season 02").glob("*.mp4"):
        f.unlink()
    scanned2 = await engine2.scan_local_downloads(refresh=True)
    assert "sid_alias_s2" not in scanned2["series_map"]
    assert scanned2["total_shows"] == 0


def test_frontend_downloaded_matching_and_syntax(tmp_path: Path) -> None:
    """用真实 Node 校验 web/app.js 语法，并对前端已下载匹配口径做端到端断言。"""
    node_bin, _, err = find_node_binary()
    assert node_bin is not None, f"需要 Node.js 运行前端测试：{err}"

    app_js = ROOT / "web" / "app.js"
    syntax = subprocess.run([node_bin, "--check", str(app_js)], capture_output=True, text=True)
    assert syntax.returncode == 0, f"web/app.js 语法错误：{syntax.stderr}"

    # 验证前后端联动：从真实扫描结果喂给前端同款匹配算法，覆盖全集/部分/多季/未下载季/防误匹配
    manju = tmp_path / "manju"
    _seed_nas_like_library(manju)
    engine = EngineManager(
        Settings(download_dir=str(manju), generate_media_metadata=True),
        store=FakeStore(),
        files=FakeFiles(tmp_path / "priv"),
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.fe"),
    )
    engine.workspace_mode = "direct"
    engine.work_dir = tmp_path / "work"
    engine.work_dir.mkdir(parents=True, exist_ok=True)

    import asyncio

    payload = asyncio.run(engine.scan_local_downloads(refresh=True))

    # 从 web/app.js 中抽取真实函数源码在 Node 中执行验证
    src = app_js.read_text(encoding="utf-8")
    assert "/download/local" in src
    assert "card-dl-btn is-downloaded" in src
    assert "dl-season-done" in src
    assert "已下载" in src

    css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
    assert ".card .card-dl-btn.is-downloaded" in css
    assert ".dl-season-done" in css
    assert ".dl-state-pill.is-done" in css

    # 在 Node 里直接运行从 app.js 截取的 normMatchTitle / splitTitleSeason / parseCnOrNum / ingestLocalDownloads / getDownloadedInfo
    def _extract_fn(name: str) -> str:
        marker = f"  function {name}("
        start = src.index(marker)
        depth = 0
        i = start
        started = False
        while i < len(src):
            ch = src[i]
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
                if started and depth == 0:
                    return src[start : i + 1]
            i += 1
        raise AssertionError(f"failed to extract {name}")

    harness = "\n".join(
        [
            "const localDl = { loaded: false, loadedAt: 0, root: '', shows: [], seriesMap: Object.create(null), byNormTitle: new Map(), inflight: null };",
            "function refreshDownloadedUI() {}",
            _extract_fn("parseCnOrNum"),
            _extract_fn("normMatchTitle"),
            _extract_fn("splitTitleSeason"),
            _extract_fn("ingestLocalDownloads"),
            _extract_fn("getDownloadedInfo"),
            f"ingestLocalDownloads({json.dumps(payload, ensure_ascii=False)});",
            """
const cases = [
  { id: 'wanyao', item: { series_id: '7621200213801176126', title: '万妖图录传第一季', episode_cnt: 81 } },
  { id: 'shizun', item: { series_id: '7661620637298871321', title: '师尊明明无敌为何怂如蝼蚁', episode_cnt: 97 } },
  { id: 'feitu_s1', item: { series_id: '7707978318166903833', title: '废土黑作坊：从造一级弹开始', episode_cnt: 179 } },
  { id: 'feitu_s4', item: { series_id: '7722558818290256921', title: '废土黑作坊：从造一级弹开始第四季', episode_cnt: 124 } },
  { id: 'feitu_s5_missing', item: { series_id: '9999999', title: '废土黑作坊：从造一级弹开始第五季', episode_cnt: 100 } },
  { id: 'nuonuo_s4_partial', item: { series_id: '7690800298331212825', title: '糯糯下山，师兄们都慌了第四季', episode_cnt: 136 } },
  { id: 'nuonuo_s8_missing', item: { series_id: '8888888', title: '糯糯下山，师兄们都慌了第八季', episode_cnt: 100 } },
  { id: 'moshen_short_no_fp', item: { series_id: '7474811850085895230', title: '魔神人生', episode_cnt: 100 } },
  { id: 'meishi_bare2', item: { series_id: '7777', title: '美食发家记2', episode_cnt: 2 } },
];
const out = Object.fromEntries(cases.map(c => [c.id, getDownloadedInfo(c.item)]));
console.log(JSON.stringify(out));
""",
        ]
    )
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout)

    assert res["wanyao"]["status"] == "complete"
    assert res["wanyao"]["localEps"] == 81

    assert res["shizun"]["status"] == "partial"
    assert res["shizun"]["localEps"] == 28
    assert res["shizun"]["totalEps"] == 97

    assert res["feitu_s1"]["status"] == "complete"
    assert res["feitu_s1"]["localEps"] == 179
    assert res["feitu_s4"]["status"] == "complete"
    assert res["feitu_s4"]["localEps"] == 124
    assert res["feitu_s5_missing"] is None

    assert res["nuonuo_s4_partial"]["status"] == "partial"
    assert res["nuonuo_s4_partial"]["localEps"] == 135
    assert res["nuonuo_s4_partial"]["totalEps"] == 136
    assert res["nuonuo_s8_missing"] is None

    assert res["moshen_short_no_fp"] is None
    assert res["meishi_bare2"]["status"] == "complete"
    assert res["meishi_bare2"]["season"] == 2
