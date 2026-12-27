"""多季一键整部下载、卡片直达下载与移动端前端契约测试。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hongguo_web import build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager
from hongguo_web.media_meta import infer_season_with_base
from tests.test_media_meta import FAKE_JPEG_BYTES, FakeFiles, FakeHealth, FakeStore

ROOT = Path(__file__).resolve().parent.parent
FAKE_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_infer_season_with_base_handles_bare_digits_and_explicit_seasons() -> None:
    assert infer_season_with_base("我靠现代美食在古代发家致富第二季", "我靠现代美食在古代发家致富") == 2
    assert infer_season_with_base("我靠现代美食在古代发家致富10", "我靠现代美食在古代发家致富") == 10
    assert infer_season_with_base("我靠现代美食在古代发家致富：3", "我靠现代美食在古代发家致富") == 3
    assert infer_season_with_base("我靠现代美食在古代发家致富", "我靠现代美食在古代发家致富") == 1
    assert infer_season_with_base("无关剧名", "我靠现代美食在古代发家致富", fallback=4) == 4


def _make_multi_season_engine(tmp_path: Path) -> tuple[EngineManager, FakeFiles, dict[str, Path]]:
    files = FakeFiles(tmp_path / "plugin-private")
    engine = EngineManager(
        Settings(generate_media_metadata=True),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.seasons"),
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-runtime"
    engine.download_dir = engine.work_dir / "downloads"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine._mirror_downloads = True
    engine.work_dir.mkdir(parents=True, exist_ok=True)
    engine.download_dir.mkdir(parents=True, exist_ok=True)
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)

    raw_dirs: dict[str, Path] = {
        "sid_s1": engine.raw_download_dir / "美食发家记第一季",
        "sid_s2": engine.raw_download_dir / "美食发家记2",
    }
    for d in raw_dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    episodes_by_sid: dict[str, dict[str, Any]] = {
        "sid_s1": {
            "series_id": "sid_s1",
            "meta": {
                "title": "美食发家记第一季",
                "abstract": "第一季简介",
                "cover": "https://p3-novel.byteimg.com/s1.jpg",
                "copyright": "示例制作方",
                "create_time": 1750000000,  # 2025
            },
            "episodes": [{"index": 1, "vid": "v101", "title": "第1集"}],
        },
        "sid_s2": {
            "series_id": "sid_s2",
            "meta": {
                "title": "美食发家记2",
                "abstract": "第二季简介",
                "cover": "https://p3-novel.byteimg.com/s2.png",
                "copyright": "示例制作方",
                "create_time": 1774425600,  # 2026
            },
            "episodes": [{"index": 1, "vid": "v201", "title": "第1集"}],
        },
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/episodes":
            sid = request.url.params.get("series_id", "")
            if sid in episodes_by_sid:
                return httpx.Response(200, json=episodes_by_sid[sid])
            return httpx.Response(404, json={"error": "unknown"})
        if request.url.path == "/img":
            url = request.url.params.get("url", "")
            if "s2.png" in url:
                return httpx.Response(200, content=FAKE_PNG_BYTES, headers={"content-type": "image/png"})
            return httpx.Response(200, content=FAKE_JPEG_BYTES, headers={"content-type": "image/jpeg"})
        if request.url.path == "/download/task" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            sid = str(body["series_id"])
            raw_dir = raw_dirs[sid]
            (raw_dir / "第1集.mp4").write_bytes(f"video-{sid}-ep1".encode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "task": {
                        "id": f"dl_{sid}",
                        "series_id": sid,
                        "title": episodes_by_sid[sid]["meta"]["title"],
                        "dir": str(raw_dir),
                        "total": 1,
                        "done": 1,
                        "failed": [],
                        "status": "done",
                    },
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), trust_env=False)
    engine.port = 18081
    engine.api_key = "hg_test"

    class _AliveProc:
        returncode = None
        pid = 88888

    engine._proc = _AliveProc()  # type: ignore[assignment]
    return engine, files, raw_dirs


@pytest.mark.asyncio
async def test_start_seasons_download_merges_into_single_show_folder(tmp_path: Path) -> None:
    engine, files, _ = _make_multi_season_engine(tmp_path)

    res = await engine.start_seasons_download(
        [
            {"series_id": "sid_s2", "title": "美食发家记2"},
            {"series_id": "sid_s1", "title": "美食发家记第一季"},
            {"series_id": "sid_s1", "title": "美食发家记第一季"},  # 重复项应自动去重
        ],
        base_title="美食发家记",
    )

    assert res["ok"] is True
    assert res["show_title"] == "美食发家记"
    assert res["year"] == 2025
    assert res["started"] == 2
    assert res["failed"] == []
    assert [t["media_metadata"]["season"] for t in res["tasks"]] == [1, 2]

    out_root = Path(files.path("plugin", "downloads"))
    show_dir = out_root / "美食发家记 (2025)"
    # 确认两季都落入同一个剧根目录，绝不分裂成 (2025) 与 (2026) 两个目录
    assert not (out_root / "美食发家记 (2026)").exists()
    assert (show_dir / "poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    assert (show_dir / "season01-poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    assert (show_dir / "season02-poster.png").read_bytes() == FAKE_PNG_BYTES
    assert "第一季简介" in (show_dir / "tvshow.nfo").read_text("utf-8")

    s1_dir = show_dir / "Season 01"
    s2_dir = show_dir / "Season 02"
    assert (s1_dir / "美食发家记 - S01E01.mp4").read_bytes() == b"video-sid_s1-ep1"
    assert (s1_dir / "美食发家记 - S01E01.nfo").is_file()
    assert (s1_dir / "美食发家记 - S01E01-poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    assert (s2_dir / "美食发家记 - S02E01.mp4").read_bytes() == b"video-sid_s2-ep1"
    assert (s2_dir / "美食发家记 - S02E01.nfo").is_file()

    engine._proc = None
    await engine.stop()


def test_download_seasons_route_end_to_end(tmp_path: Path) -> None:
    engine, files, _ = _make_multi_season_engine(tmp_path)
    app = FastAPI()
    member_router, admin_router = build_routers(engine, engine.settings)
    app.include_router(member_router)
    app.include_router(admin_router)

    with TestClient(app) as client:
        # 空列表返回 400
        bad = client.post("/download/seasons", json={"base_title": "空剧", "items": []})
        assert bad.status_code == 400

        ok = client.post(
            "/download/seasons",
            json={
                "base_title": "美食发家记",
                "items": [
                    {"series_id": "sid_s1", "title": "美食发家记第一季", "season": 1},
                    {"series_id": "sid_s2", "title": "美食发家记2", "season": 2},
                ],
            },
        )
        assert ok.status_code == 200
        data = ok.json()
        assert data["ok"] is True
        assert data["started"] == 2
        assert data["show_title"] == "美食发家记"
        assert (Path(files.path("plugin", "downloads")) / "美食发家记 (2025)" / "Season 02" / "美食发家记 - S02E01.mp4").is_file()


def test_web_assets_contain_card_download_multiseason_and_mobile_rules() -> None:
    html = (ROOT / "web" / "index.html").read_text("utf-8")
    js = (ROOT / "web" / "app.js").read_text("utf-8")
    css = (ROOT / "web" / "styles.css").read_text("utf-8")
    settings_html = (ROOT / "web" / "settings.html").read_text("utf-8")

    # 下载弹层为独立顶级 modal（不在 #player 内），支持卡片直接打开
    player_end = html.index("<!-- 历史 / 收藏 弹层 -->")
    dl_pos = html.index('id="dlModal"')
    assert dl_pos > player_end
    assert 'id="dlSeasonsBox"' in html
    assert 'id="dlModeTabs"' in html
    assert 'id="dlSeasonList"' in html
    assert 'id="dlFab"' in html

    # 前端逻辑包含卡片下载按钮、独立下载弹层与多季接口调用
    assert "card-dl-btn" in js
    assert "openDlModalForItem" in js
    assert "/download/seasons" in js
    assert "inferSeasonNum" in js

    # 样式包含手机端双列网格、非遮挡顶栏、底部抽屉与 44px 触控尺寸
    assert ".card .card-dl-btn" in css
    assert "repeat(2, minmax(0, 1fr))" in css
    assert ".dl-sheet" in css
    assert "align-items: end;" in css
    assert "@media (max-width: 640px)" in settings_html
