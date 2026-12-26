"""自定义下载目录（PLUGIN_FILES 隔离授权写入、禁静默回落）与下拉选择器接口测试。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from hongguo_web import build_routers
from hongguo_web.config import (
    DOWNLOAD_TARGET_APP_PICKER,
    DOWNLOAD_TARGET_AUTO_TV,
    DOWNLOAD_TARGET_CUSTOM,
    DOWNLOAD_TARGET_PLUGIN_DIR,
    Settings,
)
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
            # 插件默认目录排第一，剧集库优先于电影库，无权目录不出现
            assert paths == ["", str(lib_tv), str(lib_movie)]
            assert "红果短剧（剧集）" == body["options"][1]["label"]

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


def test_host_settings_schema_exposes_download_target_select_enum() -> None:
    """确认 MovieClaw 宿主 SchemaForm 会将 download_target 渲染为原生 <select> 下拉框。"""
    from movieclaw_sdk.config_schema import describe_config

    desc = describe_config(Settings)
    props = desc["schema"]["properties"]
    assert "download_target" in props
    field = props["download_target"]
    assert field["type"] == "string"
    assert isinstance(field.get("enum"), list)
    assert field["enum"] == [
        DOWNLOAD_TARGET_APP_PICKER,
        DOWNLOAD_TARGET_AUTO_TV,
        DOWNLOAD_TARGET_PLUGIN_DIR,
        DOWNLOAD_TARGET_CUSTOM,
    ]
    assert field["default"] == DOWNLOAD_TARGET_APP_PICKER
    # 独立插件目录设置页存在
    settings_html = Path(__file__).resolve().parent.parent / "web" / "settings.html"
    assert settings_html.is_file()
    assert "/download/dirs" in settings_html.read_text("utf-8")


@pytest.mark.asyncio
async def test_download_target_host_dropdown_modes(tmp_path: Path) -> None:
    """验证宿主设置页 download_target 四种下拉模式的行为与禁静默回落约束。"""
    private_root = tmp_path / "plugin-private"
    lib_tv = tmp_path / "media-manju"
    lib_movie = tmp_path / "media-movie"
    lib_tv.mkdir(parents=True)
    lib_movie.mkdir(parents=True)

    files = ScopedFakeFiles(private_root, allowed_roots=[lib_tv, lib_movie])
    host_ops = FakeHostOps(
        [
            {"id": 1, "name": "华语电影", "kind": "movie", "root_paths": [str(lib_movie)]},
            {"id": 10, "name": "红果短剧", "kind": "tv", "root_paths": [str(lib_tv)]},
        ]
    )

    # 1) 自动匹配短剧媒体库：免填 download_dir 即命中「红果短剧」(/media-manju)
    e_auto = EngineManager(
        Settings(download_target=DOWNLOAD_TARGET_AUTO_TV, download_dir=""),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.auto"),
        host_ops=host_ops,
    )
    res_auto, err_auto = await e_auto.resolve_output_download_dir()
    assert err_auto is None
    assert res_auto == lib_tv
    assert e_auto.status_snapshot()["download_target"] == DOWNLOAD_TARGET_AUTO_TV
    await e_auto.stop()

    # 2) 自动匹配短剧媒体库但系统中无短剧/红果/漫剧库：必须明确报错，绝不误写电影库或插件私有目录
    host_ops_no_short = FakeHostOps(
        [{"id": 1, "name": "华语电影", "kind": "movie", "root_paths": [str(lib_movie)]}]
    )
    e_auto_miss = EngineManager(
        Settings(download_target=DOWNLOAD_TARGET_AUTO_TV, download_dir=""),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.auto.miss"),
        host_ops=host_ops_no_short,
    )
    res_miss, err_miss = await e_auto_miss.resolve_output_download_dir()
    assert res_miss is None
    assert err_miss is not None and "红果 / 短剧 / 漫剧" in err_miss
    await e_auto_miss.stop()

    # 3) 插件私有目录模式：即使下方填了 download_dir，也强制落盘到插件 downloads/
    e_priv = EngineManager(
        Settings(download_target=DOWNLOAD_TARGET_PLUGIN_DIR, download_dir=str(lib_movie)),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.priv"),
        host_ops=host_ops,
    )
    res_priv, err_priv = await e_priv.resolve_output_download_dir()
    assert err_priv is None
    assert res_priv == Path(files.path("plugin", "downloads"))
    await e_priv.stop()

    # 4) 手动指定绝对路径模式但 download_dir 为空：必须明确报错，绝不静默落回插件目录
    e_custom_empty = EngineManager(
        Settings(download_target=DOWNLOAD_TARGET_CUSTOM, download_dir=""),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.custom.empty"),
        host_ops=host_ops,
    )
    res_ce, err_ce = await e_custom_empty.resolve_output_download_dir()
    assert res_ce is None
    assert err_ce is not None and "为空" in err_ce
    await e_custom_empty.stop()

    # 5) 手动指定绝对路径模式且路径已授权：正确生效
    e_custom_ok = EngineManager(
        Settings(download_target=DOWNLOAD_TARGET_CUSTOM, download_dir=str(lib_movie)),
        store=FakeStore(),
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo.custom.ok"),
        host_ops=host_ops,
    )
    res_cok, err_cok = await e_custom_ok.resolve_output_download_dir()
    assert err_cok is None
    assert res_cok == lib_movie
    await e_custom_ok.stop()
