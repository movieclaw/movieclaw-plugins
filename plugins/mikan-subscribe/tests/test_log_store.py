"""mikan-subscribe 结构化环形日志、脱敏、新建订阅立即轮询与 Web UI 日志面板测试。"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from mikan_subscribe.log_store import RingLogStore, sanitize_text


def test_ring_log_truncates_and_persists_across_restart(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "ring.jsonl"
    store = RingLogStore(log_file, level="INFO", max_entries=20)
    for i in range(65):
        store.info("engine", f"msg-{i}", sub_id="sub_4068_534", episode=i)

    res = store.query(limit=50)
    assert res["buffer_size"] == 20
    assert res["total"] == 20
    assert [it["message"] for it in res["items"][:3]] == ["msg-64", "msg-63", "msg-62"]
    assert res["items"][-1]["message"] == "msg-45"

    # 重启后重新加载，保留最近 20 条且磁盘已压缩截断
    reloaded = RingLogStore(log_file, level="INFO", max_entries=20)
    res2 = reloaded.query(limit=50)
    assert res2["buffer_size"] == 20
    assert res2["items"][0]["message"] == "msg-64"
    assert res2["items"][-1]["message"] == "msg-45"
    disk_lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(disk_lines) <= 40


def test_ring_log_level_and_keyword_filtering(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "ring.jsonl"
    store = RingLogStore(log_file, level="INFO", max_entries=50)
    store.info("engine", "轮询完成", sub_id="sub_1", skip_reason="命中排除词：CHT×9")
    store.warning("engine", "季号未确定", sub_id="sub_2", skip_reason="season_unresolved")
    store.error("mikan", "搜番超时", error="connect timeout")

    assert store.query(level="INFO")["total"] == 3
    assert store.query(level="WARN")["total"] == 2
    assert store.query(level="ERROR")["total"] == 1
    assert store.query(q="CHT")["total"] == 1
    assert store.query(q="sub_2")["items"][0]["context"]["sub_id"] == "sub_2"

    # 记录级别为 WARNING 时忽略 INFO
    warn_only = RingLogStore(tmp_path / "logs" / "warn.jsonl", level="WARNING", max_entries=50)
    assert warn_only.info("engine", "dropped") is None
    assert warn_only.warning("engine", "kept-warn") is not None
    assert warn_only.error("engine", "kept-err") is not None
    assert warn_only.query()["total"] == 2


def test_ring_log_never_leaks_secrets(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "ring.jsonl"
    store = RingLogStore(log_file, level="INFO", max_entries=50)
    secret_cookie = "UID=123456_A1_1700000000; CID=abcdef1234567890; SEID=supersecretseid999; KID=kidsecret777"
    bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.supersecretpayload.signature123"
    store.error(
        "session",
        f"请求失败 header={bearer} cookie={secret_cookie} token=my_secret_tok password=p4ssw0rd",
        dir_id="3147703549523876884",
        sub_id="sub_4068_534",
        error=f"auth failed: {secret_cookie}",
        extra={"cookie_115": secret_cookie, "api_token": "tok_xyz_999"},
    )
    raw_disk = log_file.read_text(encoding="utf-8")
    for leaked in (
        "123456_A1_1700000000",
        "abcdef1234567890",
        "supersecretseid999",
        "kidsecret777",
        "supersecretpayload",
        "my_secret_tok",
        "p4ssw0rd",
        "tok_xyz_999",
    ):
        assert leaked not in raw_disk
    item = store.query()["items"][0]
    assert item["context"]["dir_id"] == "3147703549523876884"
    assert item["context"]["sub_id"] == "sub_4068_534"
    assert item["context"]["cookie_115"] == "[REDACTED]"
    assert item["context"]["api_token"] == "[REDACTED]"
    assert "[REDACTED]" in sanitize_text(bearer)


def test_mikan_web_logs_tab_and_logic() -> None:
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html_text = (web_dir / "index.html").read_text(encoding="utf-8")
    assert 'data-tab="logs"' in html_text
    assert 'id="tab-logs"' in html_text
    assert "loadLogs()" in html_text
    # 禁止自动狂轮询
    assert "setInterval" not in html_text

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    script = (
        f"const {{ logLevelMeta, formatLogContext }} = require({json.dumps(str(web_dir / 'logic.js'))});"
        "console.log(JSON.stringify({"
        "err: logLevelMeta('ERROR'),"
        "warn: logLevelMeta('WARNING'),"
        "info: logLevelMeta('INFO'),"
        "ctx: formatLogContext({sub_id: 'sub_4068_534', episode: 'S01E01', skip_reason: 'CHT×9'})"
        "}));"
    )
    proc = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
    out = json.loads(proc.stdout)
    assert out["err"] == {"label": "ERROR", "cls": "danger"}
    assert out["warn"] == {"label": "WARN", "cls": "warn"}
    assert out["info"] == {"label": "INFO", "cls": "info"}
    assert out["ctx"] == "sub_id=sub_4068_534 · episode=S01E01 · skip_reason=CHT×9"


@pytest.mark.asyncio
async def test_create_subscription_triggers_initial_poll_and_writes_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新建启用订阅后立即后台触发首轮轮询并写入 logs/ring.jsonl，禁用订阅不触发。"""
    import mikan_subscribe as mod
    from mikan_subscribe.models import SubscriptionCreateRequest

    kv: dict[tuple[str, str], object] = {}

    class FakeScopedStore:
        async def get(self, key: str, *, scope: str = "global", default=None):
            return kv.get((scope, key), default)

        async def set(self, key: str, value, *, scope: str = "global"):
            kv[(scope, key)] = value

        async def delete(self, key: str, *, scope: str = "global") -> bool:
            return kv.pop((scope, key), None) is not None

        async def list(self, prefix: str = "", *, scope: str = "global"):
            return [
                types.SimpleNamespace(key=k, value=v)
                for (sc, k), v in kv.items()
                if sc == scope and k.startswith(prefix)
            ]

    class FakePluginData:
        def scoped(self, _ctx):
            return FakeScopedStore()

    class FakeOps:
        async def client(self, _ctx):
            return types.SimpleNamespace(call=AsyncMock(return_value={}))

    class FakeEvents:
        async def register(self, _ctx, *_evts):
            return types.SimpleNamespace(publish=AsyncMock())

    mounted_router = {}

    class FakeRoutes:
        def mount(self, _ctx, router):
            mounted_router["router"] = router

    class FakeJobs:
        def scoped(self, _ctx):
            return types.SimpleNamespace(create=AsyncMock())

    class FakeCtx:
        entry_id = "mikan-subscribe"
        config = {"delivery_mode": "event", "log_level": "INFO", "log_max_entries": 200}
        settings = types.SimpleNamespace(data_dir=str(tmp_path))
        logger = logging.getLogger("test.mikan")

        def __init__(self) -> None:
            self._services = {
                mod.PLUGIN_DATA: FakePluginData(),
                mod.HOST_OPS: FakeOps(),
                mod.PLUGIN_EVENTS: FakeEvents(),
                mod.PLUGIN_ROUTES: FakeRoutes(),
                mod.PLUGIN_JOBS: FakeJobs(),
            }
            self.disposers = []

        def use(self, key):
            return self._services[key]

        def on(self, *_a, **_kw):
            pass

        def contribute(self, *_a, **_kw):
            pass

        def on_dispose(self, fn):
            self.disposers.append(fn)

    polled_calls: list[list[str] | None] = []
    poll_done = asyncio.Event()

    async def fake_poll_once(mikan_store, settings, jobs, client, log, **kwargs):
        polled_calls.append(kwargs.get("sub_ids"))
        log_store = kwargs.get("log_store")
        if log_store is not None:
            log_store.info("engine", "首轮轮询已执行", sub_id=(kwargs.get("sub_ids") or [""])[0])
        poll_done.set()
        return {"started_at": 1, "finished_at": 2, "checked": 1, "not_modified": 0, "queued": 1, "skipped": 0, "errors": []}

    monkeypatch.setattr(mod, "poll_once", fake_poll_once)

    ctx = FakeCtx()
    await mod.apply.apply(ctx)
    router = mounted_router["router"]
    routes = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}

    # 1. 新建启用订阅 → 立即调度首轮轮询
    res = await routes[("POST", "/subscriptions")](
        SubscriptionCreateRequest(
            rss_url="https://mikanime.tv/RSS/Bangumi?bangumiId=4068&subgroupid=1256",
            title="测试番剧",
            enabled=True,
        )
    )
    assert res["initial_poll_scheduled"] is True
    await asyncio.wait_for(poll_done.wait(), timeout=2.0)
    assert polled_calls == [["sub_4068_1256"]]

    # 2. 新建禁用订阅 → 不自动轮询
    res_disabled = await routes[("POST", "/subscriptions")](
        SubscriptionCreateRequest(
            rss_url="https://mikanime.tv/RSS/Bangumi?bangumiId=9999",
            title="暂停番剧",
            enabled=False,
        )
    )
    assert res_disabled["initial_poll_scheduled"] is False
    await asyncio.sleep(0.05)
    assert len(polled_calls) == 1

    # 3. GET /logs 能看到新增与首轮轮询记录，且落盘在 logs/ring.jsonl
    logs_resp = await routes[("GET", "/logs")](level="INFO", q=None, limit=50)
    assert logs_resp["total"] >= 3
    assert any("首轮轮询已执行" in it["message"] for it in logs_resp["items"])
    assert (tmp_path / "plugins" / "data" / "mikan-subscribe" / "logs" / "ring.jsonl").exists()
