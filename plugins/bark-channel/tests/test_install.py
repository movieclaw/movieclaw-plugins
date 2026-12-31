"""在临时 MovieClaw 实例中安装最终压缩包，以本地 HTTP 服务模拟 Bark。"""

import json
import subprocess
import sys
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Thread

import pytest
from fastapi.testclient import TestClient

PLUGIN = Path(__file__).resolve().parents[1]
PACKAGES = "/api/v1/app/plugins/packages"
CHANNELS = "/api/v1/channels"
ADMIN = {"username": "admin", "password": "local-test-bark-101"}
KEY = "LocalOnlyBarkTestKey"


@pytest.fixture
def bark():
    messages = Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if (
                self.path != "/proxy/bark/push"
                or self.headers["Content-Type"] != "application/json"
            ):
                self.send_error(404)
                return
            valid = data.get("device_key") == KEY
            if valid:
                messages.put(data)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"code":200,"message":"success"}' if valid else b'{"code":400}'
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_port}/proxy/bark/", messages
        server.shutdown()
        thread.join(5)


async def new_movie():
    from movieclaw_api.services.push import arrivals
    from movieclaw_api.settings import get_setting_store
    from movieclaw_api.settings.cloud import ArrivalsProgress
    from movieclaw_db.engine import get_database
    from movieclaw_db.models import FileSource, LibraryFile, MediaItem, utcnow
    from movieclaw_db.repositories.library_repo import LibraryRepository

    await get_setting_store().set(
        ArrivalsProgress(started_at=utcnow() - timedelta(seconds=1))
    )
    async with get_database().session() as session:
        library = await LibraryRepository(session).create(
            name="电影", kind="movie", root_paths=["/m"]
        )
        item = MediaItem(
            kind="movie",
            tmdb_id=693134,
            title="沙丘 2",
            original_title="Dune",
            year=2024,
        )
        session.add(item)
        await session.flush()
        session.add(
            LibraryFile(
                library_id=library.id,
                media_item_id=item.id,
                file_path="/m/dune.mkv",
                size_bytes=150000,
                source=FileSource.IMPORTED,
            )
        )
        await session.commit()
    assert await arrivals.check_once(utcnow() + timedelta(minutes=10)) == 1
    assert await arrivals.check_once(utcnow() + timedelta(minutes=11)) == 0


def ok(response):
    assert response.is_success, response.text
    return response.json()["data"]


def test_install_and_push(tmp_path, monkeypatch, bark):
    server, messages = bark
    package = tmp_path / "bark-channel.mcplugin"
    pack = PLUGIN.parents[1] / "scripts" / "pack.py"
    subprocess.run([sys.executable, pack, PLUGIN, "--output", package], check=True)
    for key, value in {
        "MOVIECLAW_DATA_DIR": tmp_path,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/test.db",
        "LOG_DIR": tmp_path / "logs",
        "SITE_CONFIGS_DIR": tmp_path / "sites",
        "SECRET_KEY_FILE": tmp_path / ".secret_key",
        "SCHEDULER_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, str(value))
    from movieclaw_api.core.config import get_settings

    get_settings.cache_clear()
    from movieclaw_api.app import create_app
    from movieclaw_api.services.push import cards

    # 与 MovieClaw 自己的集成测试一致，只缩短新片通知的合并窗口。
    monkeypatch.setattr(cards, "QUIET_S", 0.2)

    with TestClient(create_app(), headers={"Accept-Language": "zh-Hans"}) as client:
        ok(client.post("/api/v1/auth/bootstrap", json=ADMIN))
        info = ok(
            client.post(
                PACKAGES,
                files={"file": (package.name, package.read_bytes(), "application/zip")},
            )
        )
        assert info["operations"] == [] and info["runtime"] == "process"
        result = ok(
            client.post(
                PACKAGES + "/bark-channel/approve",
                json={"version": info["version"], "operations": []},
            )
        )
        assert result["status"] == "active", result
        channels = ok(client.get(CHANNELS))["channels"]
        [channel] = [c for c in channels if c["entry_id"] == "bark-channel"]
        cid = channel["id"]
        assert cid == "bark-channel:bark" and not channel["receive"]
        address, secret = channel["binding"]["fields"]
        assert not address["required"] and secret["secret"]

        def bind(key):
            return client.post(
                CHANNELS + "/bindings",
                json={
                    "channel_id": cid,
                    "fields": {"server": server, "device_key": key},
                },
            )

        rejected = bind("bad-secret-key")
        assert rejected.status_code == 400 and "bad-secret-key" not in rejected.text
        assert not ok(client.get(CHANNELS))["accounts"]
        bound = bind(KEY)
        assert ok(bound)["status"] == "confirmed" and KEY not in bound.text
        assert "已接入" in messages.get(timeout=3)["body"]
        assert KEY not in client.get(CHANNELS).text
        assert (
            ok(
                client.post(CHANNELS + "/im/push-test", json={"text": "测试 / 中文 🎬"})
            )["sent"]
            == 1
        )
        assert messages.get(timeout=5) == {
            "device_key": KEY,
            "title": "MovieClaw",
            "body": "测试 / 中文 🎬",
            "group": "MovieClaw",
        }
        ok(
            client.put(
                "/api/v1/push/me/preferences",
                json={"events": {"library.items.arrived": True}},
            )
        )
        client.portal.call(new_movie)
        message = messages.get(timeout=12)
        assert "沙丘 2" in message["title"] and "电影" in message["body"], message
        assert messages.empty()

    with TestClient(create_app(), headers={"Accept-Language": "zh-Hans"}) as client:
        ok(client.post("/api/v1/auth/login", json=ADMIN))
        [account] = ok(client.get(CHANNELS))["accounts"]
        assert account["running"]
        assert KEY.encode() not in (tmp_path / "test.db").read_bytes()
        for log in (tmp_path / "logs").glob("*.log"):
            assert KEY not in log.read_text()
        assert (
            ok(client.post(CHANNELS + "/im/push-test", json={"text": "重启后推送"}))[
                "sent"
            ]
            == 1
        )
        assert messages.get(timeout=5)["body"] == "重启后推送"
        ok(client.delete(f"{CHANNELS}/{cid}/accounts/{account['account_id']}"))
        assert not ok(client.get(CHANNELS))["accounts"]
        ok(client.delete(PACKAGES + "/bark-channel?purge_data=true"))
        assert cid not in client.get(CHANNELS).text
