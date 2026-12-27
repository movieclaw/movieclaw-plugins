"""红果短剧 MovieClaw 插件单元测试（配置校验、Node 探测、持久化、隔离镜像、runner 协议）。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from hongguo_web import PLUGIN_ID, build_routers
from hongguo_web.config import Settings
from hongguo_web.engine_runner import EngineManager, find_node_binary

PLUGIN_DIR = Path(__file__).resolve().parent.parent


class FakeStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.secrets: set[str] = set()

    async def get(self, key: str, *, scope: str = "global", default: Any = None) -> Any:
        return self.data.get(key, default)

    async def set(
        self, key: str, value: Any, *, scope: str = "global", secret: bool = False
    ) -> None:
        self.data[key] = value
        if secret:
            self.secrets.add(key)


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


class FakeHealth:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    async def ok(self, key: str, message: str = "") -> None:
        self.events.append(("ok", key, message))

    async def degraded(self, key: str, message: str, *, action_href: str | None = None) -> None:
        self.events.append(("degraded", key, message))


def test_settings_defaults_and_validation() -> None:
    s = Settings()
    assert s.default_quality == "best"
    assert s.cache_max_files == 30
    assert s.download_concurrency == 2
    assert s.generate_media_metadata is True
    assert s.transcode == "auto"
    assert s.device_id == ""

    s2 = Settings(device_id=" 7091873872252626 ", download_dir=" /tmp/dl ")
    assert s2.device_id == "7091873872252626"
    assert s2.download_dir == "/tmp/dl"

    with pytest.raises(ValidationError):
        Settings(device_id="12345")  # 少于 10 位

    with pytest.raises(ValidationError):
        Settings(device_id="abc1234567890")  # 非纯数字

    with pytest.raises(ValidationError):
        Settings(download_concurrency=9)  # 超过上限 8


def test_find_node_binary_rejects_old_or_missing(tmp_path: Path) -> None:
    missing = str(tmp_path / "no-such-node")
    binary, version, err = find_node_binary(missing)
    assert binary is None
    assert version is None
    assert err and "未找到" in err

    fake_old = tmp_path / "node16"
    fake_old.write_text("#!/bin/sh\necho v16.20.2\n", encoding="utf-8")
    fake_old.chmod(fake_old.stat().st_mode | stat.S_IEXEC)
    binary2, version2, err2 = find_node_binary(str(fake_old))
    assert binary2 is None
    assert version2 == "v16.20.2"
    assert err2 and "版本过低" in err2


def test_find_node_binary_finds_system_node() -> None:
    binary, version, err = find_node_binary()
    assert err is None
    assert binary is not None and Path(binary).is_file()
    assert version and version.startswith("v")


@pytest.mark.asyncio
async def test_engine_unavailable_returns_503_and_degraded_health(tmp_path: Path) -> None:
    settings = Settings(node_path=str(tmp_path / "missing-node"))
    store = FakeStore()
    files = FakeFiles(tmp_path / "plugin-private")
    health = FakeHealth()
    engine = EngineManager(
        settings,
        store=store,
        files=files,
        health=health,
        logger=logging.getLogger("test.hongguo"),
    )
    app = FastAPI()
    member, admin = build_routers(engine, settings)
    app.include_router(member)
    app.include_router(admin)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", trust_env=False
    ) as client:
        h = await client.get("/health")
        assert h.status_code == 200
        body = h.json()
        assert body["ok"] is False
        assert body["managed"] is True
        assert "未找到" in body["detail"]

        r = await client.get("/rank?board=recommend")
        assert r.status_code == 503

        st = await client.get("/admin/status")
        assert st.status_code == 200
        assert st.json()["engine"]["running"] is False

    assert any(kind == "degraded" and key == "engine" for kind, key, _ in health.events)
    await engine.stop()


@pytest.mark.asyncio
async def test_keystore_restore_and_isolated_download_mirror(tmp_path: Path) -> None:
    settings = Settings(generate_media_metadata=False)
    store = FakeStore()
    store.data["engine_keystore"] = {
        "keys": [{"key": "hg_saved", "note": "test", "enabled": True, "createdAt": ""}],
        "admin_token": "tok_saved",
        "device_id": "7091873872252626",
    }
    files = FakeFiles(tmp_path / "plugin-private")
    engine = EngineManager(
        settings,
        store=store,
        files=files,
        health=FakeHealth(),
        logger=logging.getLogger("test.hongguo"),
    )
    await engine._prepare_workspace()
    await engine._restore_keystore()

    ks = engine.keystore_path
    assert ks is not None and ks.is_file()
    restored = json.loads(ks.read_text("utf-8"))
    assert restored["device_id"] == "7091873872252626"

    # 模拟隔离模式下的下载镜像同步
    engine._mirror_downloads = True
    src_series = tmp_path / "iso-dl" / "测试短剧"
    src_series.mkdir(parents=True)
    ep1 = src_series / "第1集.mp4"
    ep1.write_bytes(b"fake-mp4-bytes-123456")

    await engine.mirror_task_downloads({"ok": True, "task": {"dir": str(src_series)}})
    mirrored = Path(files.path("plugin", "downloads", "测试短剧", "第1集.mp4"))
    assert mirrored.is_file()
    assert mirrored.read_bytes() == b"fake-mp4-bytes-123456"
    await engine.stop()


def test_movieclaw_sdk_runner_describe_and_validate() -> None:
    repo_root = PLUGIN_DIR.parent
    env = dict(os.environ)
    local_src = repo_root / "src"
    if local_src.is_dir():
        prev = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{local_src}{os.pathsep}{prev}" if prev else str(local_src)

    desc = subprocess.run(
        [
            sys.executable,
            "-m",
            "movieclaw_sdk.runner",
            "--path",
            str(PLUGIN_DIR),
            "--module",
            "hongguo_web",
            "--entry",
            PLUGIN_ID,
            "--describe",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert desc.returncode == 0, desc.stderr
    payload = json.loads(desc.stdout.strip().splitlines()[-1])
    assert payload["type"] == "describe"
    assert payload["title"] == "红果短剧"
    assert set(payload["inject"]) == {
        "plugin-routes",
        "plugin-data",
        "plugin-files",
        "plugin-health",
        "host-ops",
    }
    assert payload.get("permissions") == [
        "library.list",
        "search.titles",
        "library.scan.start",
    ]
    assert payload["config"] is not None
    cfg = payload["config"]
    props = cfg.get("properties") or (cfg.get("schema") or {}).get("properties") or {}
    assert "default_quality" in props

    val_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "movieclaw_sdk.runner",
            "--path",
            str(PLUGIN_DIR),
            "--module",
            "hongguo_web",
            "--entry",
            PLUGIN_ID,
            "--validate",
        ],
        input=json.dumps({"default_quality": "1080p", "device_id": "7091873872252626"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert val_ok.returncode == 0, val_ok.stderr
    assert json.loads(val_ok.stdout.strip().splitlines()[-1])["errors"] == []

    val_bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "movieclaw_sdk.runner",
            "--path",
            str(PLUGIN_DIR),
            "--module",
            "hongguo_web",
            "--entry",
            PLUGIN_ID,
            "--validate",
        ],
        input=json.dumps({"device_id": "bad"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert val_bad.returncode == 0, val_bad.stderr
    assert len(json.loads(val_bad.stdout.strip().splitlines()[-1])["errors"]) == 1


def test_web_assets_syntax_and_manifest() -> None:
    manifest = json.loads((PLUGIN_DIR / "web" / "manifest.webmanifest").read_text("utf-8"))
    assert manifest["short_name"] == "红果短剧"
    assert (PLUGIN_DIR / "web" / "index.html").is_file()
    assert (PLUGIN_DIR / "web" / "icon.svg").is_file()
    assert (PLUGIN_DIR / "web" / "favicon.svg").is_file()

    node_bin, _, _ = find_node_binary()
    assert node_bin is not None
    chk = subprocess.run(
        [node_bin, "--check", str(PLUGIN_DIR / "web" / "app.js")],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert chk.returncode == 0, chk.stderr
