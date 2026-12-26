"""红果短剧下载元数据、海报抓取、NFO 生成与 MovieClaw 扫库兼容性测试。"""

from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from hongguo_web import build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager
from hongguo_web.media_meta import (
    MetadataCollector,
    build_series_metadata,
    detect_image_ext,
    parse_show_and_season,
    render_episode_nfo,
    render_tvshow_nfo,
    sanitize_filename,
)

# 构造合法的最小 JPEG / PNG 魔数测试载荷（>= 64 字节）
FAKE_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\xaa" * 128) + b"\xff\xd9"
FAKE_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 128)


class FakeStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str, *, scope: str = "global", default: Any = None) -> Any:
        return self.data.get(key, default)

    async def set(
        self, key: str, value: Any, *, scope: str = "global", secret: bool = False
    ) -> None:
        self.data[key] = value


class FakeFiles:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, alias: str, *parts: str) -> str:
        assert alias == "plugin"
        return str(self.root.joinpath(*parts))

    async def makedirs(self, path: str) -> None:
        Path(path).mkdir(parents=True, exist_ok=True)

    async def open(self, path: str, mode: str = "rb") -> Any:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p.open(mode)

    async def listdir(self, path: str) -> list[str]:
        p = Path(path)
        return sorted(entry.name for entry in p.iterdir()) if p.is_dir() else []


class FakeHealth:
    async def ok(self, key: str, message: str = "") -> None:
        return None

    async def degraded(self, key: str, message: str, *, action_href: str | None = None) -> None:
        return None


def _sample_episodes_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "meta": {
            "series_id": "7621200213801176126",
            "title": "万妖图录传第一季",
            "abstract": "少年意外觉醒万妖图录，开启斩妖除魔与逆袭之路 & 守护苍生。",
            "copyright": "红果自制剧场",
            "episode_cnt": 81,
            "status": "完结",
            "create_time": 1774448951,  # 2026-03-25
            "cover": "https://p3-reading-sign.fqnovelpic.com/poster.jpeg",
            "category": ["奇幻脑洞", "古风"],
            "tags": ["热血", "奇幻脑洞"],
            "celebrities": [
                {"name": "张三", "role": "林凡", "avatar": "https://img.example/a1.jpg"},
                {"name": "李四", "role": "苏瑶"},
            ],
        },
        "episodes": [
            {
                "index": 1,
                "vid": "7621226646028160024",
                "title": "初入妖界",
                "duration": 149,
                "cover": "https://p3.byteimg.com/ep1.jpeg",
            },
            {
                "index": 2,
                "vid": "7621226646028160025",
                "title": "",
                "duration": 180,
                "cover": "https://p3.byteimg.com/ep2.jpeg",
            },
        ],
    }


def test_parse_show_and_season_and_sanitize() -> None:
    assert parse_show_and_season("万妖图录传第一季") == ("万妖图录传", 1)
    assert parse_show_and_season("逆袭归来 第2季") == ("逆袭归来", 2)
    assert parse_show_and_season("霸总归来 第十二部") == ("霸总归来", 12)
    assert parse_show_and_season("Short Drama Season 3") == ("Short Drama", 3)
    assert parse_show_and_season("普通短剧") == ("普通短剧", 1)
    assert sanitize_filename('a/b:c*?"<>|d. ') == "a b c d"


def test_detect_image_ext() -> None:
    assert detect_image_ext(FAKE_JPEG_BYTES) == ".jpg"
    assert detect_image_ext(FAKE_PNG_BYTES) == ".png"
    assert detect_image_ext(b"RIFF\x24\x00\x00\x00WEBP" + (b"\x00" * 100)) == ".webp"
    assert detect_image_ext(b"<html><body>403 Forbidden</body></html>" * 4) is None
    assert detect_image_ext(b"\xff\xd8\xff\xd9") is None  # 过小无效


