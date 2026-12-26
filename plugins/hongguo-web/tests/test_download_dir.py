"""自定义下载目录（PLUGIN_FILES 隔离授权写入、禁静默回落）与下拉选择器接口测试。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from hongguo_web import build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager

FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\xaa" * 128) + b"\xff\xd9"


class FakeStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str, *, scope: str = "global", default: Any = None) -> Any:
        return self.data.get(key, default)

    async def set(
        self, key: str, value: Any, *, scope: str = "global", secret: bool = False
    ) -> None:
        self.data[key] = value


class ScopedFakeFiles:
    """模拟宿主 PLUGIN_FILES：仅放行 plugin 私有目录与显式授权的根目录。"""

    def __init__(self, private_root: Path, allowed_roots: list[Path]) -> None:
        self.private_root = private_root.resolve()
        self.allowed_roots = [self.private_root, *[p.resolve() for p in allowed_roots]]

    def _check(self, raw: str) -> Path:
        p = Path(raw).resolve()
        for root in self.allowed_roots:
            if p == root or p.is_relative_to(root):
                return p
        raise PermissionError(f"插件 hongguo-web 没有获得访问 {raw} 的授权")

    def path(self, alias: str, *parts: str) -> str:
        assert alias == "plugin"
        return str(self.private_root.joinpath(*parts))

    async def makedirs(self, path: str) -> None:
        real = self._check(path)
        real.mkdir(parents=True, exist_ok=True)

    async def open(self, path: str, mode: str = "rb") -> Any:
        real = self._check(path)
        real.parent.mkdir(parents=True, exist_ok=True)
        return real.open(mode)


class FakeHealth:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    async def ok(self, key: str, message: str = "") -> None:
        self.events.append(("ok", key, message))

    async def degraded(self, key: str, message: str, *, action_href: str | None = None) -> None:
        self.events.append(("degraded", key, message))


class FakeHostOps:
    def __init__(self, libraries: list[dict[str, Any]]) -> None:
        self._libraries = libraries

    async def call(self, op: str, args: dict[str, Any] | None = None) -> Any:
        if op == "library.list":
            return {"data": self._libraries}
        raise RuntimeError(f"unexpected op: {op}")


def _attach_fake_node(engine: EngineManager, raw_series: Path) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/episodes":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "meta": {
                        "series_id": "9001",
                        "title": "测试漫剧第一季",
                        "abstract": "简介",
                        "create_time": 1774448951,
                        "cover": "https://img.example/poster.jpg",
                        "category": ["奇幻"],
                    },
                    "episodes": [{"index": 1, "vid": "v1", "duration": 120}],
                },
            )
        if request.url.path == "/img":
            return httpx.Response(200, content=FAKE_JPEG, headers={"content-type": "image/jpeg"})
        if request.url.path == "/download/task" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "task": {
                        "id": "dl_custom_1",
                        "series_id": "9001",
                        "title": "测试漫剧第一季",
                        "dir": str(raw_series),
                        "total": 1,
                        "done": 1,
                        "status": "done",
                    },
                },
            )
        return httpx.Response(404)

    class _AliveProc:
        returncode = None
        pid = 54321

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), trust_env=False)
    engine.port = 18090
    engine.api_key = "hg_test"
    engine._proc = _AliveProc()  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_isolated_custom_download_dir_writes_via_plugin_files(tmp_path: Path) -> None:
    """隔离模式下配置已授权的媒体库目录（如 /media/manju），下载产物必须落盘到该目录而非插件私有目录。"""
    private_root = tmp_path / "plugin-private"
    custom_lib_root = tmp_path / "media-manju"
    custom_lib_root.mkdir(parents=True)

    files = ScopedFakeFiles(private_root, allowed_roots=[custom_lib_root])
    settings = Settings(download_dir=str(custom_lib_root), generate_media_metadata=True)
    engine = EngineManager(
        settings,
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.dir"),
    )
    # 强制模拟 Docker uid 65534 隔离工作模式
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-work"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine._default_download_root = Path(files.path("plugin", "downloads"))
    engine.download_dir = engine.work_dir / "downloads"
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)

    resolved, err = await engine.resolve_output_download_dir()
    assert err is None
    assert resolved == custom_lib_root
    assert engine._use_plugin_files_for_output is True

    raw_series = engine.raw_download_dir / "测试漫剧第一季"
    raw_series.mkdir(parents=True)
    (raw_series / "第1集.mp4").write_bytes(b"hq-mp4-data")
    _attach_fake_node(engine, raw_series)

    payload = await engine.sync_download_task(
        {
            "ok": True,
            "task": {
                "id": "dl_custom_1",
                "series_id": "9001",
                "title": "测试漫剧第一季",
                "dir": str(raw_series),
                "total": 1,
                "done": 1,
                "status": "done",
            },
        }
    )

    show_dir = custom_lib_root / "测试漫剧 (2026)"
    assert payload["task"]["dir"] == str(show_dir)
    assert (show_dir / "poster.jpg").read_bytes() == FAKE_JPEG
    assert (show_dir / "tvshow.nfo").is_file()
    assert (show_dir / "Season 01" / "测试漫剧 - S01E01.mp4").read_bytes() == b"hq-mp4-data"
    assert (show_dir / "Season 01" / "测试漫剧 - S01E01.nfo").is_file()
    # 确认没有写进插件私有目录
    assert not (private_root / "downloads" / "测试漫剧 (2026)").exists()

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_unauthorized_custom_download_dir_rejects_without_silent_fallback(
    tmp_path: Path,
) -> None:
    """自定义目录既未获 PLUGIN_FILES 授权又不可直写时，POST /download/task 必须返回 400 明确报错，绝不静默落回插件目录。"""
    private_root = tmp_path / "plugin-private"
    # 创建一个只读父目录模拟不可直写且未获授权的路径
    locked_parent = tmp_path / "locked"
    locked_parent.mkdir()
    locked_parent.chmod(0o555)
    forbidden = locked_parent / "ungranted"

    try:
        files = ScopedFakeFiles(private_root, allowed_roots=[])
        health = FakeHealth()
        settings = Settings(download_dir=str(forbidden))
        engine = EngineManager(
            settings,
            store=FakeStore(),
            files=files,
            health=health,
            logger=logging.getLogger("test.hongguo.dir.err"),
        )
        engine.workspace_mode = "isolated"
        engine.work_dir = tmp_path / "iso-work"
        engine.raw_download_dir = engine.work_dir / "raw-downloads"
        engine._default_download_root = Path(files.path("plugin", "downloads"))
        engine.raw_download_dir.mkdir(parents=True, exist_ok=True)
        _attach_fake_node(engine, engine.raw_download_dir / "unused")

        app = FastAPI()
        member, admin = build_routers(engine, settings)
        app.include_router(member)
        app.include_router(admin)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
            resp = await client.post("/download/task", json={"series_id": "9001", "start": 1, "end": 1})
            assert resp.status_code == 400
            assert "不可写或未获授权" in resp.json()["detail"]

            st = await client.get("/admin/status")
            assert st.status_code == 200
            eng_st = st.json()["engine"]
            assert eng_st["download_dir_via"] == "invalid"
            assert eng_st["download_dir_error"] is not None

        assert any(kind == "degraded" and key == "download_dir" for kind, key, _ in health.events)
        engine._proc = None
        await engine.stop()
    finally:
        locked_parent.chmod(0o755)


@pytest.mark.asyncio
async def test_download_dir_dropdown_list_and_switch_persists(tmp_path: Path) -> None:
    """测试 GET /download/dirs 枚举媒体库候选 + PUT /download/dir 立即切换并持久化。"""
    private_root = tmp_path / "plugin-private"
    lib_tv = tmp_path / "media-manju"
    lib_movie = tmp_path / "media-movie"
    lib_unwritable_parent = tmp_path / "locked-lib"
    lib_tv.mkdir(parents=True)
    lib_movie.mkdir(parents=True)
    lib_unwritable_parent.mkdir(parents=True)
    lib_unwritable_parent.chmod(0o555)
    lib_blocked = lib_unwritable_parent / "denied"

    try:
        store = FakeStore()
        files = ScopedFakeFiles(private_root, allowed_roots=[lib_tv, lib_movie])
        host_ops = FakeHostOps(
            [
                {"id": 1, "name": "华语电影", "kind": "movie", "root_paths": [str(lib_movie)]},
                {"id": 10, "name": "红果短剧", "kind": "tv", "root_paths": [str(lib_tv)]},
                {"id": 11, "name": "无权目录", "kind": "tv", "root_paths": [str(lib_blocked)]},
            ]
        )
        settings = Settings(download_dir="")
        engine = EngineManager(
            settings,
            store=store,
            files=files,
            health=FakeHealth(),
            logger=logging.getLogger("test.hongguo.picker"),
            host_ops=host_ops,
        )
        app = FastAPI()
        member, _ = build_routers(engine, settings)
        app.include_router(member)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
            r = await client.get("/download/dirs")
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True
            assert body["current"] == ""
            paths = [o["path"] for o in body["options"]]
            # 插件默认目录排第一，其余可写目录按路径排序，无权目录不出现
            assert paths == ["", str(lib_tv), str(lib_movie)]
            assert str(lib_tv) in body["options"][1]["label"]

            # 切换到 /media-manju 立即生效并持久化
            r2 = await client.put("/download/dir", json={"path": str(lib_tv)})
            assert r2.status_code == 200
            body2 = r2.json()
            assert body2["current"] == str(lib_tv)
            assert body2["effective_path"] == str(lib_tv)
            assert body2["error"] is None

            # 尝试切换未授权目录返回 400 且不破坏当前选中项
            r3 = await client.put("/download/dir", json={"path": str(lib_blocked)})
            assert r3.status_code == 400
            r4 = await client.get("/download/dirs")
            assert r4.json()["current"] == str(lib_tv)

        await engine.stop()

        # 模拟重启（Settings.download_dir 未变）：应保留用户在下拉框选中的目录
        engine2 = EngineManager(
            Settings(download_dir=""),
            store=store,
            files=files,
            health=FakeHealth(),
            logger=logging.getLogger("test.hongguo.picker2"),
            host_ops=host_ops,
        )
        resolved2, err2 = await engine2.resolve_output_download_dir()
        assert err2 is None
        assert resolved2 == lib_tv
        await engine2.stop()

        # 模拟用户在设置页改了 download_dir：应以设置页新值为准
        engine3 = EngineManager(
            Settings(download_dir=str(lib_movie)),
            store=store,
            files=files,
            health=FakeHealth(),
            logger=logging.getLogger("test.hongguo.picker3"),
            host_ops=host_ops,
        )
        resolved3, err3 = await engine3.resolve_output_download_dir()
        assert err3 is None
        assert resolved3 == lib_movie
        await engine3.stop()
    finally:
        lib_unwritable_parent.chmod(0o755)


def test_settings_schema_has_single_clean_download_dir_and_picker_page() -> None:
    """确认宿主设置页仅保留单一干净的 download_dir（无多档策略），并提供独立目录浏览器页面。"""
    from movieclaw_sdk.config_schema import describe_config

    desc = describe_config(Settings)
    props = desc["schema"]["properties"]
    assert "download_target" not in props
    assert "download_dir" in props
    assert props["download_dir"]["title"] == "下载保存目录"
    assert "/apps/hongguo-web/settings.html" in props["download_dir"]["description"]

    settings_html = Path(__file__).resolve().parent.parent / "web" / "settings.html"
    assert settings_html.is_file()
    html_text = settings_html.read_text("utf-8")
    assert "/api/v1/fs/browse" in html_text
    assert "/download/dir/check" in html_text
    assert "/api/v1/app/plugins/hongguo-web/settings" in html_text


@pytest.mark.asyncio
async def test_download_dir_check_endpoint_supports_subdirectories_and_rejects_ungranted(
    tmp_path: Path,
) -> None:
    """验证 GET /download/dir/check 只读校验任意子目录可写性，且不污染当前生效目录。"""
    private_root = tmp_path / "plugin-private"
    granted_root = tmp_path / "media-manju"
    sub_dir = granted_root / "custom-sub"
    sub_dir.mkdir(parents=True)
    locked_parent = tmp_path / "locked-check"
    locked_parent.mkdir(parents=True)
    locked_parent.chmod(0o555)
    blocked = locked_parent / "nope"

    try:
        files = ScopedFakeFiles(private_root, allowed_roots=[granted_root])
        settings = Settings(download_dir=str(granted_root))
        engine = EngineManager(
            settings,
            store=FakeStore(),
            files=files,
            health=FakeHealth(),
            logger=logging.getLogger("test.hongguo.check"),
        )
        engine.workspace_mode = "isolated"
        engine.work_dir = tmp_path / "iso-work"
        engine.raw_download_dir = engine.work_dir / "raw-downloads"
        engine._default_download_root = Path(files.path("plugin", "downloads"))
        engine.raw_download_dir.mkdir(parents=True, exist_ok=True)
        await engine.resolve_output_download_dir()

        app = FastAPI()
        member, _ = build_routers(engine, settings)
        app.include_router(member)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
            # 1) 已授权目录下的子目录可写
            r_sub = await client.get("/download/dir/check", params={"path": str(sub_dir)})
            assert r_sub.status_code == 200
            assert r_sub.json()["writable"] is True
            assert r_sub.json()["via"] == "plugin_files"

            # 2) 未授权目录返回 writable=False 且给出明确中文说明，且不改变当前生效路径
            r_bad = await client.get("/download/dir/check", params={"path": str(blocked)})
            assert r_bad.status_code == 200
            assert r_bad.json()["writable"] is False
            assert "无写入权限" in r_bad.json()["error"]
            assert engine.output_download_root == granted_root
            assert engine.download_dir_error is None

            # 3) 选中该子目录并保存
            r_set = await client.put("/download/dir", json={"path": str(sub_dir)})
            assert r_set.status_code == 200
            assert r_set.json()["current"] == str(sub_dir)
            assert r_set.json()["effective_path"] == str(sub_dir)
        await engine.stop()
    finally:
        locked_parent.chmod(0o755)


@pytest.mark.asyncio
async def test_video_kind_library_still_organizes_tree_and_emits_notice(tmp_path: Path) -> None:
    """即使目标目录在 MovieClaw 里建为「其他（video）」库，下载产物仍严格按剧目录/Season 01 落盘不平铺，且 check 返回清晰提示。"""
    private_root = tmp_path / "plugin-private"
    video_lib_root = tmp_path / "media-manju"
    tv_lib_root = tmp_path / "media-tv"
    video_lib_root.mkdir(parents=True)
    tv_lib_root.mkdir(parents=True)

    files = ScopedFakeFiles(private_root, allowed_roots=[video_lib_root, tv_lib_root])
    host_ops = FakeHostOps(
        [
            {"id": 10, "name": "漫剧", "kind": "video", "root_paths": [str(video_lib_root)]},
            {"id": 4, "name": "华语剧集", "kind": "tv", "root_paths": [str(tv_lib_root)]},
        ]
    )
    settings = Settings(download_dir=str(video_lib_root), generate_media_metadata=True)
    engine = EngineManager(
        settings,
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.video_kind"),
        host_ops=host_ops,
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-work"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine._default_download_root = Path(files.path("plugin", "downloads"))
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)

    # 1) check 接口对「其他（video）」库返回可写 + 友好提示，对「剧集（tv）」库不提示
    chk_video = await engine.check_download_dir(str(video_lib_root))
    assert chk_video["writable"] is True
    assert chk_video["notice"] and "其他" in chk_video["notice"] and "剧集" in chk_video["notice"]
    chk_tv = await engine.check_download_dir(str(tv_lib_root))
    assert chk_tv["writable"] is True
    assert chk_tv["notice"] is None

    # 2) 下载两部不同剧集：各自独立目录 + Season 01，根目录绝无散落文件
    raw_s1 = engine.raw_download_dir / "测试漫剧第一季"
    raw_s1.mkdir(parents=True)
    (raw_s1 / "第1集.mp4").write_bytes(b"ep1-bytes")
    (raw_s1 / "第2集.mp4").write_bytes(b"ep2-bytes")
    _attach_fake_node(engine, raw_s1)

    await engine.resolve_output_download_dir()
    await engine.sync_download_task(
        {
            "ok": True,
            "task": {
                "id": "dl_v1",
                "series_id": "9001",
                "title": "测试漫剧第一季",
                "dir": str(raw_s1),
                "total": 2,
                "done": 2,
                "status": "done",
            },
        }
    )

    # 确认根目录只有剧集文件夹，没有任何散落文件
    root_files = [p for p in video_lib_root.iterdir() if p.is_file()]
    assert root_files == []
    show_dir = video_lib_root / "测试漫剧 (2026)"
    assert (show_dir / "poster.jpg").read_bytes() == FAKE_JPEG
    assert (show_dir / "season01-poster.jpg").read_bytes() == FAKE_JPEG
    assert (show_dir / "tvshow.nfo").is_file()
    assert (show_dir / "Season 01" / "测试漫剧 - S01E01.mp4").read_bytes() == b"ep1-bytes"
    assert (show_dir / "Season 01" / "测试漫剧 - S01E01.nfo").is_file()
    assert (show_dir / "Season 01" / "测试漫剧 - S01E02.mp4").read_bytes() == b"ep2-bytes"
    assert (show_dir / "Season 01" / "测试漫剧 - S01E02.nfo").is_file()

    engine._proc = None
    await engine.stop()


@pytest.mark.asyncio
async def test_sync_download_task_recovers_after_transient_permission_loss(tmp_path: Path) -> None:
    """下载进行中若目标库被删后重建（短暂失权空窗），sync_download_task 应自动重新探测权限并补齐落盘。"""
    private_root = tmp_path / "plugin-private"
    locked_parent = tmp_path / "transient-parent"
    locked_parent.mkdir(parents=True)
    lib_root = locked_parent / "media-manju"
    lib_root.mkdir(parents=True)

    # 初始无权（模拟用户刚删掉旧库准备重建的空窗期）
    files = ScopedFakeFiles(private_root, allowed_roots=[])
    settings = Settings(download_dir=str(lib_root), generate_media_metadata=True)
    engine = EngineManager(
        settings,
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.recover"),
    )
    engine.workspace_mode = "isolated"
    engine.work_dir = tmp_path / "iso-work"
    engine.raw_download_dir = engine.work_dir / "raw-downloads"
    engine._default_download_root = Path(files.path("plugin", "downloads"))
    engine.raw_download_dir.mkdir(parents=True, exist_ok=True)

    raw_s = engine.raw_download_dir / "测试漫剧第一季"
    raw_s.mkdir(parents=True)
    (raw_s / "第1集.mp4").write_bytes(b"ep1-recover")
    _attach_fake_node(engine, raw_s)

    # 强制置为短暂失权缓存态
    engine.output_download_root = None
    engine.download_dir_error = "临时失权"
    # 此时用户已重建好库，恢复 PLUGIN_FILES 授权
    files.allowed_roots.append(lib_root.resolve())

    payload = await engine.sync_download_task(
        {
            "ok": True,
            "task": {
                "id": "dl_recover",
                "series_id": "9001",
                "title": "测试漫剧第一季",
                "dir": str(raw_s),
                "total": 1,
                "done": 1,
                "status": "done",
            },
        }
    )
    assert engine.output_download_root == lib_root
    assert engine.download_dir_error is None
    show_dir = lib_root / "测试漫剧 (2026)"
    assert payload["task"]["dir"] == str(show_dir)
    assert (show_dir / "Season 01" / "测试漫剧 - S01E01.mp4").read_bytes() == b"ep1-recover"
    assert (show_dir / "tvshow.nfo").is_file()
    assert (show_dir / "poster.jpg").read_bytes() == FAKE_JPEG

    engine._proc = None
    await engine.stop()
