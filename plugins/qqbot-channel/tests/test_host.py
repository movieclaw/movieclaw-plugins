"""MovieClaw 0.55.1 真实中枢 + 临时数据库 + SDK 两端。模拟 RPC 传输、QQ 和 LLM。"""

import asyncio
import base64
import re
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlmodel import SQLModel

from movieclaw_api.api.routes.channels import _binding_view
from movieclaw_api.services import channel_agent, channel_hub
from movieclaw_api.services.channel_hub import ChannelHub
from movieclaw_api.services.plugin_channels import RemoteChannelDriver
from movieclaw_api.services.plugin_runtime import RemoteCallError
from movieclaw_db.crypto import init_secret_box, reset_secret_box
from movieclaw_db.engine import dispose_db, init_db
from movieclaw_sdk import net
from movieclaw_sdk.runner import RemoteContext, Runner
from qqbot_channel import apply, binding as scan

CID = "qqbot-channel:qqbot"
SECRET = "fake-fixture-secret"


async def until(check):
    async with asyncio.timeout(6):
        while not check():
            await asyncio.sleep(0.01)


class Wire:
    """让两端真实的协议代码通过内存 JSON 往返，代替 Linux Unix socket。"""
    def __init__(self):
        self.runner = Runner()
        self.runner.ctx = RemoteContext(self.runner, "qqbot-channel", "QQ", None, ())
        self.runner._services["channels"] = self
        self.counter = 0

    async def register(self):
        await apply.apply(self.runner.ctx)
        [item] = json.loads(json.dumps(self.runner.declarations["contributions"]))
        assert item["registry"] == "im-channels" and item["id"] == "qqbot"
        self.driver = RemoteChannelDriver(self, "qqbot", item["item"])
        return self.driver

    async def inbound(self, **params):
        await self.driver.callback("channel.inbound", json.loads(json.dumps(params)))

    async def call(self, cid, payload, *, timeout, kind, cancel):
        self.counter += 1
        key = str(self.counter)
        message = {"listener": cid, "payload": payload, "id": key}
        task = asyncio.create_task(self.runner._handle_channel(json.loads(json.dumps(message))))
        waiter = asyncio.create_task(cancel.wait()) if cancel else None
        try:
            if waiter:
                done, _ = await asyncio.wait((task, waiter), return_when=asyncio.FIRST_COMPLETED)
                if waiter in done:
                    self.runner._cancel(key)
            result = json.loads(json.dumps(await asyncio.wait_for(task, timeout)))
            if not result["ok"]:
                raise RemoteCallError(result["error"], detail=result["error"], kind=result["error_kind"])
            return result["result"]
        finally:
            if waiter:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


class Socket:
    def __init__(self):
        self.q = asyncio.Queue()
        self.frames = []
        self.closed = False
        self.feed({"op": 10, "d": {"heartbeat_interval": 5000}})

    def feed(self, frame):
        self.q.put_nowait(json.dumps(frame))

    def dm(self, mid, text, user="owner", event="C2C_MESSAGE_CREATE"):
        self.feed({"op": 0, "s": 5, "t": event, "d": {
            "id": mid, "content": text, "author": {"user_openid": user},
        }})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def recv(self):
        return await self.q.get()

    async def send(self, raw):
        frame = json.loads(raw)
        self.frames.append(frame)
        if frame["op"] == 1:
            self.feed({"op": 11})
        if frame["op"] == 2:
            self.feed({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "s"}})
        if frame["op"] == 6:
            self.feed({"op": 0, "t": "RESUMED", "s": 6, "d": {}})


class HubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        reset_secret_box()
        init_secret_box(None, root / ".secret_key")
        self.addCleanup(reset_secret_box)
        db = init_db(f"sqlite+aiosqlite:///{root.as_posix()}/test.db")
        self.addAsyncCleanup(dispose_db)
        async with db.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        self.wire = Wire()
        self.remote = await self.wire.register()
        self.addAsyncCleanup(self.wire.runner.ctx.dispose)
        self.hub = ChannelHub(lambda: {CID: self.remote})
        self.sockets, self.sent, self.questions = [], [], []
        self.scanner = "owner"
        self.confirmed = False
        self.key = None
        self.enterContext(patch.object(channel_hub, "FLOW_POLL_S", 0.03))
        self.enterContext(patch.object(scan, "POLL_SECONDS", 0.02))

        def connect(url, **options):
            self.assertEqual(url, "wss://api.sgroup.qq.com/websocket/")
            sock = Socket()
            self.sockets.append(sock)
            return sock

        async def agent(driver, account, msg, emit):
            self.questions.append((msg.user_id, msg.text))
            await emit("影" * 1501)

        self.enterContext(patch.object(channel_agent, "run_agent", agent))
        self.enterContext(patch.object(net, "http_transport", lambda _: httpx.MockTransport(self.http)))
        self.enterContext(patch.object(net, "proxy_url", return_value=None))
        self.enterContext(patch("qqbot_channel.gateway.connect", connect))
        self.addAsyncCleanup(self.hub.stop)

    def http(self, req):
        if req.url.host == "q.qq.com":
            self.assertNotIn("authorization", req.headers)
            if req.url.path == "/lite/create_bind_task":
                self.key = base64.b64decode(json.loads(req.content)["key"], validate=True)
                self.assertEqual(len(self.key), 32)
                return httpx.Response(200, json={"retcode": 0, "data": {"task_id": "ticket+1/2"}})
            self.assertEqual(req.url.path, "/lite/poll_bind_result")
            self.assertEqual(json.loads(req.content), {"task_id": "ticket+1/2"})
            if not self.confirmed:
                return httpx.Response(200, json={"retcode": 0, "data": {"status": 1}})
            nonce = b"test-nonce12"
            blob = nonce + AESGCM(self.key).encrypt(nonce, SECRET.encode(), None)
            return httpx.Response(200, json={"retcode": 0, "data": {
                "status": 2, "user_openid": self.scanner, "bot_appid": 12345,
                "bot_encrypt_secret": base64.b64encode(blob).decode(),
            }})
        if req.url.host == "bots.qq.com":
            self.assertEqual(json.loads(req.content), {"appId": "12345", "clientSecret": SECRET})
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": "7200"})
        self.assertEqual(req.headers["authorization"], "QQBot fixture")
        if req.url.path == "/gateway":
            return httpx.Response(200, json={"url": "wss://api.sgroup.qq.com/websocket/"})
        self.assertEqual(req.url.path, "/v2/users/owner/messages")
        self.sent.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "ok"})

    async def test_scan_session_split_push_resume_restart(self):
        self.assertEqual(self.remote.binding.kind, "flow")
        self.assertFalse(self.remote.binding.fields)
        binding = await self.hub.begin_binding(CID, {})
        page = await _binding_view(self.hub, binding.binding_id)
        self.assertEqual(page.qr, "https://q.qq.com/qqbot/openclaw/connect.html?task_id=ticket%2B1%2F2&source=&_wv=2")
        self.assertTrue(page.qr_image.startswith("data:image/svg+xml;base64,"))
        self.assertFalse(page.pair_code)
        self.assertNotIn(base64.b64encode(self.key).decode(), page.model_dump_json())
        self.assertEqual(binding.status, "pending")
        self.assertEqual(await self.hub.push("绑定中不可推送"), 0)
        self.confirmed = True
        await until(lambda: binding.terminal)
        self.assertEqual(binding.status, "confirmed")
        await until(lambda: len(self.sockets) == 1)
        self.assertFalse(self.sent)
        page = await _binding_view(self.hub, binding.binding_id)
        self.assertFalse(page.qr_image)
        self.assertNotIn(SECRET, page.model_dump_json())
        [row] = await self.hub.accounts()
        self.assertEqual(row.bound_user_id, "owner")
        self.assertNotIn(SECRET, str(row.token))
        sock = self.sockets[-1]
        sock.dm("foreign", "忽略", "stranger")
        sock.dm("group", "忽略", event="GROUP_AT_MESSAGE_CREATE")
        sock.dm("empty", "  ")
        sock.dm("query", "最近入库")
        sock.dm("query", "重复投递")
        await until(lambda: len(self.sent) >= 2)
        self.assertEqual(self.questions, [("owner", "最近入库")])
        self.assertEqual([m["msg_seq"] for m in self.sent], [1, 2])
        self.assertEqual([m["msg_id"] for m in self.sent], ["query", "query"])
        self.assertEqual([len(m["content"]) for m in self.sent], [1500, 1])
        self.assertEqual(await self.hub.push("下载完成"), 1)
        await until(lambda: len(self.sent) == 3)
        self.assertEqual(self.sent[-1], {"content": "下载完成", "msg_type": 0, "msg_seq": 1})
        sock.feed({"op": 7})
        await until(lambda: len(self.sockets) == 2 and self.sockets[-1].frames)
        self.assertTrue(sock.closed)
        resume = self.sockets[-1].frames[0]
        self.assertEqual(resume, {"op": 6, "d": {"token": "QQBot fixture", "session_id": "s", "seq": 5}})
        await self.hub.stop()
        self.assertTrue(all(s.closed for s in self.sockets))
        self.assertFalse(self.wire.runner._accounts)
        await self.hub.start()
        await until(lambda: len(self.sockets) == 3)
        self.sockets[-1].dm("after", "重启测试")
        await until(lambda: len(self.sent) == 5)
        self.assertEqual(self.questions[-1], ("owner", "重启测试"))
        self.assertEqual(self.sent[-1]["msg_id"], "after")
        await self.hub.stop()
        self.assertFalse(self.wire.runner.ctx._channels["qqbot"]._live)

    async def test_missing_owner_requires_private_proof(self):
        self.scanner = None
        self.confirmed = True
        binding = await self.hub.begin_binding(CID, {})
        await until(lambda: self.sockets and re.search(r"[0-9]{8}", binding.message))
        temp = self.sockets[0]
        code = re.search(r"[0-9]{8}", binding.message).group()
        temp.dm("wrong", "你好", "stranger")
        temp.dm("group", code, "stranger", "GROUP_AT_MESSAGE_CREATE")
        temp.dm("right", code)
        await until(lambda: binding.terminal)
        self.assertTrue(temp.closed)
        self.assertEqual(binding.status, "confirmed")
        self.assertFalse(self.questions)
        [row] = await self.hub.accounts()
        self.assertEqual(row.bound_user_id, "owner")

    async def test_cannot_replace_owner(self):
        self.confirmed = True
        first = await self.hub.begin_binding(CID, {})
        await until(lambda: first.terminal)
        self.assertEqual(first.status, "confirmed")
        self.scanner = "stranger"
        second = await self.hub.begin_binding(CID, {})
        await until(lambda: second.terminal)
        self.assertEqual(second.status, "failed")
        [row] = await self.hub.accounts()
        self.assertEqual(row.bound_user_id, "owner")