def test_metadata_collector_merges_and_builds_nfo() -> None:
    collector = MetadataCollector()
    collector.ingest_response(
        "/rank",
        {
            "items": [
                {
                    "series_id": "7621200213801176126",
                    "title": "万妖图录传第一季",
                    "abstract": "榜单简介",
                    "cover": "https://p3.example/rank-cover.jpg",
                }
            ]
        },
    )
    collector.ingest_response(
        "/share/resolve",
        {
            "series_id": "7621200213801176126",
            "title": "万妖图录传第一季",
            "tags": ["仙侠"],
        },
    )

    meta = build_series_metadata(
        "7621200213801176126",
        episodes_payload=_sample_episodes_payload(),
        cached_hints=collector.get("7621200213801176126"),
    )
    assert meta.show_title == "万妖图录传"
    assert meta.season == 1
    assert meta.year == 2026
    assert meta.premiered == "2026-03-25"
    assert meta.show_dir_name == "万妖图录传 (2026)"
    assert meta.season_dir_name == "Season 01"
    assert meta.episode_stem(1) == "万妖图录传 - S01E01"
    assert meta.genres == ["奇幻脑洞", "古风", "热血"]
    assert meta.studios == ["红果自制剧场"]
    assert len(meta.actors) == 2

    tv_nfo_with_poster = render_tvshow_nfo(meta, poster_filename="poster.jpg")
    tv_root = ET.fromstring(tv_nfo_with_poster)
    assert tv_root.tag == "tvshow"
    assert tv_root.findtext("title") == "万妖图录传"
    assert tv_root.findtext("year") == "2026"
    assert tv_root.findtext("premiered") == "2026-03-25"
    assert tv_root.findtext("thumb") == "poster.jpg"
    assert tv_root.find("tmdbid") is None

    # 海报不可用时绝不写空 <thumb> 引用
    tv_nfo_no_poster = render_tvshow_nfo(meta, poster_filename=None)
    tv_root_no_poster = ET.fromstring(tv_nfo_no_poster)
    assert tv_root_no_poster.find("thumb") is None

    ep1_nfo = render_episode_nfo(meta, 1)
    ep1_root = ET.fromstring(ep1_nfo)
    assert ep1_root.tag == "episodedetails"
    assert ep1_root.find("title") is None
    assert ep1_root.findtext("localtitle") == "万妖图录传"
    assert ep1_root.findtext("showtitle") == "万妖图录传"
    assert ep1_root.findtext("outline") == "初入妖界"
    assert ep1_root.findtext("season") == "1"
    assert ep1_root.findtext("episode") == "1"
    assert ep1_root.findtext("aired") == "2026-03-25"
    assert ep1_root.findtext("runtime") == "2"

    ep2_nfo = render_episode_nfo(meta, 2)
    ep2_root = ET.fromstring(ep2_nfo)
    assert ep2_root.find("title") is None
    assert ep2_root.findtext("localtitle") == "万妖图录传"


