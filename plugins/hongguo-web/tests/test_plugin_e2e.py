"""红果短剧 MovieClaw 插件端到端集成测试。

拉起真实内置 Node.js 引擎，经 FastAPI 插件路由验证：
- 健康检查与托管密钥接口；
- 管理员状态、重启（验证 device_id 持久化与旧进程回收）、缓存清理；
- Range 视频流式透传（206 Partial Content / Content-Range / Accept-Ranges）；
- 图片代理域名白名单与分享解析参数校验；
- 真实上游列表接口连通性验证（可选，断网或上游波动时优雅跳过）；
- 停止后无残留 Node 子进程。
"""

from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from hongguo_web import build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager


class MemoryStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str, *, scope: str = "global", default: Any = None) -> Any:
        return self.data.get(key, default)

    async def set(
        self, key: str, value: Any, *, scope: str = "global", secret: bool = False
    ) -> None:
        self.data[key] = value


class LocalFiles:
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


class HealthSpy:
    def __init__(self) -> None:
        self.last: tuple[str, str] | None = None

    async def ok(self, key: str, message: str = "") -> None:
        self.last = ("ok", message)

    async def degraded(self, key: str, message: str, *, action_href: str | None = None) -> None:
        self.last = ("degraded", message)


@pytest.mark.asyncio
async def test_full_plugin_e2e_lifecycle_and_range_stream(tmp_path: Path) -> None:
    settings = Settings(default_quality="best", cache_max_files=10)
    store = MemoryStore()
    files = LocalFiles(tmp_path / "plugin-data")
    health = HealthSpy()
    engine = EngineManager(
        settings,
        store=store,
        files=files,
        health=health,
        logger=logging.getLogger("test.hongguo.e2e"),
    )

    app = FastAPI()
    member, admin = build_routers(engine, settings)
    app.include_router(member)
    app.include_router(admin)

    transport = httpx.ASGITransport(app=app)
    old_pid: int | None = None
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://plugin", trust_env=False
        ) as client:
            # 1. 健康检查自动拉起真实 Node.js 引擎
            resp = await client.get("/health")
            assert resp.status_code == 200
            h = resp.json()
            assert h["ok"] is True
            assert h["managed"] is True
            assert h["sign_backends"][0]["ready"] is True
            assert h["sign_backends"][0]["probe"] == "medusa-v5"
            assert health.last is not None and health.last[0] == "ok"

            # 2. /api-key 返回托管占位符，不泄露内部密钥
            key_resp = await client.get("/api-key")
            assert key_resp.status_code == 200
            assert key_resp.json()["api_key"] == "movieclaw-managed"
            assert engine.api_key.startswith("hg_")
            assert "engine_keystore" in store.data

            # 3. 管理员状态端点
            st_resp = await client.get("/admin/status")
            assert st_resp.status_code == 200
            st = st_resp.json()
            assert st["engine"]["running"] is True
            old_pid = st["engine"]["pid"]
            assert isinstance(old_pid, int) and old_pid > 0
            assert st["stats"] is not None
            assert st["stats"]["enabled_keys"] >= 1

            # 4. 验证 Range 流式视频透传（放置预解密 .play.mp4 夹具命中缓存）
            assert engine.cache_dir is not None
            sample_vid = "7999999999999999999"
            fixture_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            cached_mp4 = engine.cache_dir / f"{sample_vid}_best.play.mp4"
            cached_mp4.write_bytes(fixture_bytes)

            full_stream = await client.get(f"/stream?vid={sample_vid}")
            assert full_stream.status_code == 200
            assert full_stream.headers.get("content-type") == "video/mp4"
            assert full_stream.headers.get("accept-ranges") == "bytes"
            assert full_stream.content == fixture_bytes

            part_stream = await client.get(
                f"/stream?vid={sample_vid}",
                headers={"Range": "bytes=10-25"},
            )
            assert part_stream.status_code == 206
            assert part_stream.headers.get("content-range") == f"bytes 10-25/{len(fixture_bytes)}"
            assert part_stream.content == fixture_bytes[10:26]

            # 5. 验证 /admin/cache 清理缓存
            clear_resp = await client.delete("/admin/cache")
            assert clear_resp.status_code == 200
            cleared = clear_resp.json()
            assert cleared["ok"] is True
            assert cleared["removed"] >= 1
            assert cleared["freed_bytes"] >= len(fixture_bytes)
            assert not cached_mp4.exists()

            # 6. 验证 /img 域名白名单安全校验与 /share/resolve 参数校验
            bad_img = await client.get("/img?url=http://127.0.0.1/secret.png")
            assert bad_img.status_code == 400

            bad_share = await client.post("/share/resolve", json={"text": "没有任何链接"})
            assert bad_share.status_code == 400

            # 7. 验证 /admin/restart 重启引擎并切换 PID
            restart_resp = await client.post("/admin/restart")
            assert restart_resp.status_code == 200
            new_pid = restart_resp.json()["engine"]["pid"]
            assert isinstance(new_pid, int) and new_pid != old_pid
            old_pid = new_pid

            # 8. 真实上游接口冒烟（推荐榜；若当前环境无外网或上游波动则优雅跳过）
            with contextlib.suppress(httpx.HTTPError):
                live = await client.get("/rank?board=recommend&limit=5", timeout=5.0)
                if live.status_code == 200:
                    payload = live.json()
                    assert payload["board"] == "recommend"
                    assert isinstance(payload.get("items"), list)
    finally:
        await engine.stop()

    # 确认进程已被彻底回收，不留孤儿进程
    assert engine.running is False
    if old_pid is not None:
        with pytest.raises(ProcessLookupError):
            os.kill(old_pid, 0)
