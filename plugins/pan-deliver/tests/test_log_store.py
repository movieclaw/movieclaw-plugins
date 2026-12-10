"""pan-deliver 结构化环形日志、脱敏、GET /logs 与 Web UI 日志面板测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pan_deliver.log_store import RingLogStore, sanitize_text


def test_ring_log_truncates_and_reloads(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "ring.jsonl"
    store = RingLogStore(log_file, level="INFO", max_entries=15)
    for i in range(50):
        store.info("delivery", f"step-{i}", job_id=f"job_{i}")

    res = store.query(limit=50)
    assert res["buffer_size"] == 15
    assert res["items"][0]["message"] == "step-49"
    assert res["items"][-1]["message"] == "step-35"

    reloaded = RingLogStore(log_file, level="INFO", max_entries=15)
    res2 = reloaded.query(limit=50)
    assert res2["buffer_size"] == 15
    assert res2["items"][0]["message"] == "step-49"
    assert res2["items"][-1]["message"] == "step-35"


def test_ring_log_level_filter_and_secret_scrubbing(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "ring.jsonl"
    store = RingLogStore(log_file, level="INFO", max_entries=50)
    raw_cookie = "UID=98765_A1_1700; CID=deadbeef1234; SEID=secret_seid_abc; KID=secret_kid_xyz"
    store.info("queue", "作业已创建入队", job_id="job_1", dir_id="3147703549523876884")
    store.warning("retry", "115 限频退避", job_id="job_1", error="rate limited")
    store.error(
        "session",
        f"115 登录态失效 cookie={raw_cookie} Authorization: Bearer secret_jwt_token_999",
        job_id="job_1",
        error=f"bad cookie {raw_cookie}",
        extra={"cookie": raw_cookie, "token": "my_tok"},
    )

    assert store.query(level="INFO")["total"] == 3
    assert store.query(level="WARN")["total"] == 2
    assert store.query(level="ERROR")["total"] == 1
    assert store.query(q="限频")["total"] == 1

    raw_disk = log_file.read_text(encoding="utf-8")
    for secret in ("98765_A1_1700", "deadbeef1234", "secret_seid_abc", "secret_kid_xyz", "secret_jwt_token_999", "my_tok"):
        assert secret not in raw_disk
    err_item = store.query(level="ERROR")["items"][0]
    assert err_item["context"]["cookie"] == "[REDACTED]"
    assert err_item["context"]["token"] == "[REDACTED]"
    assert "[REDACTED]" in sanitize_text(raw_cookie)


def test_pan_deliver_web_logs_panel_and_logic() -> None:
    web_dir = Path(__file__).resolve().parent.parent / "web"
    assert (web_dir / "manifest.webmanifest").exists()
    assert (web_dir / "icon.svg").exists()
    html_text = (web_dir / "index.html").read_text(encoding="utf-8")
    assert 'data-tab="logs"' in html_text
    assert "/api/v1/plugins/pan-deliver" in html_text
    assert "loadLogs()" in html_text
    assert "setInterval" not in html_text

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    script = (
        f"const {{ logLevelMeta, formatLogContext }} = require({json.dumps(str(web_dir / 'logic.js'))});"
        "console.log(JSON.stringify({"
        "err: logLevelMeta('ERROR'),"
        "warn: logLevelMeta('WARNING'),"
        "ctx: formatLogContext({job_id: 'job_abc', episode: 'S01E02', dir_id: '3147703549523876884', error: 'rate'})"
        "}));"
    )
    proc = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
    out = json.loads(proc.stdout)
    assert out["err"] == {"label": "ERROR", "cls": "danger"}
    assert out["warn"] == {"label": "WARN", "cls": "warn"}
    assert out["ctx"] == "job_id=job_abc · episode=S01E02 · dir_id=3147703549523876884 · error=rate"


@pytest.mark.asyncio
async def test_pan_deliver_apply_exposes_logs_route_and_records_enqueue(tmp_path: Path) -> None:
    import pan_deliver as mod
    from pan_deliver.note import DeliveryNote

    mounted = {}
    created_ref = types.SimpleNamespace(id="job_test_001", status="queued", created=True)

    class FakeJobs:
        def scoped(self, _ctx):
            return types.SimpleNamespace(create=AsyncMock(return_value=created_ref))

    class FakeRoutes:
        def mount(self, _ctx, router):
            mounted["router"] = router

    class FakeEvents:
        async def register(self, _ctx, *_evts):
            return types.SimpleNamespace(publish=AsyncMock())

    class FakeOps:
        async def client(self, _ctx):
            return types.SimpleNamespace(call=AsyncMock(return_value={"items": []}))

    class FakeCtx:
        entry_id = "pan-deliver"
        config = {
            "cookie_115": "UID=1001_A1_999; CID=aaa111; SEID=bbb222; KID=ccc333",
            "default_directory_id": "3147703549523876884",
            "log_level": "INFO",
            "log_max_entries": 100,
        }
        settings = types.SimpleNamespace(data_dir=str(tmp_path))

        def __init__(self) -> None:
            self._services = {
                mod.HOST_OPS: FakeOps(),
                mod.PLUGIN_JOBS: FakeJobs(),
                mod.PLUGIN_ROUTES: FakeRoutes(),
                mod.PLUGIN_EVENTS: FakeEvents(),
            }

        def use(self, key):
            return self._services[key]

        def contribute(self, *_a, **_kw):
            pass

        def on(self, *_a, **_kw):
            pass

    await mod.apply.apply(FakeCtx())
    router = mounted["router"]
    routes = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}

    note = DeliveryNote(
        link="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        title="测试番剧",
        media_type="tv",
        directory_name="测试番剧 (2026)",
        season=1,
        episode=2,
    )
    enqueued = await routes[("POST", "/deliveries")](note)
    assert enqueued["job_id"] == "job_test_001"

    logs = await routes[("GET", "/logs")](level="INFO", q="job_test_001", limit=20)
    assert logs["total"] == 1
    assert logs["items"][0]["module"] == "queue"
    assert logs["items"][0]["context"]["episode"] == "S01E02"
    assert logs["items"][0]["context"]["dir_id"] == "3147703549523876884"

    ring_path = tmp_path / "plugins" / "data" / "pan-deliver" / "logs" / "ring.jsonl"
    assert ring_path.exists()
    raw = ring_path.read_text(encoding="utf-8")
    assert "bbb222" not in raw
    assert "ccc333" not in raw