def test_generated_layout_compatible_with_movieclaw_scanner(tmp_path: Path) -> None:
    """用 MovieClaw 真实扫描器 NFO/海报/本地识别函数验证生成的目录与文件。"""
    from movieclaw_api.services.library.artwork import find_artwork
    from movieclaw_api.services.library.local_identity import build_local_identity
    from movieclaw_api.services.library.nfo import (
        read_entry_identity,
        read_entry_metadata,
        read_episode_metadata,
    )
    from movieclaw_media.models import MediaKind

    meta = build_series_metadata("7621200213801176126", episodes_payload=_sample_episodes_payload())
    lib_root = tmp_path / "downloads"
    show_dir = lib_root / meta.show_dir_name
    season_dir = show_dir / meta.season_dir_name
    season_dir.mkdir(parents=True)

    poster_path = show_dir / "poster.jpg"
    poster_path.write_bytes(FAKE_JPEG_BYTES)
    (show_dir / "season01-poster.jpg").write_bytes(FAKE_JPEG_BYTES)
    tvshow_nfo = show_dir / "tvshow.nfo"
    tvshow_nfo.write_text(render_tvshow_nfo(meta, poster_filename="poster.jpg"), encoding="utf-8")

    ep1_mp4 = season_dir / f"{meta.episode_stem(1)}.mp4"
    ep2_mp4 = season_dir / f"{meta.episode_stem(2)}.mp4"
    ep1_mp4.write_bytes(b"mp4-1")
    ep2_mp4.write_bytes(b"mp4-2")
    ep1_nfo = ep1_mp4.with_suffix(".nfo")
    ep2_nfo = ep2_mp4.with_suffix(".nfo")
    ep1_poster = season_dir / f"{meta.episode_stem(1)}-poster.jpg"
    ep1_poster.write_bytes(FAKE_JPEG_BYTES)
    ep1_nfo.write_text(render_episode_nfo(meta, 1), encoding="utf-8")
    ep2_nfo.write_text(render_episode_nfo(meta, 2), encoding="utf-8")

    entry_id = read_entry_identity(tvshow_nfo)
    assert entry_id is not None
    assert entry_id.kind is MediaKind.TV
    assert entry_id.tmdb_id is None

    entry_meta = read_entry_metadata(tvshow_nfo)
    assert entry_meta is not None and entry_meta.has_content()
    assert "万妖图录" in (entry_meta.plot or "")
    assert "奇幻脑洞" in entry_meta.genres
    assert [a.name for a in entry_meta.actors] == ["张三", "李四"]

    parsed_ep1 = read_episode_metadata(ep1_nfo)
    assert parsed_ep1 is not None
    assert parsed_ep1.title is None
    assert parsed_ep1.season == 1
    assert parsed_ep1.episode == 1
    assert parsed_ep1.aired == "2026-03-25"

    # 详情页（media_kind="tv"）取剧根目录 poster.jpg
    found_poster = find_artwork(show_dir, "poster", [ep1_mp4, ep2_mp4], media_kind="tv")
    assert found_poster == poster_path
    # 海报墙本地缩略图（thumbs.py: find_artwork(video.parent, "poster", [video])）命中首集 -poster.jpg
    found_thumb_poster = find_artwork(season_dir, "poster", [ep1_mp4])
    assert found_thumb_poster == ep1_poster

    local_id1 = build_local_identity(
        library_id=10,
        kind=MediaKind.TV,
        root=lib_root,
        file=ep1_mp4,
        spec=None,
        scraped=True,
    )
    local_id2 = build_local_identity(
        library_id=10,
        kind=MediaKind.TV,
        root=lib_root,
        file=ep2_mp4,
        spec=None,
        scraped=True,
    )
    assert local_id1.external_id == local_id2.external_id
    # 绝不带「- 第N集」污染整部剧标题
    assert local_id1.title == "万妖图录传"
    assert local_id2.title == "万妖图录传"
    assert local_id1.from_nfo is True
    assert local_id1.year == 2026
    assert "奇幻脑洞" in local_id1.genres


