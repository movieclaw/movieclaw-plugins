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
from hongguo_web.media_meta import (
    infer_season_with_base,
    inject_tmdb_id_into_tvshow_nfo,
    pick_tmdb_tv_id,
    read_tvshow_nfo_tmdb_id,
    split_show_dir_name,
)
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


class _FakeHostOps:
    def __init__(self, *, root: Path, search_map: dict[str, list[dict[str, Any]]]) -> None:
        self.root = root
        self.search_map = search_map
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, op_id: str, params: dict[str, Any] | None = None) -> Any:
        args = dict(params or {})
        self.calls.append((op_id, args))
        if op_id == "search.titles":
            q = str(args.get("query") or "")
            return {"titles": self.search_map.get(q, [])}
        if op_id == "library.list":
            return [
                {
                    "id": 10,
                    "name": "漫剧",
                    "kind": "tv",
                    "root_paths": [str(self.root)],
                    "primary_root": str(self.root),
                }
            ]
        if op_id == "library.scan.start":
            return {"job_id": "job_scan_test", "status": "queued"}
        raise RuntimeError(f"unexpected op {op_id}")


def test_pick_tmdb_tv_id_and_nfo_injection_compatible_with_movieclaw(tmp_path: Path) -> None:
    from movieclaw_api.services.library.nfo import read_entry_identity
    from movieclaw_api.services.library.units import resolve_units

    titles = [
        {
            "title_ref": "tmdb:movie:999999",
            "provider": "tmdb",
            "external_id": "999999",
            "media_type": "movie",
            "title": "魔神人生：弃子问天",
            "release_year": 2026,
        },
        {
            "title_ref": "tmdb:tv:339287",
            "provider": "tmdb",
            "external_id": "339287",
            "media_type": "tv",
            "title": "魔神人生：弃子问天",
            "original_title": "",
            "release_year": None,
        },
    ]
    assert pick_tmdb_tv_id("魔神人生 弃子问天", 2026, titles) == 339287
    # 年份偏差超过 2 年的老同名剧绝不误挂
    old_only = [
        {
            "title_ref": "tmdb:tv:12345",
            "provider": "tmdb",
            "external_id": "12345",
            "media_type": "tv",
            "title": "同名老剧",
            "release_year": 2008,
        }
    ]
    assert pick_tmdb_tv_id("同名老剧", 2026, old_only) is None

    # 校验 split_show_dir_name
    assert split_show_dir_name("魔神人生 弃子问天 (2026)") == ("魔神人生 弃子问天", None, 2026)
    assert split_show_dir_name("万妖图录传第二季 (2026)") == ("万妖图录传", 2, 2026)

    # 校验无损注入 <tmdbid> 并被 MovieClaw 原生 NFO 解析器与 resolve_units 正确识别
    original_nfo = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<tvshow>\n"
        "  <title>魔神人生:弃子问天</title>\n"
        "  <plot>完整剧情简介</plot>\n"
        '  <thumb aspect="poster">poster.jpg</thumb>\n'
        '  <uniqueid type="hongguo" default="true">7692463987333532697</uniqueid>\n'
        "</tvshow>\n"
    )
    updated, changed = inject_tmdb_id_into_tvshow_nfo(original_nfo, 339287)
    assert changed is True
    assert read_tvshow_nfo_tmdb_id(updated) == 339287
    assert "完整剧情简介" in updated
    assert "7692463987333532697" in updated
    # 再次注入幂等
    _, changed_again = inject_tmdb_id_into_tvshow_nfo(updated, 339287)
    assert changed_again is False

    show_dir = tmp_path / "魔神人生 弃子问天 (2026)"
    s2_dir = show_dir / "Season 02"
    s2_dir.mkdir(parents=True)
    nfo_path = show_dir / "tvshow.nfo"
    nfo_path.write_text(updated, encoding="utf-8")
    ident = read_entry_identity(nfo_path)
    assert ident is not None and ident.tmdb_id == 339287

    ep_s2 = s2_dir / "魔神人生 弃子问天 - S02E01.mp4"
    ep_s2.write_bytes(b"mp4")
    # 即使 TMDB 台账仅含第 1 季，显式 S02E01 仍被 MovieClaw resolve_units 正确接纳为 (2, 1)
    units = resolve_units([ep_s2], known_seasons={1})
    assert units[ep_s2].season == 2
    assert units[ep_s2].episode == 1


@pytest.mark.asyncio
async def test_multiseason_download_pins_tmdb_and_separate_season_reuses_dir(tmp_path: Path) -> None:
    engine, files, raw_dirs = _make_multi_season_engine(tmp_path)
    out_root = Path(files.path("plugin", "downloads"))
    engine._host_ops = _FakeHostOps(
        root=out_root,
        search_map={
            "美食发家记": [
                {
                    "title_ref": "tmdb:tv:778899",
                    "provider": "tmdb",
                    "external_id": "778899",
                    "media_type": "tv",
                    "title": "美食发家记",
                    "release_year": 2025,
                }
            ]
        },
    )

    res = await engine.start_seasons_download(
        [
            {"series_id": "sid_s1", "title": "美食发家记第一季"},
            {"series_id": "sid_s2", "title": "美食发家记2"},
        ],
        base_title="美食发家记",
    )
    assert res["ok"] is True
    tvshow_xml = (out_root / "美食发家记 (2025)" / "tvshow.nfo").read_text("utf-8")
    assert read_tvshow_nfo_tmdb_id(tvshow_xml) == 778899
    assert '<uniqueid type="tmdb" default="true">778899</uniqueid>' in tvshow_xml

    # 模拟后续单季下载第 2 季（上游年份 2026）：应自动复用已有「美食发家记 (2025)」目录与 tmdb_id
    meta_s2 = await engine.prepare_download_metadata("sid_s2")
    meta_s2.show_title = "美食发家记"
    await engine._adopt_existing_show_dir(meta_s2)
    assert meta_s2.year == 2025
    assert meta_s2.tmdb_id == 778899

    engine._proc = None
    await engine.stop()


