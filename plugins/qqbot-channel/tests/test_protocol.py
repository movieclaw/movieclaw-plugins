"""QQ 协议测试。不访问外部网络，WebSocket 测试仅监听本机随机端口。"""

import asyncio
import json
import logging
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from movieclaw_sdk import net
from movieclaw_sdk.channels import ChannelAuthError, ChannelContext, ReplyContext
from qqbot_channel.client import BadCredentials, QQClient, QQError, TOKEN_URL
from qqbot_channel.gateway import QQAdapter

CID = "qqbot-channel:qqbot"
LOG = logging.getLogger("qqbot.test")
USER = "owner"
FAKE = "fake-test-value-never-log"
URL = "wss://api.sgroup.qq.com/websocket/"


def context(uid="111"):
    return ChannelContext(uid, AsyncMock(), AsyncMock(), "", asyncio.Event())


class Protocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tokens = 0
        self.calls = []
        self.reply = httpx.Response(200, json={"id": "ok"})
        self.gateway_url = URL
        self.enterContext(patch.object(net, "http_transport", lambda _: httpx.MockTransport(self.http)))
        self.enterContext(patch.object(net, "proxy_url", return_value=None))
        self.client = QQClient("111", FAKE)
        self.addAsyncCleanup(self.client.aclose)
        self.adapter = QQAdapter(self.client, CID, USER, LOG)
        self.reply_to = ReplyContext(CID, "111", USER, {"msg_id": "m1"})

    async def http(self, request):
        if str(request.url) == TOKEN_URL:
            payload = json.loads(request.content)
            self.tokens += 1
            if payload["clientSecret"] == "bad":
                return httpx.Response(400, json={"message": FAKE, "code": 4001})
            await asyncio.sleep(0)
            return httpx.Response(200, json={
                "access_token": f"test-{payload['appId']}-{self.tokens}", "expires_in": "900"
            })
        if request.url.path == "/gateway":
            return httpx.Response(200, json={"url": self.gateway_url})
        self.calls.append((request.headers["authorization"], json.loads(request.content)))
        if self.reply == "once":
            self.reply = httpx.Response(200, json={"id": "ok"})
            return httpx.Response(401, json={"message": FAKE})
        return self.reply

    async def test_binding_errors_do_not_echo_secret(self):
        invalid = QQClient("123", "bad")
        self.addAsyncCleanup(invalid.aclose)
        with self.assertRaises(BadCredentials) as caught:
            await invalid.gateway()
        self.assertNotIn(FAKE, str(caught.exception))
        self.assertEqual(self.tokens, 1)

    async def test_gateway_rejects_non_qq_or_cleartext(self):
        for self.gateway_url in ("ws://api.sgroup.qq.com/", "wss://qq.com.example.org/",
                                 "wss://badqq.com", "wss://user@api.sgroup.qq.com"):
            with self.assertRaises(QQError):
                await self.client.gateway()

    async def test_concurrent_token_refresh_and_expiry(self):
        results = await asyncio.gather(*(self.client.token() for _ in range(12)))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.tokens, 1)
        self.client._refresh_at = 0
        updated = await self.client.token()
        self.client.invalidate(results[0])
        self.assertEqual(await self.client.token(), updated)
        self.assertEqual(self.tokens, 2)

    async def test_401_refresh_preserves_reply(self):
        self.reply = "once"
        await self.adapter.send_text(self.reply_to, "文本")
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[0][0], self.calls[1][0])
        self.assertEqual(self.calls[0][1], self.calls[1][1])
        self.assertEqual(self.calls[0][1]["msg_id"], "m1")

    async def test_business_error_and_retry_sequence(self):
        self.reply = httpx.Response(200, json={"code": 304023, "message": FAKE})
        with self.assertRaisesRegex(QQError, "304023") as caught:
            await self.adapter.send_text(self.reply_to, "回复")
        self.assertNotIn(FAKE, str(caught.exception))
        self.reply = httpx.Response(200, json={"id": "a"})
        await self.adapter.send_text(self.reply_to, "回复")
        await self.adapter.send_text(self.reply_to, "第二段")
        self.assertEqual([body["msg_seq"] for _, body in self.calls], [1, 1, 2])
        self.assertTrue(all(b["msg_id"] == "m1" for _, b in self.calls))

    async def test_rejected_push_not_silently_accepted(self):
        self.reply = httpx.Response(403, json={"message": FAKE})
        with self.assertRaisesRegex(QQError, "主动通知") as caught:
            await self.adapter.send_text(ReplyContext(CID, "111", USER), "完毕")
        self.assertNotIn(FAKE, str(caught.exception))
        self.assertNotIn("msg_id", self.calls[0][1])

    async def test_account_isolation(self):
        other = QQClient("222", "other-secret")
        self.addAsyncCleanup(other.aclose)
        second = QQAdapter(other, CID, "alice", LOG)
        await asyncio.gather(
            self.adapter.send_text(self.reply_to, "甲"),
            second.send_text(ReplyContext(CID, "222", "alice", {"msg_id": "m1"}), "乙"),
        )
        self.assertEqual({(auth.split("-")[1], b["content"], b["msg_seq"]) for auth, b in self.calls},
                         {("111", "甲", 1), ("222", "乙", 1)})
        for reply in (self.reply_to, ReplyContext(CID, "222", USER),
                      ReplyContext(CID, "222", "alice", {"msg_id": ""})):
            with self.assertRaises(QQError):
                await second.send_text(reply, "禁止")
        self.assertEqual(len(self.calls), 2)

    async def test_invalid_session_discards_resume(self):
        self.adapter.session_id, self.adapter.seq = "old", 99
        ws = AsyncMock()
        ws.recv.side_effect = ['{"op":10,"d":{"heartbeat_interval":30000}}', '{"op":9,"d":false}']
        token = await self.client.token()
        with self.assertRaises(QQError):
            await self.adapter._socket(ws, context(), token)
        self.assertIsNone(self.adapter.seq)
        self.assertFalse(self.adapter.session_id)
        self.assertNotEqual(await self.client.token(), token)

    async def test_missing_ack_causes_reconnect(self):
        class NoAck:
            first = True
            async def recv(self):
                if self.first:
                    self.first = False
                    return '{"op":10,"d":{"heartbeat_interval":120}}'
                await asyncio.Event().wait()
            async def send(self, data):
                pass
        with self.assertRaisesRegex(QQError, "心跳"):
            await asyncio.wait_for(self.adapter._socket(NoAck(), context(), "fixture"), 2)

    async def test_fatal_close_code(self):
        with patch("qqbot_channel.gateway.connect", side_effect=ConnectionClosedError(
                   Close(4914, "offline"), None, None)):
            with self.assertRaisesRegex(ChannelAuthError, "4914"):
                await self.adapter.run(context())

    async def test_invalid_seq_reidentifies_with_new_token(self):
        self.adapter.seq = 44
        self.adapter.session_id = "discard-me"
        token = await self.client.token()
        def rejected(url, **kwargs):
            raise ConnectionClosedError(Close(4007, "invalid sequence"), None, None)
        ctx = context()
        with patch("qqbot_channel.gateway.connect", rejected), self.assertLogs(LOG, "WARNING"):
            task = asyncio.create_task(self.adapter.run(ctx))
            async with asyncio.timeout(1):
                while self.adapter.session_id:
                    await asyncio.sleep(0.005)
            ctx.stop.set()
            await asyncio.wait_for(task, 1)
        self.assertIsNone(self.adapter.seq)
        self.assertNotEqual(await self.client.token(), token)

    async def test_rate_limit_backoff_can_be_cancelled(self):
        ctx = context()
        def limited(request):
            return httpx.Response(429, json={"message": FAKE})
        with patch.object(self.client._http, "request", AsyncMock(return_value=limited(None))):
            with self.assertLogs(LOG, "WARNING") as logs:
                task = asyncio.create_task(self.adapter.run(ctx))
                async with asyncio.timeout(1):
                    while not logs.output:
                        await asyncio.sleep(0.005)
                ctx.stop.set()
                await asyncio.wait_for(task, 1)
            self.assertIn("60.", logs.output[0])
            self.assertNotIn(FAKE, logs.output[0])

    async def test_stop_interrupts_pending_gateway(self):
        called = asyncio.Event()
        async def hang():
            called.set()
            await asyncio.Event().wait()
        ctx = context()
        with patch.object(self.client, "gateway", hang):
            task = asyncio.create_task(self.adapter.run(ctx))
            await asyncio.wait_for(called.wait(), 1)
            ctx.stop.set()
            await asyncio.wait_for(task, 1)

    async def test_real_websocket_handshake_and_heartbeat_on_loopback(self):
        received = []

        async def server(ws):
            await ws.send('{"op":10,"d":{"heartbeat_interval":300}}')
            received.append(json.loads(await ws.recv()))
            await ws.send('{"op":0,"t":"READY","s":33,"d":{"session_id":"sid"}}')
            for _ in range(2):
                received.append(json.loads(await ws.recv()))
                await ws.send('{"op":11}')
            await ws.send('{"op":7}')

        async with serve(server, "127.0.0.1", 0) as local:
            port = local.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
                await asyncio.wait_for(self.adapter._socket(ws, context(), "test"), 3)
        self.assertEqual(received[0], {"op": 2, "d": {
            "token": "QQBot test", "intents": 1 << 25, "shard": [0, 1]}})
        self.assertEqual(received[1:], [{"op": 1, "d": 33}] * 2)