def _make_mock_engine(
    tmp_path: Path,
    *,
    settings: Settings,
    isolated: bool,
    img_bytes: bytes | None,
) -> tuple[EngineManager, FakeFiles]:
    files = FakeFiles(tmp_path / "plugin-private")
    engine = EngineManager(
        settings,
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.meta"),
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/episodes":
            return httpx.Response(200, json=_sample_episodes_payload())
        if request.url.path == "/img":
            if img_bytes is None:
                return httpx.Response(502, text="<html>upstream failed</html>")
            return httpx.Response(200, content=img_bytes, headers={"content-type": "image/jpeg"})
        return httpx.Response(404, json={"error": "not found"})

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), trust_env=False)
    engine.port = 18080
    engine.api_key = "hg_test"

    # 伪装一个存活的子进程对象使 engine.running 为 True
    class _AliveProc:
        returncode = None
        pid = 99999

    engine._proc = _AliveProc()  # type: ignore[assignment]
    if isolated:
        engine.workspace_mode = "isolated"
        engine.work_dir = tmp_path / "iso-runtime"
        engine.download_dir = engine.work_dir / "downloads"
        engine.raw_download_dir = (
            engine.work_dir / "raw-downloads" if settings.generate_media_metadata else engine.download_dir
        )
        engine._mirror_downloads = True
    else:
        engine.workspace_mode = "direct"
        engine.work_dir = tmp_path / "plugin-private" / "runtime"
        engine.download_dir = tmp_path / "plugin-private" / "downloads"
        engine.raw_download_dir = (
            engine.work_dir / "raw-downloads" if settings.generate_media_metadata else engine.download_dir
        )
        engine._mirror_downloads = False
    engine.work_dir.mkdir(parents=True, exist_ok=True)
    engine.download_dir.mkdir(parents=True, exist_ok=True)
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)
    return engine, files


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [False, True])
async def test_sync_download_task_generates_tv_layout_poster_and_nfo(
    tmp_path: Path, isolated: bool
) -> None:
    engine, files = _make_mock_engine(
        tmp_path,
        settings=Settings(generate_media_metadata=True),
        isolated=isolated,
        img_bytes=FAKE_JPEG_BYTES,
    )
    raw_dir = engine.raw_download_dir / "万妖图录传第一季"  # type: ignore[operator]
    raw_dir.mkdir(parents=True)
    (raw_dir / "第1集.mp4").write_bytes(b"video-ep-1")
    (raw_dir / "第2集.mp4").write_bytes(b"video-ep-2")
    # 混入非视频或半成品文件，验证绝不当普通下载视频重复处理
    (raw_dir / "第3集.mp4.part").write_bytes(b"half")
    (raw_dir / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
    (raw_dir / "poster.jpg").write_bytes(FAKE_JPEG_BYTES)

    meta = await engine.prepare_download_metadata("7621200213801176126")
    engine.register_download_task("dl_test_1", meta)

    payload = {
        "ok": True,
        "task": {
            "id": "dl_test_1",
            "series_id": "7621200213801176126",
            "title": "万妖图录传第一季",
            "dir": str(raw_dir),
            "total": 2,
            "done": 2,
            "status": "done",
        },
    }
    enriched = await engine.sync_download_task(payload)
    mm = enriched["task"]["media_metadata"]
    assert mm["enabled"] is True
    assert mm["poster"] == "poster.jpg"
    assert mm["tvshow_nfo"] == "tvshow.nfo"
    assert mm["episodes_synced"] == [1, 2]

    out_root = Path(files.path("plugin", "downloads"))
    show_dir = out_root / "万妖图录传 (2026)"
    season_dir = show_dir / "Season 01"

    assert (show_dir / "poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    assert (show_dir / "season01-poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    assert (show_dir / "tvshow.nfo").is_file()
    assert (season_dir / "万妖图录传 - S01E01.mp4").read_bytes() == b"video-ep-1"
    assert (season_dir / "万妖图录传 - S01E02.mp4").read_bytes() == b"video-ep-2"
    assert (season_dir / "万妖图录传 - S01E01.nfo").is_file()
    assert (season_dir / "万妖图录传 - S01E02.nfo").is_file()
    assert (season_dir / "万妖图录传 - S01E01-poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    # 确认没有把半成品或原始第N集留在最终库目录
    assert not list(out_root.rglob("第*集.mp4"))
    assert not list(out_root.rglob("*.part"))
    # 原始暂存视频已被清理
    assert not (raw_dir / "第1集.mp4").exists()
    assert not (raw_dir / "第2集.mp4").exists()

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_poster_fetch_failure_leaves_no_empty_file_or_ref(tmp_path: Path) -> None:
    engine, files = _make_mock_engine(
        tmp_path,
        settings=Settings(generate_media_metadata=True),
        isolated=True,
        img_bytes=None,
    )
    raw_dir = engine.raw_download_dir / "万妖图录传第一季"  # type: ignore[operator]
    raw_dir.mkdir(parents=True)
    (raw_dir / "第1集.mp4").write_bytes(b"video-ep-1")

    payload = {
        "ok": True,
        "task": {
            "id": "dl_no_poster",
            "series_id": "7621200213801176126",
            "title": "万妖图录传第一季",
            "dir": str(raw_dir),
            "total": 1,
            "done": 1,
            "status": "done",
        },
    }
    enriched = await engine.sync_download_task(payload)
    assert enriched["task"]["media_metadata"]["poster"] is None

    show_dir = Path(files.path("plugin", "downloads", "万妖图录传 (2026)"))
    assert not list(show_dir.glob("poster.*"))
    assert not list(show_dir.glob("season*-poster.*"))
    tv_root = ET.fromstring((show_dir / "tvshow.nfo").read_text("utf-8"))
    assert tv_root.find("thumb") is None

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_toggle_off_skips_poster_and_nfo(tmp_path: Path) -> None:
    engine, files = _make_mock_engine(
        tmp_path,
        settings=Settings(generate_media_metadata=False),
        isolated=True,
        img_bytes=FAKE_JPEG_BYTES,
    )
    raw_dir = engine.raw_download_dir / "万妖图录传第一季"  # type: ignore[operator]
    raw_dir.mkdir(parents=True)
    (raw_dir / "第1集.mp4").write_bytes(b"video-ep-1")
    (raw_dir / "poster.jpg").write_bytes(FAKE_JPEG_BYTES)
    (raw_dir / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")

    payload = {
        "ok": True,
        "task": {
            "id": "dl_off",
            "series_id": "7621200213801176126",
            "title": "万妖图录传第一季",
            "dir": str(raw_dir),
            "total": 1,
            "done": 1,
            "status": "done",
        },
    }
    enriched = await engine.sync_download_task(payload)
    assert enriched["task"]["media_metadata"] == {"enabled": False}

    out_dir = Path(files.path("plugin", "downloads", "万妖图录传第一季"))
    assert (out_dir / "第1集.mp4").read_bytes() == b"video-ep-1"
    assert not (out_dir / "poster.jpg").exists()
    assert not (out_dir / "tvshow.nfo").exists()

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_router_download_start_captures_metadata_and_background_watcher(
    tmp_path: Path,
) -> None:
    """端到端测试：POST /download/task 捕获元数据并拉起后台整理器，不依赖前端轮询也能落盘海报和 NFO。"""
    settings = Settings(generate_media_metadata=True)
    files = FakeFiles(tmp_path / "plugin-private")
    engine = EngineManager(
        settings,
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.router"),
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-runtime"
    engine.download_dir = engine.work_dir / "downloads"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine._mirror_downloads = True
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)
    raw_series = engine.raw_download_dir / "万妖图录传第一季"
    raw_series.mkdir(parents=True, exist_ok=True)

    polls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.url.path == "/episodes":
            return httpx.Response(200, json=_sample_episodes_payload())
        if request.url.path == "/img":
            return httpx.Response(200, content=FAKE_PNG_BYTES, headers={"content-type": "image/png"})
        if request.url.path == "/download/task" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "task": {
                        "id": "dl_bg_1",
                        "series_id": "7621200213801176126",
                        "title": "万妖图录传第一季",
                        "dir": str(raw_series),
                        "total": 1,
                        "done": 0,
                        "status": "running",
                    },
                },
            )
        if request.url.path == "/download/task" and request.method == "GET":
            polls += 1
            (raw_series / "第1集.mp4").write_bytes(b"bg-video-1")
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "task": {
                        "id": "dl_bg_1",
                        "series_id": "7621200213801176126",
                        "title": "万妖图录传第一季",
                        "dir": str(raw_series),
                        "total": 1,
                        "done": 1,
                        "status": "done",
                    },
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    class _AliveProc:
        returncode = None
        pid = 88888

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), trust_env=False)
    engine.port = 18081
    engine.api_key = "hg_test"
    engine._proc = _AliveProc()  # type: ignore[assignment]

    app = FastAPI()
    member, admin = build_routers(engine, settings)
    app.include_router(member)
    app.include_router(admin)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
        resp = await client.post(
            "/download/task",
            json={"series_id": "7621200213801176126", "start": 1, "end": 1},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task"]["media_metadata"]["show_title"] == "万妖图录传"

        # 等待后台 watcher 跑完（无需客户端再发 GET /download/task）
        watcher = engine._download_watchers.get("dl_bg_1")
        assert watcher is not None
        await asyncio.wait_for(watcher, timeout=5.0)

    assert polls >= 1
    show_dir = Path(files.path("plugin", "downloads", "万妖图录传 (2026)"))
    season_dir = show_dir / "Season 01"
    assert (show_dir / "poster.png").read_bytes() == FAKE_PNG_BYTES
    assert (show_dir / "tvshow.nfo").is_file()
    assert (season_dir / "万妖图录传 - S01E01.mp4").read_bytes() == b"bg-video-1"
    assert (season_dir / "万妖图录传 - S01E01.nfo").is_file()
    assert (season_dir / "万妖图录传 - S01E01-poster.png").read_bytes() == FAKE_PNG_BYTES

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_repair_show_metadata_rewrites_existing_nfos_and_first_episode_poster(
    tmp_path: Path,
) -> None:
    """验证 POST /admin/repair-metadata 原地修复已有剧集目录的旧版 NFO 与首集海报，不碰视频与其他剧。"""
    engine, files = _make_mock_engine(
        tmp_path,
        settings=Settings(generate_media_metadata=True),
        isolated=True,
        img_bytes=FAKE_JPEG_BYTES,
    )
    out_root = Path(files.path("plugin", "downloads"))
    show_dir = out_root / "万妖图录传 (2026)"
    season_dir = show_dir / "Season 01"
    season_dir.mkdir(parents=True)
    # 模拟旧版污染的分集 NFO（含「- 第1集」的 <title>）且缺少首集 -poster.jpg
    (season_dir / "万妖图录传 - S01E01.mp4").write_bytes(b"orig-mp4-1")
    (season_dir / "万妖图录传 - S01E02.mp4").write_bytes(b"orig-mp4-2")
    (season_dir / "万妖图录传 - S01E01.nfo").write_text(
        "<episodedetails><title>万妖图录传 - 第1集</title></episodedetails>", encoding="utf-8"
    )
    # 另一部剧，确保不受任何影响
    other_nfo = out_root / "其他剧 (2025)" / "tvshow.nfo"
    other_nfo.parent.mkdir(parents=True)
    other_nfo.write_text("<tvshow><title>其他剧</title></tvshow>", encoding="utf-8")

    app = FastAPI()
    member, admin = build_routers(engine, engine.settings)
    app.include_router(member)
    app.include_router(admin)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
        resp = await client.post("/admin/repair-metadata", json={"series_id": "7621200213801176126"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["mp4_count"] == 2
        assert body["rewritten_episode_nfos"] == 2
        assert body["first_episode_poster"] == "万妖图录传 - S01E01-poster.jpg"

    assert (season_dir / "万妖图录传 - S01E01.mp4").read_bytes() == b"orig-mp4-1"
    assert (season_dir / "万妖图录传 - S01E01-poster.jpg").read_bytes() == FAKE_JPEG_BYTES
    ep1_root = ET.fromstring((season_dir / "万妖图录传 - S01E01.nfo").read_text("utf-8"))
    assert ep1_root.find("title") is None
    assert ep1_root.findtext("localtitle") == "万妖图录传"
    assert other_nfo.read_text("utf-8") == "<tvshow><title>其他剧</title></tvshow>"

    engine._proc = None
    await engine.stop()