def test_admin_repair_multiseason_merges_legacy_dirs_pins_tmdb_and_scans(tmp_path: Path) -> None:
    engine, files, _ = _make_multi_season_engine(tmp_path)
    out_root = Path(files.path("plugin", "downloads"))
    # 直接写模式用于完整测试重命名/清理目录
    engine.workspace_mode = "direct"
    engine._mirror_downloads = False
    engine._use_plugin_files_for_output = False
    engine.output_download_root = out_root
    out_root.mkdir(parents=True, exist_ok=True)

    # 场景 1：旧版按季拆散的两个目录（第一季 2025 + 第二季 2026）
    old_s1 = out_root / "旧剧第一季 (2025)"
    (old_s1 / "Season 01").mkdir(parents=True)
    (old_s1 / "tvshow.nfo").write_text(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<tvshow><title>旧剧</title><uniqueid type=\"hongguo\" default=\"true\">1001</uniqueid></tvshow>\n",
        encoding="utf-8",
    )
    (old_s1 / "poster.jpg").write_bytes(FAKE_JPEG_BYTES)
    (old_s1 / "season01-poster.jpg").write_bytes(FAKE_JPEG_BYTES)
    (old_s1 / "Season 01" / "旧剧第一季 - S01E01.mp4").write_bytes(b"ep1-s1")
    (old_s1 / "Season 01" / "旧剧第一季 - S01E01.nfo").write_text(
        "<episodedetails><localtitle>旧剧第一季</localtitle><season>1</season><episode>1</episode></episodedetails>",
        encoding="utf-8",
    )

    old_s2 = out_root / "旧剧第二季 (2026)"
    (old_s2 / "Season 01").mkdir(parents=True)
    (old_s2 / "season01-poster.jpg").write_bytes(FAKE_PNG_BYTES)
    (old_s2 / "Season 01" / "旧剧第二季 - S01E01.mp4").write_bytes(b"ep1-s2")
    (old_s2 / "Season 01" / "旧剧第二季 - S01E01.nfo").write_text(
        "<episodedetails><localtitle>旧剧第二季</localtitle><season>1</season><episode>1</episode></episodedetails>",
        encoding="utf-8",
    )

    # 场景 2：已在单目录多季但缺少 <tmdbid>（真实 NAS 3737 魔神人生复现）
    ms_dir = out_root / "魔神人生 弃子问天 (2026)"
    (ms_dir / "Season 01").mkdir(parents=True)
    (ms_dir / "Season 02").mkdir(parents=True)
    (ms_dir / "tvshow.nfo").write_text(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<tvshow>\n"
        "  <title>魔神人生:弃子问天</title>\n"
        "  <plot>叶秋本是拒北王失散的长子</plot>\n"
        '  <uniqueid type="hongguo" default="true">7692463987333532697</uniqueid>\n'
        "</tvshow>\n",
        encoding="utf-8",
    )

    host_ops = _FakeHostOps(
        root=out_root,
        search_map={
            "魔神人生 弃子问天": [
                {
                    "title_ref": "tmdb:tv:339287",
                    "provider": "tmdb",
                    "external_id": "339287",
                    "media_type": "tv",
                    "title": "魔神人生：弃子问天",
                    "release_year": None,
                }
            ],
            "旧剧": [
                {
                    "title_ref": "tmdb:tv:555666",
                    "provider": "tmdb",
                    "external_id": "555666",
                    "media_type": "tv",
                    "title": "旧剧",
                    "release_year": 2025,
                }
            ],
        },
    )
    engine._host_ops = host_ops

    app = FastAPI()
    member_router, admin_router = build_routers(engine, engine.settings)
    app.include_router(member_router)
    app.include_router(admin_router)

    with TestClient(app) as client:
        resp = client.post(
            "/admin/repair-multiseason",
            json={"merge_split_dirs": True, "trigger_scan": True},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert len(data["merged_dirs"]) == 2
        assert len(data["updated_nfos"]) == 2
        assert len(data["scans"]) == 1
        assert data["scans"][0]["library_id"] == 10

    # 验证旧版拆散目录已归并为一剧多季，旧目录已清理
    unified = out_root / "旧剧 (2025)"
    assert not old_s1.exists()
    assert not old_s2.exists()
    assert (unified / "Season 01" / "旧剧 - S01E01.mp4").read_bytes() == b"ep1-s1"
    assert (unified / "Season 02" / "旧剧 - S02E01.mp4").read_bytes() == b"ep1-s2"
    assert "<season>2</season>" in (unified / "Season 02" / "旧剧 - S02E01.nfo").read_text("utf-8")
    assert (unified / "season02-poster.jpg").read_bytes() == FAKE_PNG_BYTES
    assert read_tvshow_nfo_tmdb_id((unified / "tvshow.nfo").read_text("utf-8")) == 555666

    # 验证魔神人生 tvshow.nfo 已无损补齐 tmdbid=339287
    ms_nfo = (ms_dir / "tvshow.nfo").read_text("utf-8")
    assert read_tvshow_nfo_tmdb_id(ms_nfo) == 339287
    assert "叶秋本是拒北王失散的长子" in ms_nfo

    # 验证触发了 library.scan.start
    scan_calls = [args for op, args in host_ops.calls if op == "library.scan.start"]
    assert len(scan_calls) == 1
    assert set(scan_calls[0]["body"]["paths"]) == {str(unified), str(ms_dir)}

